"""Kept-alive connections, replacing slow connections, and the DNS fallback. python -m unittest test_connection_engine"""
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import fastdl
fastdl.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(), "settings.json")  # never the user's real settings

SIZE = 12 * (1 << 20)
DATA = bytes((i * 31 + 7) % 251 for i in range(SIZE))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # connections stay open between requests

    def log_message(self, *a):
        pass

    def do_GET(self):
        s = self.server
        with s.lock:
            idx = s.conn_index.setdefault(self.client_address, len(s.conn_index))
            s.requests += 1
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/forbidden":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        a, b = 0, SIZE - 1
        if self.headers.get("Range"):
            a, b = map(int, self.headers["Range"][6:].split("-"))
            b = min(b, SIZE - 1)
        body = DATA[a:b + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {a}-{b}/{SIZE}")
        self.send_header("Content-Length", str(len(body)))
        if self.path == "/idle-closer":  # says keep-alive, then hangs up: the next request on it must be retried
            self.send_header("Connection", "keep-alive")
            self.close_connection = True
        self.end_headers()
        if self.path == "/slow-first":  # the first two connections are slow, every later one is fast
            pause = 0.6 if idx < 2 else 0.05
            for i in range(0, len(body), 65536):
                self.wfile.write(body[i:i + 65536])
                self.wfile.flush()
                time.sleep(pause)
        else:
            self.wfile.write(body)


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.server.lock, self.server.conn_index, self.server.requests = threading.Lock(), {}, 0

    def download(self, path, **attrs):
        with tempfile.TemporaryDirectory() as folder:
            d = fastdl.Download(self.base + path, folder, conns=attrs.pop("conns", 3))
            for k, v in attrs.items():
                setattr(d, k, v)
            d.run()
            self.assertEqual(d.status, "done", d.error)
            with open(d.dest, "rb") as f:
                self.assertEqual(f.read(), DATA)
        return d

    def test_connections_are_reused_between_pieces(self):
        self.download("/file", range_cap=256 * 1024)  # 12 MB in 256 KB requests: dozens of them
        self.assertGreater(self.server.requests, 40)
        self.assertLess(len(self.server.conn_index), 12, f"{self.server.requests} requests used {len(self.server.conn_index)} connections")

    def test_connection_the_server_closed_while_idle_is_retried(self):
        self.download("/idle-closer", range_cap=1 << 20)

    def test_redirect_and_errors_go_through_urllib_the_same_way(self):
        d = fastdl.Download(self.base + "/redirect")
        with d._range_response(self.base + "/redirect", None, {"Range": "bytes=0-9"}) as r:
            self.assertEqual((r.status, len(r.read())), (206, 10))
        self.assertIn(self.base + "/redirect", d._nopool, "redirecting urls are left to urllib from then on")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            with d._range_response(self.base + "/forbidden", None, {"Range": "bytes=0-9"}):
                pass
        self.assertEqual(refused.exception.code, 403)
        d._close_pool()

    def test_a_proxy_means_urllib_not_a_direct_connection(self):
        d = fastdl.Download(self.base + "/file")
        with patch.object(fastdl.Download, "_proxied", return_value=True), patch.object(d, "_take_conn") as take:
            with d._range_response(self.base + "/file", None, {"Range": "bytes=0-9"}) as r:
                self.assertEqual(len(r.read()), 10)
            take.assert_not_called()

    def test_connection_far_slower_than_the_others_is_replaced(self):
        with patch.object(fastdl.Download, "SLOW_SCALE", 0.2):
            d = self.download("/slow-first", conns=4)
        self.assertTrue(any(w.get("restarts") for w in d.workers), "a slow connection should have been reconnected")
        self.assertGreater(len(self.server.conn_index), 4, "the reconnect opened a new connection")

    def test_replacement_is_off_under_a_speed_limit(self):
        d = fastdl.Download(self.base + "/file", conns=4)
        d.limit = 1 << 30
        d.workers = [{"info": "Receiving data...", "got": n} for n in (0, 0, 0, 0)]
        track = {"rows": {}}
        with patch.object(fastdl.Download, "SLOW_SCALE", 0.001):
            d._left = lambda: 1 << 30
            for step in range(5):
                for w, rate in zip(d.workers, (10, 10, 10, 1)):
                    w["got"] += rate * 1000
                d._replace_slow(time.time() + step, time.time() - 100, track)
        self.assertFalse(any(w.get("restart") for w in d.workers))

    def test_preallocate_part_sets_exact_size_quickly(self):
        with tempfile.TemporaryDirectory() as folder:
            p = os.path.join(folder, "sample.fdpart")
            t0 = time.perf_counter()
            fastdl._preallocate_part(p, 8 << 20)
            elapsed = time.perf_counter() - t0
            self.assertEqual(os.path.getsize(p), 8 << 20)
            self.assertLess(elapsed, 1.0)

    def test_tail_stall_rescues_slow_final_connection(self):
        d = fastdl.Download(self.base + "/file", conns=4)
        d.workers = [{"info": "Receiving data...", "got": 0}]
        track = {"rows": {}, "peak": 500_000}
        with patch.object(fastdl.Download, "SLOW_SCALE", 0.001), patch.object(fastdl.GLOBAL, "limit", 0):
            d._left = lambda: fastdl.MIN_SPLIT  # < 4 * MIN_SPLIT (tail region)
            t0 = time.time()
            for step in range(6):
                d.workers[0]["got"] += 100  # crawling at ~100 B/s
                d._replace_slow(t0 + step, t0 - 100, track)
        self.assertTrue(d.workers[0].get("restart"), "stalled tail worker on a fast line should be rescued")


class DnsTests(unittest.TestCase):
    def setUp(self):
        fastdl._dns_cache.clear()
        self.target = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.target.lock, self.target.conn_index, self.target.requests = threading.Lock(), {}, 0
        threading.Thread(target=self.target.serve_forever, daemon=True).start()

        outer = self

        class Doh(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.doh_asked.append(self.path)
                body = json.dumps({"Answer": [{"type": 1, "data": "127.0.0.1"}]}).encode() if "type=1" in self.path else b'{"Answer": []}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.doh_asked = []
        self.doh = ThreadingHTTPServer(("127.0.0.1", 0), Doh)
        threading.Thread(target=self.doh.serve_forever, daemon=True).start()
        self.servers = (f"http://127.0.0.1:{self.doh.server_port}/dns-query",)

    def tearDown(self):
        for s in (self.target, self.doh):
            s.shutdown()
            s.server_close()

    real_getaddrinfo = staticmethod(socket.getaddrinfo)

    def connect(self):
        return fastdl.fast_connect(("only-public-dns.test", self.target.server_port), timeout=5)

    def test_failing_windows_dns_falls_back_to_public_dns(self):
        def failing(host, *a, **kw):
            if host == "only-public-dns.test":
                raise socket.gaierror(socket.EAI_NONAME, "no such host")
            return self.real_getaddrinfo(host, *a, **kw)
        with patch.object(fastdl, "DOH_SERVERS", self.servers), patch.object(socket, "getaddrinfo", failing):
            self.connect().close()
            self.assertTrue(any("only-public-dns.test" in p for p in self.doh_asked))
            asked = len(self.doh_asked)
            self.connect().close()
            self.assertEqual(len(self.doh_asked), asked, "the answer is remembered")

    def test_slow_windows_dns_does_not_hold_the_connection_up(self):
        def slow(host, *a, **kw):
            if host == "only-public-dns.test":
                time.sleep(5)
            return self.real_getaddrinfo(host, *a, **kw)
        with patch.object(fastdl, "DOH_SERVERS", self.servers), patch.object(socket, "getaddrinfo", slow), \
                patch.object(fastdl, "DNS_SLOW", 0.3):
            began = time.monotonic()
            self.connect().close()
            self.assertLess(time.monotonic() - began, 3)

    def test_fallback_can_be_turned_off(self):
        def failing(host, *a, **kw):
            raise socket.gaierror(socket.EAI_NONAME, "no such host")
        with patch.object(fastdl, "DOH_SERVERS", self.servers), patch.object(socket, "getaddrinfo", failing), \
                patch.object(fastdl, "DNS_FALLBACK", False):
            with self.assertRaises(socket.gaierror):
                self.connect()
            self.assertEqual(self.doh_asked, [], "no name leaves the PC when the option is off")

    def test_addresses_never_use_the_public_dns(self):
        with patch.object(fastdl, "DOH_SERVERS", self.servers):
            fastdl.fast_connect(("127.0.0.1", self.target.server_port), timeout=5).close()
        self.assertEqual(self.doh_asked, [])


if __name__ == "__main__":
    unittest.main()
