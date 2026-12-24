"""Allow VisiData to work directly with Google Cloud Storage paths (gs://).

Modeled on VisiData's built-in S3 loader (visidata/loaders/s3.py).

Functionality is more limited than local paths, but supports:

* Listing the buckets in a project (gs://)
* Navigating among directories (object prefixes)
* Glob matching (gs://bucket/logs/2024-*.csv)
* Opening supported filetypes, including compressed files
* Versioned buckets
* Downloading files and directories

Access is read-only: nothing here writes to or deletes from a bucket.
"""

# Derived from VisiData, which is licensed under GPLv3.

import fnmatch
import io
import os
import re
from functools import lru_cache

from visidata import (
    Column,
    ItemColumn,
    Path,
    Sheet,
    VisiData,
    asyncthread,
    date,
    vd,
)

__version__ = "0.1.0"

vd.option("gs_anon", False, "access Google Storage without credentials (public buckets only)", replay=True)
vd.option("gs_endpoint", "", "alternate Google Storage endpoint, used for local testing", replay=True)
vd.option("gs_glob", True, "enable glob-matching for Google Storage paths", replay=True)
vd.option("gs_project", "", "project whose buckets are listed by gs:// (default: from credentials)", replay=True)
vd.option("gs_version_aware", False, "show all object versions in a versioned bucket", replay=True)


@lru_cache(maxsize=None)
def _filesystem(project, endpoint, anon, version_aware):
    gcsfs = vd.importExternal("gcsfs")
    kwargs = {"project": project} if project else {}
    return gcsfs.GCSFileSystem(
        access="read_only",
        token="anon" if anon else None,
        endpoint_url=endpoint or None,
        version_aware=version_aware,
        **kwargs,
    )


def get_filesystem(version_aware=False):
    """Return the shared gcsfs filesystem for the current options.

    gcsfs caches a listing without recording whether it included old versions,
    so versioned listings need a separate filesystem with its own cache.
    """
    opts = vd.options
    return _filesystem(opts.gs_project, opts.gs_endpoint, opts.gs_anon, version_aware)


def _is_within(path, directory):
    """Return False if *path* escapes *directory*, since object names may contain "..".
    """
    directory = os.path.abspath(str(directory))
    return os.path.commonpath([directory, os.path.abspath(str(path))]) == directory


class GSPath(Path):
    """A Path-like object representing a Google Storage file (object) or directory (prefix).

    *kind* is "file" or "directory" if already known, as it is for listed entries.
    """

    def __init__(self, path, version_aware=None, generation=None, kind=None):
        super().__init__(path)
        self.given = path  # undo the expansion of $ and ~, which are valid in object names
        self.version_aware = vd.options.gs_version_aware if version_aware is None else version_aware
        self.generation = generation
        self.kind = kind
        self.fs = get_filesystem()

    @property
    def key(self):
        """The bucket and object name, without the gs:// or any trailing slash."""
        return self.given.partition("://")[2].strip("/")

    def is_object(self):
        if self.kind:
            return self.kind == "file"
        return bool(self.key) and self.fs.isfile(self.key)

    def _open(self, mode="r", encoding=None, errors=None, newline=None):
        """Open the current path, decompressing along the way if needed.

        Path.open() has already filled in the encoding options for text modes.
        """
        if set(mode) & set("wax+"):
            vd.fail("Google Storage paths are read-only")

        fp = self.decompress(self.fs.open(self.key, mode="rb", generation=self.generation))
        if "b" in mode:
            return fp
        return io.TextIOWrapper(fp, encoding=encoding, errors=errors, newline=newline)


class GSDirSheet(Sheet):
    """Display a listing of files and directories (objects and prefixes) in a Google Storage path.

    Allow single or multiple entries to be opened in separate sheets.
    """

    rowtype = "files"  # rowdef: dict of gcsfs object info, with "name" as bucket/key
    nKeys = 1
    columns = [
        Column("name", getter=lambda col, row: col.sheet.object_display_name(row)),
        ItemColumn("type"),
        ItemColumn("size", type=int),
        ItemColumn("modtime", "updated", type=date),
        # a noncurrent version is one with the time it was replaced or deleted
        Column("latest", type=bool, getter=lambda col, row: "timeDeleted" not in row if row["type"] == "file" else None),
        ItemColumn("generation", type=str, width=0),
    ]

    def __init__(self, name, source, **kwargs):
        super().__init__(name=name, source=source, **kwargs)
        self.version_aware = source.version_aware
        self.use_glob_matching = bool(
            vd.options.gs_glob and source.kind is None and re.search(r"[*?\[]", source.key)
        )

    @property
    def fs(self):
        """The filesystem to use for listings."""
        return get_filesystem(self.version_aware)

    def object_display_name(self, row):
        """Provide a friendly display name for an entry.

        When listing the contents of a single prefix, the name can chop off
        prefix bits to imitate a directory browser. When glob matching,
        include the full name for each entry.
        """
        name = row["name"]
        prefix = self.source.key + "/"
        if not self.use_glob_matching and name.startswith(prefix):
            return name[len(prefix):]
        return name

    def _ls(self, path, prefix=""):
        """Yield a row for each entry directly within *path*."""
        for info in self.fs.ls(path, detail=True, prefix=prefix, versions=self.version_aware):
            name = info["name"].rstrip("/")  # bucket names are listed with a trailing slash
            if self.version_aware and info.get("generation"):
                name = name.removesuffix(f"#{info['generation']}")
            if name != path:  # skip the placeholder object for the directory itself
                yield {**info, "name": name}

    def _iterdir(self, path, dir_depth):
        """Walk *path*, recursing into directories up to dir_depth levels."""
        for row in self._ls(path):
            yield row
            if row["type"] == "directory" and dir_depth > 0:
                yield from self._iterdir(row["name"], dir_depth - 1)

    def _iterglob(self, parent, parts):
        """Yield entries within *parent* matching the glob *parts*, one per directory level.

        Unlike gcsfs glob(), this does not list everything below the first wildcard.
        """
        part, *rest = parts
        if rest and not re.search(r"[*?\[]", part):
            yield from self._iterglob(f"{parent}/{part}".lstrip("/"), rest)
            return

        stem = re.split(r"[*?\[]", part)[0]
        try:
            for row in self._ls(parent, prefix=stem):
                if not fnmatch.fnmatchcase(row["name"].rpartition("/")[2], part):
                    continue
                if not rest:
                    yield row
                elif row["type"] == "directory":
                    yield from self._iterglob(row["name"], rest)
        except FileNotFoundError:
            pass  # nothing in this directory starts with *stem*

    def iterload(self):
        """Delegate to the underlying filesystem to fetch entries."""
        self.column("latest").hide(not self.version_aware)
        path = self.source.key

        if not self.use_glob_matching:
            try:
                yield from self._iterdir(path, self.options.dir_depth)
            except FileNotFoundError:  # VisiData would silently show an empty sheet
                vd.fail(f"unable to open Google Storage path: {self.source.given}")
        elif "**" in path:
            if self.version_aware:
                vd.warning("** matches only the latest versions")
            for name, info in get_filesystem().glob(path, detail=True).items():
                yield {**info, "name": name.rstrip("/")}
        else:
            yield from self._iterglob("", path.split("/"))

    def current_entry(self):
        """Return the cursor row, failing cleanly if the sheet is empty or still loading."""
        return self.cursorRow or vd.fail("no entry at cursor")

    def open_rows(self, rows):
        """Return new sheets for the target rows."""
        return [
            vd.openSource(
                GSPath(
                    "gs://" + row["name"],
                    version_aware=self.version_aware,
                    generation=row.get("generation") if self.version_aware else None,
                    kind=row["type"],
                )
            )
            for row in rows
        ]

    def join_rows(self, rows):
        """Open new sheets for the target rows and concatenate their contents."""
        sheets = self.open_rows(rows)
        for sheet in vd.Progress(sheets):
            sheet.reload()

        # Wait for all sheets to fully load before joining them.
        # 'append' is the only join type that makes sense here,
        # since we're joining freshly opened sheets with no key
        # columns.
        vd.sync()
        return sheets[0].openJoin(sheets[1:], jointype="append")

    def download_row(self, row, savepath):
        """Download one file or directory to *savepath*, or into it if it is a local directory."""
        savepath = Path(str(savepath))
        if savepath.is_dir():
            savepath = Path(os.path.join(str(savepath), self._local_name(row).rpartition("/")[2]))
        self._download([(row, savepath)])

    def download_rows(self, rows, savedir):
        """Download files and directories into the local directory *savedir*."""
        targets = [(row, Path(os.path.join(str(savedir), self._local_name(row)))) for row in rows]
        for _, dest in targets:
            if not _is_within(dest, savedir):
                vd.fail(f"{dest} is outside of {savedir}")
        self._download(targets)

    def _local_name(self, row):
        """Name to download *row* as, distinguishing old versions from the latest."""
        name = self.object_display_name(row)
        return f"{name}#{row['generation']}" if "timeDeleted" in row else name

    def _download(self, targets):
        existing = [str(dest) for _, dest in targets if dest.exists()]
        if existing:
            more = f" and {len(existing) - 1} more" if len(existing) > 1 else ""
            vd.confirmOverwrite(None, f"{existing[0]}{more} already exists. overwrite? ")
        self._download_async(targets)

    @asyncthread
    def _download_async(self, targets):
        fs = get_filesystem()
        files = []
        for row, dest in targets:
            if row["type"] == "file":
                files.append((row["name"], str(dest), row.get("generation")))
                continue
            for name, info in fs.find(row["name"], detail=True).items():
                if name.endswith("/"):  # placeholder object for a directory
                    continue
                local = os.path.join(str(dest), name[len(row["name"]):].lstrip("/"))
                if not _is_within(local, dest):
                    vd.warning(f"skipping {name}: outside of {dest}")
                    continue
                files.append((name, local, info.get("generation")))

        for name, local, generation in vd.Progress(files, gerund="downloading"):
            fs.get_file(name, local, generation=generation)
        vd.status(f"downloaded {len(files)} files")

    def refresh_path(self, path=None):
        """Clear the listing cache for the given path and reload.

        By default, clear the entire cache.
        """
        for version_aware in (False, True):
            get_filesystem(version_aware).invalidate_cache(path)
        self.reload()

    def toggle_versioning(self):
        """Enable or disable the display of old object versions."""
        self.version_aware = not self.version_aware
        vd.status(f'gs versioning {"enabled" if self.version_aware else "disabled"}')
        if self.currentThreads:
            vd.debug("cancelling threads before reloading")
            vd.cancelThread(*self.currentThreads)
        self.reload()


@VisiData.api
def openurl_gs(vd, p, filetype=None):
    """Open a sheet for a Google Storage path.

    Directories (prefixes) require special handling, but files (objects)
    can use standard VisiData "open" functions.
    """
    if not isinstance(p, GSPath):
        p = GSPath(str(p.given))

    if not p.is_object():
        return GSDirSheet(p.name if p.key else "gs", source=p)

    filetype = (filetype or p.ext or "txt").lower()
    openfunc = getattr(vd, f"open_{filetype}", None) or vd.getGlobals().get(f"open_{filetype}")
    if not openfunc:
        vd.warning(f"no loader found for {filetype} files, falling back to txt")
        filetype = "txt"
        openfunc = vd.open_txt

    vd.status(f'opening {p.given} as {filetype} (generation: {p.generation or "latest"})')
    return openfunc(p)


VisiData.openurl_gcs = VisiData.openurl_gs


GSDirSheet.addCommand("Enter", "gs-open-row", "vd.push(sheet.open_rows([sheet.current_entry()])[0])", "open the current Google Storage entry")
GSDirSheet.addCommand("gEnter", "gs-open-rows", "for vs in sheet.open_rows(someSelectedRows): vd.push(vs)", "open all selected Google Storage entries")
GSDirSheet.addCommand("zCtrl+R", "gs-refresh-sheet", "sheet.refresh_path(sheet.source.key)", "clear the Google Storage cache for this path, then reload")
GSDirSheet.addCommand("gzCtrl+R", "gs-refresh-sheet-all", "sheet.refresh_path()", "clear the entire Google Storage cache, then reload")
GSDirSheet.addCommand("Ctrl+V", "gs-toggle-versioning", "sheet.toggle_versioning()", "show/hide old object versions")
GSDirSheet.addCommand("&", "gs-join-rows", "vd.push(sheet.join_rows(someSelectedRows))", "open and join sheets for selected Google Storage entries")
GSDirSheet.addCommand("x", "gs-download-row", 'row = sheet.current_entry(); sheet.download_row(row, inputPath("download to: ", value=sheet._local_name(row).rpartition("/")[2]))', "download the file or directory in the cursor row")
GSDirSheet.addCommand("gx", "gs-download-rows", 'sheet.download_rows(someSelectedRows, inputPath("download selected rows to: ", value="."))', "download selected files and directories")

vd.addMenuItems(
    """
    File > Toggle versioning > gs-toggle-versioning
    File > Refresh > Current path > gs-refresh-sheet
    File > Refresh > All > gs-refresh-sheet-all
    Row > Download > Current row > gs-download-row
    Row > Download > Selected rows > gs-download-rows
    Data > Join > Selected rows > gs-join-rows
"""
)

vd.addGlobals(GSDirSheet=GSDirSheet, GSPath=GSPath)
