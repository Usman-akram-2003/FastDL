"""Regression tests for Section 4 runtime optimizations: settings cache, find_tool cache, HTTP/1.1 keep-alive & gzip."""
import gzip
import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

import fastdl


class RuntimePerfTests(unittest.TestCase):
    def test_settings_cache_reuses_reads_and_invalidates_on_change(self):
        real_file = fastdl.SETTINGS_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = os.path.join(td, "settings.json")
                fastdl.SETTINGS_FILE = cfg
                fastdl.settings(conns=12, theme="dark")

                # Repeated reads hit memory cache instead of reopening the file
                with patch("builtins.open", side_effect=AssertionError("should not reopen settings.json")):
                    s1 = fastdl.settings()
                    s2 = fastdl.settings()
                self.assertEqual(s1["conns"], 12)
                # Returned dicts are copies, so mutating s1 must not corrupt the cache
                s1["conns"] = 999
                self.assertEqual(s2["conns"], 12)

                # External file change invalidates the cache via mtime/size signature
                with open(cfg, "w", encoding="utf-8") as f:
                    json.dump({"conns": 16, "theme": "light", "extra": "changed"}, f)
                s3 = fastdl.settings()
                self.assertEqual(s3["conns"], 16)
                self.assertEqual(s3["theme"], "light")
        finally:
            fastdl.SETTINGS_FILE = real_file

    def test_find_tool_caches_hits_and_avoids_repeated_winget_globs(self):
        real_dir = fastdl.TOOLS_DIR
        try:
            with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as winget_dir:
                fastdl.TOOLS_DIR = td
                fastdl.clear_tool_cache()
                fake_exe = os.path.join(winget_dir, "winget_tool.exe")
                with open(fake_exe, "wb") as f:
                    f.write(b"MZ")

                calls = []

                def fake_glob(pattern, recursive=False):
                    calls.append(pattern)
                    return [fake_exe]

                with patch("fastdl.shutil.which", return_value=None), patch("fastdl.glob.glob", side_effect=fake_glob):
                    first = fastdl.find_tool("winget_tool")
                    second = fastdl.find_tool("winget_tool")

                self.assertEqual(first, fake_exe)
                self.assertEqual(second, fake_exe)
                self.assertEqual(len(calls), 1, "second find_tool() call must use cache instead of globbing WinGet")
        finally:
            fastdl.TOOLS_DIR = real_dir
            fastdl.clear_tool_cache()

    def test_api_supports_http11_keepalive_and_gzip_for_ui(self):
        srv = fastdl.Server(("127.0.0.1", 0), fastdl.API)
        port = srv.server_address[1]
        real_port = fastdl.PORT
        fastdl.PORT = port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            # 1st request on the connection: gzipped UI HTML
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}", "Accept-Encoding": "gzip"})
            r1 = conn.getresponse()
            body1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.version, 11)
            self.assertEqual(r1.getheader("Content-Encoding"), "gzip")
            html = gzip.decompress(body1).decode("utf-8")
            self.assertIn("FastDL", html)
            self.assertLess(len(body1), len(html.encode("utf-8")) // 2)

            # 2nd request reuses the SAME keep-alive TCP socket
            conn.request("GET", "/api/downloads", headers={"Host": f"127.0.0.1:{port}", "X-FastDL": fastdl.TOKEN})
            r2 = conn.getresponse()
            body2 = r2.read()
            self.assertEqual(r2.status, 200)
            self.assertIsInstance(json.loads(body2.decode("utf-8")), list)
        finally:
            conn.close()
            fastdl.PORT = real_port
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
