"""yt-dlp from PyPI (checksum, safe paths, staged until the next start) and the weekly helper-tool check.
python -m unittest test_dependency_updates"""
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import fastdl


def wheel(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


class FakePyPI(BaseHTTPRequestHandler):
    packages = {}  # name -> (version, wheel bytes, published sha256)

    def log_message(self, *a):
        pass

    def do_GET(self):
        parts = self.path.strip("/").split("/")
        if parts[-1] == "json":
            version, data, sha = self.packages[parts[-2]]
            body = json.dumps({"info": {"version": version}, "urls": [{
                "packagetype": "bdist_wheel", "filename": f"{parts[-2].replace('-', '_')}-{version}-py3-none-any.whl",
                "url": f"http://127.0.0.1:{self.server.server_port}/files/{parts[-2]}.whl", "digests": {"sha256": sha}}]}).encode()
        else:
            body = self.packages[parts[-1][:-len(".whl")]][1]
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class YtdlpUpdateTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.pylib = os.path.join(self.home, "pylib")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakePyPI)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.patches = [patch.object(fastdl, "PYLIB", self.pylib), patch.object(fastdl, "PYLIB_NEW", self.pylib + ".new"),
                        patch.object(fastdl, "PYPI", f"http://127.0.0.1:{self.server.server_port}/pypi")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.home, ignore_errors=True)

    def publish(self, package, version, files, sha=None):
        data = wheel(files)
        FakePyPI.packages[package] = (version, data, sha or hashlib.sha256(data).hexdigest())

    def test_newer_version_is_staged_then_installed_at_the_next_start(self):
        self.publish("yt-dlp", "2099.1.1", {"yt_dlp/__init__.py": "", "yt_dlp/version.py": "__version__ = '2099.1.1'\n",
                                            "yt_dlp-2099.1.1.dist-info/METADATA": "Version: 2099.1.1"})
        self.publish("yt-dlp-ejs", "9.9.9", {"yt_dlp_ejs/__init__.py": "", "yt_dlp_ejs-9.9.9.dist-info/METADATA": ""})
        staged = fastdl.update_ytdlp()
        self.assertEqual(sorted(staged), ["yt-dlp 2099.1.1", "yt-dlp-ejs 9.9.9"])
        self.assertFalse(os.path.exists(self.pylib), "nothing changes under a running FastDL")
        self.assertTrue(os.path.isfile(os.path.join(self.pylib + ".new", ".complete")))
        self.assertEqual(fastdl.update_ytdlp(), [], "the staged versions count as installed: no second download")
        with patch.object(fastdl, "FROZEN", False):
            self.assertTrue(fastdl.install_staged_pylib())
        self.assertTrue(os.path.isfile(os.path.join(self.pylib, "yt_dlp", "version.py")))
        self.assertFalse(os.path.exists(self.pylib + ".new"))

    def test_not_newer_is_left_alone(self):
        self.publish("yt-dlp", "2000.1.1", {"yt_dlp/__init__.py": ""})
        self.publish("yt-dlp-ejs", "0.0.1", {"yt_dlp_ejs/__init__.py": ""})
        with patch.object(fastdl, "_pylib_version", side_effect=lambda m: "2026.10.26" if m == "yt_dlp" else "0.8.0"):
            self.assertEqual(fastdl.update_ytdlp(), [])
        self.assertFalse(os.path.exists(self.pylib + ".new"))

    def test_checksum_mismatch_is_refused(self):
        self.publish("yt-dlp", "2099.1.1", {"yt_dlp/__init__.py": "tampered"}, sha="0" * 64)
        self.publish("yt-dlp-ejs", "0.0.1", {"yt_dlp_ejs/__init__.py": ""})
        with patch.object(fastdl, "_pylib_version", side_effect=lambda m: "0.8.0" if m == "yt_dlp_ejs" else "1"):
            with self.assertRaises(IOError):
                fastdl.update_ytdlp()
        self.assertFalse(os.path.exists(self.pylib + ".new"))
        self.assertFalse(os.path.exists(self.pylib + ".staging"), "nothing half-built is left behind")

    def test_unsafe_paths_in_a_wheel_are_refused(self):
        self.publish("yt-dlp", "2099.1.1", {"../../evil.py": "x"})
        self.publish("yt-dlp-ejs", "0.0.1", {"yt_dlp_ejs/__init__.py": ""})
        with patch.object(fastdl, "_pylib_version", side_effect=lambda m: "0.8.0" if m == "yt_dlp_ejs" else "1"):
            with self.assertRaises(IOError):
                fastdl.update_ytdlp()
        self.assertFalse(os.path.exists(os.path.join(self.home, "evil.py")))
        self.assertFalse(os.path.exists(self.pylib + ".new"))


class ToolUpdateTests(unittest.TestCase):
    def test_postponed_while_a_download_runs(self):
        with patch.object(fastdl, "_tools_busy", return_value=True):
            self.assertIn("all", fastdl.update_tools())

    def test_own_copy_is_refetched_only_when_its_published_checksum_changes(self):
        tools = tempfile.mkdtemp()
        try:
            exe = os.path.join(tools, "ffmpeg.exe")
            open(exe, "w").close()
            published = {"sha": "a" * 64}
            store = {}
            fake_open = lambda url, timeout=30: io.BytesIO(published["sha"].encode())
            with patch.object(fastdl, "TOOLS_DIR", tools), patch.object(fastdl, "_tools_busy", return_value=False), \
                    patch.object(fastdl, "find_tool", side_effect=lambda n: exe if n == "ffmpeg" else None), \
                    patch.object(fastdl.urllib.request, "urlopen", side_effect=fake_open), \
                    patch.object(fastdl, "settings", side_effect=lambda **kw: store.update(kw) or store), \
                    patch.object(fastdl, "fetch_tool") as fetch:
                self.assertEqual(fastdl.update_tools(), {"ffmpeg": "noted"})  # first look: taken as current
                self.assertEqual(fastdl.update_tools(), {})
                fetch.assert_not_called()
                published["sha"] = "b" * 64  # a new release
                self.assertEqual(fastdl.update_tools(), {"ffmpeg": "updated"})
                fetch.assert_called_once_with("ffmpeg", replace=True)
        finally:
            shutil.rmtree(tools, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
