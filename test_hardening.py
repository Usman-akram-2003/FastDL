"""Hostile websites, torrents and updates: cookies stay with their site, files stay in their folder.
python -m unittest test_hardening"""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import fastdl
fastdl.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")  # never the user's real settings

COOKIE = {"Cookie": "session=secret", "Referer": "https://a.example/"}


class Cookies(unittest.TestCase):
    def test_which_site_may_get_them(self):
        ok = fastdl.may_get_cookies
        self.assertTrue(ok("https://a.example.com/x", "https://cdn.example.com/y"))
        self.assertTrue(ok("http://example.com/", "https://example.com/"))
        self.assertFalse(ok("https://example.com/", "http://example.com/"), "never from https down to http")
        self.assertFalse(ok("https://example.com/", "https://other.com/"))
        self.assertFalse(ok("https://shop.co.uk/", "https://evil.co.uk/"))
        self.assertTrue(ok("https://www.shop.co.uk/", "https://cdn.shop.co.uk/"))
        self.assertFalse(ok("http://[::1]/", "http://[::2]/"))

    def test_every_request_of_a_download(self):
        d = fastdl.Download("https://a.example/f.bin", tempfile.gettempdir(), dict(COOKIE))
        self.assertIn("Cookie", d._send("https://cdn.a.example/f.bin"))
        self.assertNotIn("Cookie", d._send("https://b.example/f.bin"))
        d._move_to("https://b.example/f.bin")  # a redirect to a CDN
        self.assertNotIn("Cookie", d.headers)
        self.assertNotIn("Cookie", d._send("https://b.example/f.bin"), "b must not get a's cookies as if they were its own")

    def test_over_real_redirects(self):
        seen = {}

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                host = self.headers["Host"].split(":")[0]
                seen.setdefault(host, []).append(self.headers.get("Cookie"))
                if host == "127.0.0.1":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.2:{srv.server_port}/file.bin")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                body = b"x" * 300_000
                a, b = 0, len(body) - 1
                if (r := self.headers.get("Range")):
                    a, b = r[6:].split("-")
                    a, b = int(a), min(int(b or len(body) - 1), len(body) - 1)
                self.send_response(206 if r else 200)
                if r:
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(body)}")
                self.send_header("Content-Length", str(b - a + 1))
                self.end_headers()
                self.wfile.write(body[a:b + 1])

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                d = fastdl.Download(f"http://127.0.0.1:{srv.server_port}/go", folder, dict(COOKIE))
                d.run()
                self.assertEqual(d.status, "done", d.error)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(set(seen["127.0.0.1"]), {"session=secret"})
        self.assertEqual(set(seen["127.0.0.2"]), {None}, "another site never sees the cookies")


def torrent(folder, name, files):
    t = fastdl.Torrent("magnet:?xt=urn:btih:abc", folder)
    t.gid = "g"
    reply = [{"index": str(i), "length": "1", "completedLength": "1", "path": p} for i, p in enumerate(files, 1)]
    with patch.object(fastdl, "aria2", side_effect=lambda m, *a: reply if m == "getFiles" else None):
        t._read_files()
    t.gid, t.status = None, "paused"
    return t


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "Downloads")
        os.makedirs(self.dir)
        self.outside = os.path.join(tmp.name, "mine.txt")
        self.put(self.outside)

    def put(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("x")
        return path

    def test_a_torrents_folder_is_where_aria2_writes(self):
        # aria2 1.37 reports the name "..\x" as it is but writes to "..%5Cx"
        t = torrent(self.dir, r"..\x", [f"{self.dir}/..%5Cx/a.bin"])
        self.assertEqual(t.dest, os.path.join(self.dir, "..%5Cx"))
        for bad in (f"{self.dir}/../mine.txt", "C:/x/y" if os.name == "nt" else "/x/y", "//server/share/f", self.dir):
            with self.assertRaises(IOError):
                torrent(self.dir, "x", [bad])

    def test_removing_a_torrent_leaves_the_users_other_files(self):
        t = torrent(self.dir, "Video", [f"{self.dir}/Video/a.mkv", f"{self.dir}/Video/sub/b.srt"])
        own = [self.put(os.path.join(self.dir, f["path"])) for f in t.files]
        other = self.put(os.path.join(self.dir, "Video", "holiday.mp4"))
        fastdl.Manager()._delete_files(t)
        self.assertEqual([os.path.exists(p) for p in own], [False, False])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "Video", "sub")), "its own empty folder goes")
        self.assertTrue(os.path.exists(other))

    def test_the_file_list_survives_a_restart_but_a_dangerous_path_does_not(self):
        m = fastdl.Manager()
        m.path, m.kick = os.path.join(self.dir, "list.json"), lambda: None
        t = torrent(self.dir, "Show", [f"{self.dir}/Show/a.mkv"])
        t.status = "done"
        evil = torrent(self.dir, "x", [f"{self.dir}/x/a.mkv"])
        evil.status, evil.dest = "done", os.path.join(self.dir, "..", "mine.txt")  # as an older version may have saved it
        m.items = {t.id: t, evil.id: evil}
        m.dirty = True
        m.save()
        again = fastdl.Manager()
        again.path, again.kick = m.path, lambda: None
        again.load()
        mine = self.put(os.path.join(self.dir, "Show", "a.mkv"))
        again._delete_files(again.items[t.id])
        self.assertFalse(os.path.exists(mine))
        self.assertIsNone(again.items[evil.id].dest)

    def test_a_saved_path_outside_the_folder_is_never_deleted(self):
        t = torrent(self.dir, "x", [f"{self.dir}/x/a.mkv"])
        t.status = "done"
        t.dest = os.path.join(self.dir, "..", "mine.txt")
        fastdl.Manager()._delete_files(t)
        self.assertTrue(os.path.exists(self.outside))

    def test_a_linked_torrent_is_fetched_by_fastdl(self):
        with patch.object(urllib.request, "urlopen") as u:
            u.return_value.__enter__.return_value.read.return_value = b"<html>log in</html>"
            with self.assertRaises(IOError):
                fastdl.torrent_bytes("https://a.example/t.torrent", COOKIE)
            u.return_value.__enter__.return_value.read.return_value = b"d4:infod4:name1:aee"
            self.assertTrue(fastdl.torrent_bytes("https://a.example/t.torrent", COOKIE))
            self.assertEqual(u.call_args[0][0].get_header("Cookie"), "session=secret")

    @unittest.skipUnless(os.name == "nt", "NTFS")
    def test_downloads_carry_windows_internet_mark(self):
        f = self.put(os.path.join(self.dir, "setup.exe"))
        fastdl.mark_from_internet(f, "https://user:pw@a.example/setup.exe?token=secret")
        with open(f + ":Zone.Identifier", encoding="utf-8") as s:
            mark = s.read()
        self.assertIn("ZoneId=3", mark)
        self.assertIn("HostUrl=https://a.example/\n", mark)
        self.assertNotIn("secret", mark)
        self.assertNotIn("pw", mark)
        inner = self.put(os.path.join(self.dir, "pack", "sub", "a.exe"))
        fastdl.mark_from_internet(os.path.join(self.dir, "pack"))
        self.assertTrue(os.path.exists(inner + ":Zone.Identifier"))
        fastdl.mark_from_internet(os.path.join(self.dir, "gone.exe"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "gone.exe")), "no empty file for a missing one")


@unittest.skipUnless(os.name == "nt", "Windows signatures")
class Updates(unittest.TestCase):
    def verdict(self, new, own, saved=None):
        kept = {}
        with patch.object(fastdl, "FROZEN", True), \
             patch.object(fastdl, "file_identity", side_effect=lambda p: own if p == fastdl.sys.executable else new), \
             patch.object(fastdl, "settings", side_effect=lambda **k: kept.update(k) or {"update_signer": saved}):
            return fastdl.update_problem("setup.exe", "1.19"), kept

    def test_who_and_what_may_be_installed(self):
        me = {"status": "Valid", "signer": "CN=FastDL", "version": "1.19.0.0"}
        other = {**me, "signer": "CN=Someone"}
        unsigned = {"status": "NotSigned", "signer": "", "version": "1.19.0.0"}
        self.assertEqual(self.verdict(unsigned, unsigned), (None, {}))
        self.assertIn("version", self.verdict({**unsigned, "version": "1.10.0.0"}, unsigned)[0], "no older one passed off as new")
        self.assertIn("signed", self.verdict(unsigned, me)[0])
        self.assertIn("signed", self.verdict(other, me)[0], "validly signed, but by somebody else")
        self.assertEqual(self.verdict(me, unsigned), (None, {"update_signer": "CN=FastDL"}))
        self.assertIn("signed", self.verdict(unsigned, unsigned, "CN=FastDL")[0], "once signed, always signed")

    def test_reading_a_real_file(self):
        with tempfile.TemporaryDirectory() as ps7:  # as when started from PowerShell 7: its modules come first and don't load
            module = os.path.join(ps7, "Microsoft.PowerShell.Security")
            os.makedirs(module)
            with open(os.path.join(module, "Microsoft.PowerShell.Security.psd1"), "w") as f:
                f.write("@{ModuleVersion='7.0.0.0'; PowerShellVersion='7.0'; CmdletsToExport='Get-AuthenticodeSignature'}")
            with patch.dict(os.environ, {"PSModulePath": ps7}):
                who = fastdl.file_identity(fastdl.POWERSHELL)
        self.assertEqual(who["status"], "Valid")
        self.assertIn("Microsoft", who["signer"])
        self.assertRegex(who["version"], r"^10\.0\.")


if __name__ == "__main__":
    unittest.main()
