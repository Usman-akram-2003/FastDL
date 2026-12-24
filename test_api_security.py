"""The localhost API: key required, no foreign sites, no framing, bounded requests. python -m unittest test_api_security"""
import base64
import http.client
import json
import os
import subprocess
import threading
import unittest
from unittest.mock import patch

import fastdl
import fastdl_account
fastdl_account.SUPABASE_URL = ""  # these tests are about other things: no sign-in (test_account covers it)


class ApiSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = fastdl.Server(("127.0.0.1", 0), fastdl.API)
        cls.port = cls.server.server_port
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.patch = patch.object(fastdl, "PORT", cls.port)
        cls.patch.start()

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, headers=None, body=b""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        sent = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        if method == "POST":
            sent.setdefault("Content-Length", str(len(body)))
        for k, v in sent.items():
            conn.putheader(k, v)
        conn.endheaders(body)
        response = conn.getresponse()
        result = (response.status, response)
        response.read()
        conn.close()
        return result

    def status(self, *args, **kw):
        return self.request(*args, **kw)[0]

    def test_key_is_required_for_everything_but_the_page(self):
        good = {"X-FastDL": fastdl.TOKEN}
        for path in ("/api/downloads", "/api/settings", "/api/update"):
            self.assertEqual(self.status("GET", path), 403, path)
            self.assertEqual(self.status("GET", path, {"X-FastDL": "1"}), 403, path)  # the old shared value
            self.assertEqual(self.status("GET", path, {"X-FastDL": fastdl.TOKEN[:-1] + "x"}), 403, path)
            self.assertEqual(self.status("GET", path, good), 200, path)
        self.assertEqual(self.status("POST", "/api/settings", {"X-FastDL": "1"}, b"{}"), 403)
        self.assertEqual(self.status("GET", "/"), 200)  # the page and its logo carry no secrets
        self.assertEqual(self.status("GET", "/logo.png"), 200)

    def test_fastdl_proves_itself_before_it_gets_the_key(self):
        self.assertTrue(fastdl.fastdl_answers())
        with patch.object(fastdl, "server_proof", return_value="0" * 64):  # a program without the key
            self.assertEqual(self.status("GET", "/api/hello?n=" + "a" * 24), 200)
        with patch.object(fastdl, "TOKEN", "x" * 43):
            theirs = fastdl.server_proof("a" * 24)
        self.assertNotEqual(theirs, fastdl.server_proof("a" * 24))
        for bad in ("", "short", "a" * 65, "a" * 20 + "%0a"):
            self.assertEqual(self.status("GET", "/api/hello?n=" + bad), 400, bad)
        self.assertEqual(self.status("GET", "/api/hello?n=" + "a" * 24, {"Host": "evil.example"}), 403)
        with patch.object(fastdl, "PORT", 1):
            self.assertFalse(fastdl.fastdl_answers())

    def test_foreign_hosts_and_sites_are_refused_even_with_the_key(self):
        good = {"X-FastDL": fastdl.TOKEN}
        self.assertEqual(self.status("GET", "/api/settings", {**good, "Host": f"evil.example:{self.port}"}), 403)
        self.assertEqual(self.status("GET", "/", {"Host": f"evil.example:{self.port}"}), 403)
        self.assertEqual(self.status("GET", "/api/settings", {**good, "Origin": "http://evil.example"}), 403)
        for origin in ("chrome-extension://abcdefghijklmnopabcdefghijklmnop", "moz-extension://1a2b-3c4d", f"http://127.0.0.1:{self.port}"):
            self.assertEqual(self.status("GET", "/api/settings", {**good, "Origin": origin}), 200, origin)

    def test_preflight_is_never_answered(self):
        code, response = self.request("OPTIONS", "/api/downloads", {"Origin": "http://evil.example", "Access-Control-Request-Headers": "x-fastdl"})
        self.assertEqual(code, 501)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_page_cannot_be_framed(self):
        _, response = self.request("GET", "/")
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))

    def test_request_size_is_bounded(self):
        good = {"X-FastDL": fastdl.TOKEN}
        self.assertEqual(self.status("POST", "/api/show", {**good, "Content-Length": "-1"}), 413)
        self.assertEqual(self.status("POST", "/api/show", {**good, "Content-Length": str(fastdl.MAX_BODY + 1)}), 413)
        self.assertEqual(self.status("POST", "/api/show", {**good, "Content-Length": "abc"}), 400)

    def test_key_is_stored_and_reused(self):
        with open(fastdl.TOKEN_FILE, encoding="ascii") as f:
            self.assertEqual(f.read().strip(), fastdl.TOKEN)
        self.assertGreaterEqual(len(fastdl.TOKEN), 32)
        self.assertEqual(fastdl.load_token(), fastdl.TOKEN)

    def test_network_folders_are_refused(self):
        for bad in ("relative\\dir", "\\\\evil\\share", "//evil/share\\x", "\\\\evil.example@80\\dav"):
            self.assertIsNotNone(fastdl.folder_error(bad), bad)
        for good in ("C:\\Downloads", "Z:\\Mapped", "\\\\?\\C:\\long\\path"):
            if os.name == "nt":
                self.assertIsNone(fastdl.folder_error(good), good)
        body = json.dumps({"folder": "\\\\evil\\share"}).encode()
        self.assertEqual(self.status("POST", "/api/settings", {"X-FastDL": fastdl.TOKEN}, body), 400)

    def test_update_address_cannot_be_set_through_the_api(self):
        before = fastdl.options()["update_url"]
        body = json.dumps({"update_url": "https://attacker.example/latest.json"}).encode()
        self.assertEqual(self.status("POST", "/api/settings", {"X-FastDL": fastdl.TOKEN}, body), 200)
        self.assertEqual(fastdl.options()["update_url"], before)

    def test_theme_setting_persists_valid_values_only(self):
        before = fastdl.options()["theme"]
        try:
            for val, expected in (("light", "light"), ("system", "system"), ("dark", "dark"), ("neon-purple", "dark")):
                body = json.dumps({"theme": val}).encode()
                self.assertEqual(self.status("POST", "/api/settings", {"X-FastDL": fastdl.TOKEN}, body), 200)
                self.assertEqual(fastdl.options()["theme"], expected)
        finally:
            fastdl.settings(theme=before)

    @unittest.skipUnless(os.name == "nt", "the native launcher is PowerShell")
    def test_native_launcher_replies_with_the_key(self):
        # a listener on FastDL's port makes the script skip starting FastDL; stdout must be exactly one native message
        script = fastdl.launcher_ps("never started")
        encoded = base64.b64encode(script.encode("utf-16-le")).decode()
        out = subprocess.run(["powershell", "-NoProfile", "-EncodedCommand", encoded], stdin=subprocess.DEVNULL, capture_output=True, timeout=180).stdout
        length = int.from_bytes(out[:4], "little")
        self.assertEqual(len(out) - 4, length, out)
        self.assertEqual(json.loads(out[4:]), {"token": fastdl.TOKEN})


if __name__ == "__main__":
    unittest.main()
