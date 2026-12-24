import bz2
import gzip
import lzma

import pytest
from visidata import vd

from visidata_gs import GSDirSheet


def load(sheet):
    n = len(vd.lastErrors)
    sheet.reload()
    vd.sync()
    vd.clearCaches()  # as is done between screen draws
    assert not vd.lastErrors[n:], vd.lastErrors[n:]
    return sheet


def open_(url, **kwargs):
    return load(vd.openSource(url, **kwargs))


def names(sheet):
    return [sheet.object_display_name(r) for r in sheet.rows]


def row(sheet, name):
    return next(r for r in sheet.rows if sheet.object_display_name(r) == name)


def cells(sheet):
    return [[c.getTypedValue(r) for c in sheet.visibleCols] for r in sheet.rows]


@pytest.fixture
def tree(gcs):
    gcs.put("bkt", "top.csv", b"a,b\n1,2\n")
    gcs.put("bkt", "dir/", b"")  # placeholder object, as made by the Cloud Console
    gcs.put("bkt", "dir/x1.csv", b"a,b\n3,4\n")
    gcs.put("bkt", "dir/x2.csv", b"a,b\n5,6\n")
    gcs.put("bkt", "dir/sub/deep.csv", b"a,b\n7,8\n")
    gcs.put("other", "y.txt", b"hello\n")
    return gcs


def test_list_buckets_and_navigate(tree):
    sheet = open_("gs://")
    assert names(sheet) == ["bkt", "other"]
    sheet = load(sheet.open_rows([sheet.rows[0]])[0])
    assert names(sheet) == ["dir", "top.csv"]
    sheet = load(sheet.open_rows([row(sheet, "dir")])[0])
    assert names(sheet) == ["sub", "x1.csv", "x2.csv"]
    sheet = load(sheet.open_rows([row(sheet, "x1.csv")])[0])
    assert cells(sheet) == [["3", "4"]]


def test_columns(tree):
    sheet = open_("gs://bkt")
    assert [c.name for c in sheet.visibleCols] == ["name", "type", "size", "modtime"]
    name, type_, size, modtime = cells(sheet)[1]
    assert (name, type_, size, modtime.year) == ("top.csv", "file", 8, 2024)


@pytest.mark.parametrize("url", ["gs://bkt/dir/", "gs://bkt/dir", "gcs://bkt/dir"])
def test_url_forms(tree, url):
    assert names(open_(url)) == ["sub", "x1.csv", "x2.csv"]


def test_dir_depth(tree):
    vd.options.dir_depth = 5
    assert names(open_("gs://bkt")) == [
        "dir", "dir/sub", "dir/sub/deep.csv", "dir/x1.csv", "dir/x2.csv", "top.csv"]


@pytest.mark.parametrize("url, expected", [
    ("gs://bkt/dir/x*.csv", ["bkt/dir/x1.csv", "bkt/dir/x2.csv"]),
    ("gs://bkt/dir/x[2-9].csv", ["bkt/dir/x2.csv"]),
    ("gs://bkt/*/x1.csv", ["bkt/dir/x1.csv"]),
    ("gs://b*/top.csv", ["bkt/top.csv"]),
    ("gs://bkt/nope*", []),
    ("gs://bkt/**/*.csv", ["bkt/dir/sub/deep.csv", "bkt/dir/x1.csv", "bkt/dir/x2.csv", "bkt/top.csv"]),
])
def test_glob(tree, url, expected):
    assert names(open_(url)) == expected


def test_glob_does_not_list_whole_bucket(tree):
    open_("gs://bkt/*.csv")
    listings = [q for path, q in tree.requests if path == "b/bkt/o"]
    assert listings and all(q.get("delimiter") == "/" for q in listings)


def test_special_characters(gcs):
    for name in ["a[1].csv", "$HOME.csv", "h#123.csv", "sp ace?.csv", "v#77"]:
        gcs.put("bkt", f"d[0]/{name}", b"a\n1\n")
    sheet = open_("gs://bkt")
    sheet = load(sheet.open_rows(sheet.rows)[0])
    assert len(sheet.rows) == 5
    for s in sheet.open_rows(sheet.rows):
        assert not isinstance(s, GSDirSheet)
        assert load(s).nRows


def test_missing_path_reports_error(gcs):
    gcs.put("bkt", "a.csv", b"")
    for url in ["gs://bkt/missing", "gs://missing"]:
        with pytest.raises(Exception, match="unable to open"):
            list(vd.openSource(url).iterload())


@pytest.mark.parametrize("ext, compress", [("gz", gzip.compress), ("bz2", bz2.compress), ("xz", lzma.compress)])
def test_compressed(gcs, ext, compress):
    gcs.put("bkt", f"c.csv.{ext}", compress("a,b\né,2\n".encode()))
    assert cells(open_(f"gs://bkt/c.csv.{ext}")) == [["é", "2"]]


def test_encoding(gcs):
    gcs.put("bkt", "l.csv", "a\né\n".encode("latin1"))
    vd.options.encoding = "latin1"
    try:
        assert cells(open_("gs://bkt/l.csv")) == [["é"]]
    finally:
        vd.options.encoding = "utf-8-sig"


def test_filetypes(gcs):
    gcs.put("bkt", "data", b'{"a": 1}\n{"a": 2}\n')
    gcs.put("bkt", "odd.zzz", b"one\ntwo\n")
    assert cells(open_("gs://bkt/data", filetype="jsonl")) == [[1], [2]]
    assert open_("gs://bkt/odd.zzz").nRows == 2  # unknown extension falls back to txt


def test_read_only(tree):
    s = open_("gs://bkt")
    path = s.open_rows([row(s, "top.csv")])[0].source
    with pytest.raises(Exception, match="read-only"):
        path.open("w")


def test_join(tree):
    sheet = open_("gs://bkt/dir/x*.csv")
    assert sorted(r[-2:] for r in cells(load(sheet.join_rows(sheet.rows)))) == [["3", "4"], ["5", "6"]]


def test_versions(gcs, tmp_path):
    gcs.put("bkt", "v.csv", b"a\nold\n")
    gcs.put("bkt", "v.csv", b"a\nnew\n")
    gcs.put("bkt", "gone.csv", b"a\ngone\n")
    gcs.delete("bkt", "gone.csv")
    sheet = open_("gs://bkt")
    assert names(sheet) == ["v.csv"]

    sheet.toggle_versioning()
    vd.sync()
    assert names(sheet) == ["gone.csv", "v.csv", "v.csv"]
    vd.clearCaches()
    assert "latest" in [c.name for c in sheet.visibleCols]
    assert [sheet.column("latest").getTypedValue(r) for r in sheet.rows] == [False, False, True]
    assert [cells(load(s)) for s in sheet.open_rows(sheet.rows)] == [[["gone"]], [["old"]], [["new"]]]
    assert names(open_("gs://bkt/v*")) == ["bkt/v.csv"]  # other sheets are unaffected

    sheet.download_rows(sheet.rows, tmp_path)
    vd.sync()
    assert sorted(p.read_text() for p in tmp_path.iterdir()) == ["a\ngone\n", "a\nnew\n", "a\nold\n"]

    sheet.toggle_versioning()
    vd.sync()
    assert names(sheet) == ["v.csv"]

    vd.options.gs_version_aware = True
    assert names(open_("gs://bkt/v*")) == ["bkt/v.csv", "bkt/v.csv"]


def test_refresh(tree):
    sheet = open_("gs://bkt/dir")
    tree.put("bkt", "dir/new.csv", b"")
    assert "new.csv" not in names(load(sheet))
    sheet.refresh_path(sheet.source.key)
    vd.sync()
    assert "new.csv" in names(sheet)


def test_download_row(tree, tmp_path):
    sheet = open_("gs://bkt")
    sheet.download_row(row(sheet, "top.csv"), tmp_path / "renamed.csv")
    sheet.download_row(row(sheet, "top.csv"), tmp_path)
    sheet.download_row(row(sheet, "dir"), tmp_path / "d")
    vd.sync()
    found = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()}
    assert found == {"renamed.csv", "top.csv", "d/x1.csv", "d/x2.csv", "d/sub/deep.csv"}
    assert (tmp_path / "top.csv").read_bytes() == b"a,b\n1,2\n"


def test_download_confirms_overwrite(tree, tmp_path):
    (tmp_path / "top.csv").write_text("precious")
    sheet = open_("gs://bkt")
    with pytest.raises(Exception, match="already exists"):
        sheet.download_row(row(sheet, "top.csv"), tmp_path)
    vd.sync()
    assert (tmp_path / "top.csv").read_text() == "precious"


def test_download_stays_within_directory(gcs, tmp_path):
    gcs.put("bkt", "dir/../../evil", b"x")
    gcs.put("bkt", "dir/ok", b"x")
    gcs.put("bkt", "../evil2", b"x")
    sheet = open_("gs://bkt")
    sheet.download_row(row(sheet, "dir"), tmp_path / "a" / "b")
    vd.sync()
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == ["ok"]
    with pytest.raises(Exception, match="outside"):
        sheet.download_rows([row(sheet, "..")], tmp_path / "c")
