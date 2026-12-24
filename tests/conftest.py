"""A minimal in-process fake of the parts of the GCS JSON API that gcsfs reads from."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from visidata import vd

import visidata_gs


class FakeGCS:
    def __init__(self):
        self.buckets = {}
        self.requests = []
        self.generation = 1000

    def put(self, bucket, name, data=b""):
        versions = self.buckets.setdefault(bucket, {}).setdefault(name, [])
        self.delete(bucket, name)
        self.generation += 1
        versions.append((data, {
            "kind": "storage#object", "bucket": bucket, "name": name, "size": str(len(data)),
            "generation": str(self.generation), "metageneration": "1",
            "timeCreated": "2024-01-02T03:04:05.678Z", "updated": "2024-01-02T03:04:05.678Z",
        }))

    def delete(self, bucket, name):
        for _, meta in self.buckets[bucket][name]:
            meta.setdefault("timeDeleted", "2024-02-02T00:00:00.000Z")

    def list(self, bucket, q):
        prefix, delim = q.get("prefix", ""), q.get("delimiter", "")
        items, prefixes = [], set()
        for name, versions in sorted(self.buckets[bucket].items()):
            for _, meta in versions:
                if not name.startswith(prefix) or ("timeDeleted" in meta and q.get("versions") != "true"):
                    continue
                rest = name[len(prefix):]
                if delim and delim in rest:
                    prefixes.add(prefix + rest.split(delim)[0] + delim)
                else:
                    items.append(meta)
        return {"kind": "storage#objects", "items": items, "prefixes": sorted(prefixes)}

    def get(self, bucket, name, q):
        for data, meta in self.buckets.get(bucket, {}).get(name, []):
            if meta["generation"] == q["generation"] if "generation" in q else "timeDeleted" not in meta:
                return data, meta


def make_handler(gcs):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def reply(self, status, body, **headers):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k.replace("_", "-"), v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            path = url.path.partition("/storage/v1/")[2]
            gcs.requests.append((path, q))
            if path == "b":
                items = [{"kind": "storage#bucket", "name": b, "updated": "2024-01-01T00:00:00Z"} for b in gcs.buckets]
                return self.reply(200, {"kind": "storage#buckets", "items": items})
            m = re.fullmatch(r"b/([^/]+)(?:/o(?:/(.+))?)?", path)
            bucket = m and m[1]
            if bucket not in gcs.buckets:
                return self.reply(404, {"error": {"code": 404, "message": "no bucket"}})
            if m[2]:
                found = gcs.get(bucket, unquote(m[2]), q)
                if not found:
                    return self.reply(404, {"error": {"code": 404, "message": "No such object"}})
                data, meta = found
                if q.get("alt") != "media":
                    return self.reply(200, meta)
                rng = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                if not rng:
                    return self.reply(200, data)
                start, end = int(rng[1]), int(rng[2] or len(data) - 1)
                part = data[start:end + 1]
                return self.reply(206, part, Content_Range=f"bytes {start}-{start + len(part) - 1}/{len(data)}")
            if path.endswith("/o"):
                return self.reply(200, gcs.list(bucket, q))
            return self.reply(200, {"kind": "storage#bucket", "name": bucket})

    return Handler


@pytest.fixture
def gcs():
    fake = FakeGCS()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fake))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    vd.options.gs_endpoint = f"http://127.0.0.1:{server.server_port}"
    vd.options.gs_anon = True
    vd.options.gs_project = "test-project"
    vd.options.gs_version_aware = False
    vd.options.dir_depth = 0
    vd.options.batch = True
    vd.options.overwrite = "c"
    vd.options.confirm = ""
    visidata_gs._filesystem.cache_clear()
    yield fake
    server.shutdown()
    server.server_close()
