# visidata-gs

Browse Google Cloud Storage buckets in [VisiData](https://visidata.org), modeled on its built-in S3 loader. Read-only: it never writes to or deletes from a bucket.

## Install

VisiData loads the plugin automatically once it is installed in the same environment:

```sh
uv tool install visidata --with-editable /path/to/visidata-gs   # uv
pipx inject --editable visidata /path/to/visidata-gs            # pipx
pip install /path/to/visidata-gs                                # pip
```

For credentials, run `gcloud auth application-default login` (this is separate from `gcloud auth login`), or set `GOOGLE_APPLICATION_CREDENTIALS`.

## Use

```sh
vd gs://                              # buckets in the default project
vd gs:// --gs-project my-project      # buckets in another project
vd gs://bucket/path/                  # a directory
vd gs://bucket/path/data.csv.gz       # a file
vd 'gs://bucket/logs/2024-*.csv'      # a glob; ** matches any depth
vd gs://bucket/path -r                # list recursively
vd gs://gcp-public-data-landsat --gs-anon    # a public bucket, without credentials
```

| Key | Command | Action |
|---|---|---|
| `Enter` / `g Enter` | `gs-open-row(s)` | open current / selected entries |
| `&` | `gs-join-rows` | open selected entries and append them into one sheet |
| `x` / `gx` | `gs-download-row(s)` | download current / selected entries |
| `Ctrl+V` | `gs-toggle-versioning` | show/hide old object versions |
| `z Ctrl+R` / `gz Ctrl+R` | `gs-refresh-sheet(-all)` | clear the listing cache for this path / everywhere, then reload |

| Option | Default | |
|---|---|---|
| `gs_anon` | `False` | access public buckets without credentials |
| `gs_project` | | project whose buckets are listed by `gs://` |
| `gs_glob` | `True` | treat `*`, `?` and `[` in paths as wildcards |
| `gs_version_aware` | `False` | show all object versions |
| `gs_endpoint` | | alternate endpoint, e.g. a local emulator |

Listings are cached, so plain `Ctrl+R` does not pick up new objects; use `z Ctrl+R`. A `**` glob lists everything below the first wildcard, which can be slow in a large bucket. Formats whose loaders need a real local file (such as sqlite) must be downloaded first.

## Test

```sh
uv run --extra test pytest
```

## License

GPLv3, as this is derived from VisiData.
