"""Links that stop working halfway (403): the download gets a working link and finishes, byte-exact."""
import http.server
import os
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import fastdl
fastdl.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")  # never the user's real settings

DATA = os.urandom(6_000_000)
BUDGET = 1_500_000  # bytes a signed link serves before it expires


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", **headers):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        s = self.server
        kind, _, rest = self.path[1:].partition("/")
        with self.lock:
            s.seen.append((self.path, self.headers.get("Cookie")))
            if kind == "sign":  # redirects to a newly signed link
                s.token, s.left = s.token + 1, BUDGET
                return self.reply(302, Location=f"http://localhost:{s.server_port}/signed/{s.token}/file.bin")
            if kind == "hls.m3u8":
                s.token, s.left = s.token + 1, BUDGET
                lines = "".join(f"#EXTINF:4,\n/signed/{s.token}/seg{i}.ts\n" for i in range(12))
                return self.reply(200, f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n{lines}#EXT-X-ENDLIST\n".encode(),
                                  Content_Type="application/vnd.apple.mpegurl")
            seg = re.search(r"seg(\d+)\.ts", self.path)
            # a playlist's pieces are fetched several at once, in any order: each playlist's links reach 4 pieces further
            dead = int(seg[1]) >= 4 * s.token if seg else s.left <= 0
            if kind == "signed" and (int(rest.split("/")[0]) != s.token or dead):
                return self.reply(403)
            if kind == "busy" and s.left <= 0 and s.refusals > 0:  # a refusal that passes: the link itself is fine
                s.refusals -= 1
                return self.reply(403)
            if kind in ("limited", "limited-silent"):  # 3 connections per visitor; "limited" says why, as pixeldrain does
                if s.open >= s.allow:
                    s.refused += 1
                    return self.reply(403, b"" if kind != "limited" else b'{"success":false,"value":"max_concurrent_downloads",'
                                      b'"message":"You have reached the maximum number of open download connections."}')
                s.open += 1
            data = DATA[int(seg[1]) * 500_000:][:500_000] if seg else DATA
            rng = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            a, b = (int(rng[1]), min(int(rng[2] or len(data)), len(data) - 1)) if rng else (0, len(data) - 1)
            s.left -= b - a + 1
        if kind.startswith("limited"):
            try:
                time.sleep(0.15 if b > a else 0)
                return self.reply(206, data[a:b + 1], Content_Range=f"bytes {a}-{b}/{len(data)}")
            finally:
                with self.lock:
                    s.open -= 1
        if rng:
            self.reply(206, data[a:b + 1], Content_Range=f"bytes {a}-{b}/{len(data)}")
        else:
            self.reply(200, data)


class LinkRenewal(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.srv.open, self.srv.allow, self.srv.refused = 0, 3, 0
        self.srv.token, self.srv.left, self.srv.refusals, self.srv.seen = 0, BUDGET, 0, []
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.tmp = tempfile.TemporaryDirectory()
        waits = patch.object(fastdl.Download, "RENEW_WAITS", (0, 0.1, 0.1))
        waits.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(waits.stop)

    def check(self, d, data=DATA):
        self.assertEqual(d.status, "done", d.error)
        with open(d.dest, "rb") as f:
            self.assertTrue(f.read() == data, "byte-exact")

    def test_temporary_refusal_is_asked_again(self):
        self.srv.refusals = 3
        d = fastdl.Download(f"{self.base}/busy/file.bin", self.tmp.name, conns=4)
        d.range_cap = 250_000
        d.run()
        self.assertEqual(self.srv.refusals, 0, "the server did refuse")
        self.check(d)

    def test_redirect_source_gives_new_links_as_often_as_needed(self):
        self.srv.token = 1
        d = fastdl.Download(f"http://localhost:{self.srv.server_port}/signed/1/file.bin", self.tmp.name,
                            {"Cookie": "secret=1"}, conns=2)
        d.source, d.range_cap = f"{self.base}/sign/file.bin", 250_000
        d.run()
        self.check(d)
        self.assertGreaterEqual(self.srv.token, 4, "one renewal isn't enough for this file")
        self.assertFalse([p for p, c in self.srv.seen if p.startswith("/sign/") and c], "cookies stay with their site")

    def test_a_connection_limit_is_not_an_expired_link(self):
        for kind in ("limited", "limited-silent"):
            self.srv.refused = 0
            fastdl.settings(host_conns={})  # FastDL remembers a site's limit: forget it between the two
            d = fastdl.Download(f"{self.base}/{kind}/{kind}.bin", self.tmp.name, conns=12)
            d.range_cap = 250_000
            with patch.object(d, "_refresh_link", side_effect=d._refresh_link) as renew:
                d.run()
            self.check(d)
            if kind == "limited":
                renew.assert_not_called()  # it said why: the link is fine
                self.assertLess(d.conns, 12, "and FastDL opened fewer")
            self.assertGreater(self.srv.refused, 0, "the server did refuse")

    def test_a_finished_download_does_not_fail_over_a_hint(self):
        d = fastdl.Download(f"{self.base}/plain/hint.bin", self.tmp.name)
        with patch.object(fastdl, "learn_conns", side_effect=PermissionError("the antivirus has settings.json")):
            d.run()
        self.check(d)

    def test_a_full_site_is_named_not_called_expired(self):
        self.srv.allow = 0  # other downloads use up every connection
        d = fastdl.Download(f"{self.base}/limited/full.bin", self.tmp.name)
        d.run()
        self.assertEqual((d.status, d.expired), ("error", False))
        self.assertIn("maximum number of open download connections", d.error)

    def test_link_that_stays_dead_ends_with_an_error(self):
        d = fastdl.Download(f"{self.base}/signed/0/file.bin", self.tmp.name, conns=2)
        d.range_cap = 250_000
        d.run()
        self.assertEqual((d.status, d.expired), ("error", True))
        self.assertGreater(d.done, 0, "the part is kept")

    def test_video_streams_are_looked_up_again(self):
        srv, base = self.srv, self.base

        class Extractor:
            def __init__(self, options):
                self.params = options

            __enter__ = lambda self: self
            __exit__ = lambda self, *a: None
            prepare_filename = lambda self, info: os.path.join(self.params["paths"]["home"], "clip.mp4")

            def extract_info(self, *a, **k):
                srv.token, srv.left = srv.token + 1, BUDGET
                return {"format_id": "22", "ext": "mp4", "protocol": "http", "url": f"{base}/signed/{srv.token}/v.mp4",
                        "downloader_options": {"http_chunk_size": 250_000}}

        d = fastdl.Video("https://video.example/watch", self.tmp.name, conns=2)
        with patch("yt_dlp.YoutubeDL", Extractor), patch.object(fastdl, "find_tool", return_value="ffmpeg"), \
                patch.object(fastdl, "ytdlp_auth", return_value={}):
            d.run()
        self.check(d)
        self.assertGreaterEqual(srv.token, 4)

    def test_hls_pieces_continue_with_new_links(self):
        d = fastdl.Video(f"{self.base}/hls.m3u8", self.tmp.name)
        with patch.object(fastdl, "find_tool", side_effect=lambda n: "ffmpeg"), patch.object(fastdl, "ytdlp_auth", return_value={}), \
                patch("yt_dlp.postprocessor.FFmpegFixupM3u8PP.run", lambda self, info: ([], info)):
            d.run()
        self.check(d)
        self.assertGreaterEqual(self.srv.token, 3)


if __name__ == "__main__":
    unittest.main()
