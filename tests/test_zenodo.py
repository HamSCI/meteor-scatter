import http.server, io, json, tempfile, threading, unittest
from pathlib import Path
from unittest import mock
from meteor_scatter.zenodo import Zenodo, ZenodoError


class FakeTransport:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
    def __call__(self, method, url, headers, data):
        if hasattr(data, "read"):
            data = data.read()              # a file closes once the upload returns
        self.calls.append((method, url, headers, data))
        return self.replies.pop(0)


class ZenodoTests(unittest.TestCase):
    def test_create_sends_bearer_token_and_json(self):
        t = FakeTransport([(201, json.dumps({"id": "abc", "links": {"self_html": "https://z/abc"}}).encode())])
        z = Zenodo("https://sandbox.zenodo.org", "TOK", transport=t)
        rec = z.create_draft({"metadata": {}})
        self.assertEqual(rec["id"], "abc")
        m, url, h, data = t.calls[0]
        self.assertEqual((m, url), ("POST", "https://sandbox.zenodo.org/api/records"))
        self.assertEqual(h["Authorization"], "Bearer TOK")

    def test_upload_is_init_content_commit(self):
        t = FakeTransport([(201, b"{}"), (200, b"{}"), (200, b"{}")])
        z = Zenodo("https://z", "T", transport=t)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.zip"; p.write_bytes(b"PK")
            z.upload("abc", p)
        self.assertEqual([c[0] for c in t.calls], ["POST", "PUT", "POST"])
        self.assertTrue(t.calls[1][1].endswith("/api/records/abc/draft/files/a.zip/content"))
        self.assertEqual(t.calls[1][3], b"PK")

    def test_upload_quotes_key_in_paths_but_not_in_init_body(self):
        t = FakeTransport([(201, b"{}"), (200, b"{}"), (200, b"{}")])
        z = Zenodo("https://z", "T", transport=t)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "my shower.zip"; p.write_bytes(b"PK")
            z.upload("abc", p)
        self.assertEqual(json.loads(t.calls[0][3]), [{"key": "my shower.zip"}])
        self.assertTrue(t.calls[1][1].endswith("/draft/files/my%20shower.zip/content"))
        self.assertTrue(t.calls[2][1].endswith("/draft/files/my%20shower.zip/commit"))

    def test_error_status_raises_with_body(self):
        t = FakeTransport([(403, b'{"message": "no"}')])
        with self.assertRaises(ZenodoError) as cm:
            Zenodo("https://z", "T", transport=t).create_draft({})
        self.assertEqual(cm.exception.status, 403)
        self.assertEqual(cm.exception.body, b'{"message": "no"}')

    def test_no_publish_or_submit_anywhere(self):
        import meteor_scatter.zenodo as zmod
        src = Path(zmod.__file__).read_text()
        self.assertNotIn("submit-review", src)
        self.assertNotIn("/actions/publish", src)


class ZenodoRobustnessTests(unittest.TestCase):
    def test_trailing_slash_base_url(self):
        t = FakeTransport([(201, b"{}")])
        Zenodo("https://z/", "T", transport=t).create_draft({})
        self.assertEqual(t.calls[0][1], "https://z/api/records")

    def test_urlerror_becomes_zenodo_error(self):
        import urllib.error

        def boom(method, url, headers, data):
            raise urllib.error.URLError("connection refused")
        with self.assertRaises(ZenodoError) as cm:
            Zenodo("https://z", "T", transport=boom).create_draft({})
        self.assertEqual(cm.exception.status, 0)
        self.assertIn(b"connection refused", cm.exception.body)

    def test_socket_timeout_becomes_zenodo_error(self):
        def boom(method, url, headers, data):
            raise TimeoutError("timed out")
        with self.assertRaises(ZenodoError):
            Zenodo("https://z", "T", transport=boom).get_draft("abc")

    def test_upload_put_is_octet_stream(self):
        t = FakeTransport([(201, b"{}"), (200, b"{}"), (200, b"{}")])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.zip"; p.write_bytes(b"PK")
            Zenodo("https://z", "T", transport=t).upload("abc", p)
        self.assertEqual(t.calls[1][2]["Content-Type"], "application/octet-stream")
        self.assertEqual(t.calls[0][2]["Content-Type"], "application/json")

    def test_non_json_2xx_raises_zenodo_error(self):
        t = FakeTransport([(200, b"<html>maintenance</html>")])
        with self.assertRaises(ZenodoError) as cm:
            Zenodo("https://z", "T", transport=t).get_draft("abc")
        self.assertEqual(cm.exception.status, 200)

    def test_record_id_is_quoted(self):
        t = FakeTransport([(200, b"{}"), (200, b"{}"), (200, b"{}"), (200, b"{}"), (200, b"{}")])
        z = Zenodo("https://z", "T", transport=t)
        z.get_draft("a/b c"); z.committed_files("a/b c"); z.reserve_doi("a/b c")
        z.request_community("a/b c", "comm")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.zip"; p.write_bytes(b"PK")
            t.replies[:] = [(200, b"{}")] * 3
            z.upload("a/b c", p)
        for _, url, _, _ in t.calls:
            self.assertIn("/api/records/a%2Fb%20c/", url)

    def test_cross_host_redirect_drops_authorization(self):
        import urllib.request
        from meteor_scatter.zenodo import _SameHostRedirect
        req = urllib.request.Request("https://z/api/records/x/draft/files",
                                     headers={"Authorization": "Bearer TOK"}, method="GET")
        h = _SameHostRedirect()
        other = h.redirect_request(req, None, 302, "Found", {}, "https://s3.example/blob")
        self.assertNotIn("authorization", {k.lower() for k in other.headers})
        same = h.redirect_request(req, None, 302, "Found", {}, "https://z/elsewhere")
        self.assertIn("authorization", {k.lower() for k in same.headers})


class _NoWholeRead(io.BytesIO):
    """A file that refuses to be read whole, as a 3.5 GB package must not be."""
    largest = 0

    def read(self, n=-1):
        if n is None or n < 0:
            raise AssertionError("the package was read whole into memory")
        self.largest = max(self.largest, n)
        return super().read(n)


class StreamedUploadTests(unittest.TestCase):
    """AC0G-ND 2026-12-16: a 224 MB package went out in one write, whose 120 s
    limit covered the whole body, and timed out."""

    def _server(self):
        got = {}

        class H(http.server.BaseHTTPRequestHandler):
            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                got[self.command, self.path] = (dict(self.headers), self.rfile.read(n))
                self.send_response(200); self.send_header("Content-Length", "2")
                self.end_headers(); self.wfile.write(b"{}")
            do_POST = do_PUT = _do

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}", got

    def test_a_file_goes_out_in_blocks_with_its_length(self):
        base, got = self._server()
        body = bytes(range(256)) * 4096                     # 1 MiB
        f = _NoWholeRead(body)
        Zenodo(base, "T").upload_bytes("abc", "a.zip", f)
        headers, sent = got["PUT", "/api/records/abc/draft/files/a.zip/content"]
        self.assertEqual(sent, body)
        self.assertEqual(headers["Content-Length"], str(len(body)))
        self.assertNotIn("Transfer-Encoding", headers)
        self.assertLess(f.largest, len(body))

    def test_upload_by_path_streams_too(self):
        base, got = self._server()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.zip"; p.write_bytes(b"PK" * 5000)
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read whole")):
                Zenodo(base, "T").upload("abc", p)
        self.assertEqual(got["PUT", "/api/records/abc/draft/files/a.zip/content"][1], b"PK" * 5000)


class UploadBytesTests(unittest.TestCase):
    def test_upload_bytes_is_init_content_commit_with_the_given_key(self):
        t = FakeTransport([(201, b"{}"), (200, b"{}"), (200, b"{}")])
        Zenodo("https://z", "T", transport=t).upload_bytes("abc", "my shower.zip", b"PK\x03")
        self.assertEqual([c[0] for c in t.calls], ["POST", "PUT", "POST"])
        self.assertEqual(json.loads(t.calls[0][3]), [{"key": "my shower.zip"}])
        self.assertTrue(t.calls[1][1].endswith("/api/records/abc/draft/files/my%20shower.zip/content"))
        self.assertEqual(t.calls[1][3], b"PK\x03")
        self.assertEqual(t.calls[1][2]["Content-Type"], "application/octet-stream")
        self.assertTrue(t.calls[2][1].endswith("/draft/files/my%20shower.zip/commit"))

    def test_upload_by_path_delegates_to_upload_bytes(self):
        z = Zenodo("https://z", "T", transport=FakeTransport([]))
        seen = []
        z.upload_bytes = lambda rid, key, data: seen.append((rid, key, data.read()))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.zip"; p.write_bytes(b"PK")
            z.upload("abc", p)
        self.assertEqual(seen, [("abc", "a.zip", b"PK")])
