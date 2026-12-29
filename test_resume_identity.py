"""A resumed or mirrored download must be the same file, not just the same length. python -m unittest test_resume_identity"""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fastdl
fastdl.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")  # never the user's real settings

SIZE = 100_000
V1 = bytes(i % 251 for i in range(SIZE))
V2 = bytes((i * 7 + 3) % 251 for i in range(SIZE))  # same length, different bytes
FILES = {"/v1.bin": (V1, '"v1"'), "/v2.bin": (V2, '"v2"'), "/weak.bin": (V1, 'W/"x"'), "/mirror.bin": (V2, '"m"')}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        data, etag = FILES[self.path.split("?")[0]]
        a, b = 0, len(data) - 1
        if self.headers.get("Range"):
            a, b = map(int, self.headers["Range"][6:].split("-"))
            b = min(b, len(data) - 1)
        self.send_response(206 if self.headers.get("Range") else 200)
        if self.headers.get("Range"):
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", "Wed, 01 Jan 2025 00:00:00 GMT")
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        self.wfile.write(data[a:b + 1])

    def log_message(self, *args):
        pass


class ResumeIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_validator_prefers_strong_etag_then_last_modified(self):
        self.assertEqual(fastdl.probe(self.base + "/v1.bin", {}).validator, '"v1"')
        self.assertEqual(fastdl.probe(self.base + "/weak.bin", {}).validator, "Wed, 01 Jan 2025 00:00:00 GMT")
        self.assertEqual(fastdl.validator_of({}), "")

    def resume(self, path, saved_validator):
        """Half of an earlier download (V1's first half) is on disk; run the rest from `path`."""
        url = self.base + path
        with tempfile.TemporaryDirectory() as folder:
            dest = os.path.join(folder, os.path.basename(path))
            with open(dest + ".fdpart", "wb") as f:
                f.write(V1[:SIZE // 2] + b"\0" * (SIZE - SIZE // 2))
            meta = {"url": url, "size": SIZE, "segs": [[SIZE // 2, SIZE - 1]]}
            if saved_validator is not None:
                meta["validator"] = saved_validator
            with open(dest + ".fdl", "w") as f:
                json.dump(meta, f)
            d = fastdl.Download(url, folder)
            d.run()
            self.assertEqual(d.status, "done", d.error)
            with open(dest, "rb") as f:
                return f.read()

    def test_resume_continues_the_same_version(self):
        self.assertEqual(self.resume("/v1.bin", '"v1"'), V1)

    def test_resume_of_an_old_resume_file_without_validator_still_continues(self):
        self.assertEqual(self.resume("/v1.bin", None), V1)

    def test_same_length_but_changed_file_starts_over(self):
        self.assertEqual(self.resume("/v2.bin", '"v1"'), V2)  # not V1's first half glued to V2's second half

    def test_mirror_with_the_same_size_but_other_content_is_left_out(self):
        d = fastdl.Download(self.base + "/v1.bin")
        d.size, d.mirrors = SIZE, [self.base + "/v1.bin?copy", self.base + "/mirror.bin"]
        self.assertEqual(d._check_mirrors(self.base + "/v1.bin"), [self.base + "/v1.bin?copy"])


if __name__ == "__main__":
    unittest.main()
