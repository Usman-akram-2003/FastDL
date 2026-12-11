"""Google sign-in (Supabase) against a fake Supabase server. python -m unittest test_account"""
import base64
import hashlib
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import fastdl
import fastdl_account


class FakeSupabase(BaseHTTPRequestHandler):
    """Just enough of Supabase: PKCE sign-in, refresh tokens that rotate, check_in, logout."""
    challenge = None
    refresh = {}        # live refresh tokens
    answer = "active"   # what check_in says
    checkins = []
    blocked = False
    agents = []
    logouts = []
    refreshes = 0
    reject_access = False
    deleted = 0
    plan_reply = {"plan": "free", "plan_until": None}

    def log_message(self, *a):
        pass

    def reply(self, code, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def tokens(self):
        new = os.urandom(8).hex()
        FakeSupabase.refresh[new] = True
        return {"access_token": "access-" + new, "refresh_token": new,
                "user": {"email": "user@example.com", "user_metadata": {"full_name": "Test User"}}}

    def do_POST(self):
        FakeSupabase.agents.append(self.headers.get("User-Agent", ""))
        if FakeSupabase.blocked:  # Cloudflare's bot filter in front of the relay: plain text, no Supabase answer
            self.send_response(403); self.send_header("Content-Length", "16"); self.end_headers()
            return self.wfile.write(b"error code: 1010")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        assert self.headers["apikey"] == "anon-key"
        url = urllib.parse.urlparse(self.path)
        grant = urllib.parse.parse_qs(url.query).get("grant_type", [""])[0]
        if url.path == "/auth/v1/token" and grant == "pkce":
            made = base64.urlsafe_b64encode(hashlib.sha256(body["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if body["auth_code"] != "good-code" or made != FakeSupabase.challenge:
                return self.reply(400, {"error": "invalid_grant"})
            return self.reply(200, self.tokens())
        if url.path == "/auth/v1/token" and grant == "refresh_token":
            FakeSupabase.refreshes += 1
            if not FakeSupabase.refresh.pop(body["refresh_token"], None):  # used once, then replaced
                return self.reply(400, {"error": "invalid_grant"})
            return self.reply(200, self.tokens())
        if url.path == "/rest/v1/rpc/check_in":
            assert self.headers["Authorization"].startswith("Bearer access-")
            if FakeSupabase.reject_access:
                FakeSupabase.reject_access = False
                return self.reply(401, {"message": "JWT expired"})
            FakeSupabase.checkins.append(body)
            return self.reply(200, FakeSupabase.answer)
        if url.path == "/rest/v1/rpc/get_my_plan":
            assert self.headers["Authorization"].startswith("Bearer access-")
            if FakeSupabase.plan_reply is None:
                return self.reply(404, {"message": "not found"})
            return self.reply(200, FakeSupabase.plan_reply)
        if url.path == "/rest/v1/rpc/delete_my_account":
            assert self.headers["Authorization"].startswith("Bearer access-")
            FakeSupabase.deleted += 1
            return self.reply(204)
        if url.path == "/auth/v1/logout":
            FakeSupabase.logouts.append(urllib.parse.parse_qs(url.query).get("scope", [""])[0])
            return self.reply(204)
        self.reply(404, {})


class AccountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeSupabase)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        self.home = tempfile.mkdtemp()
        p = [patch.object(fastdl_account, "SUPABASE_URL", f"http://127.0.0.1:{self.fake.server_port}"),
             patch.object(fastdl_account, "RELAY_URL", ""),
             patch.object(fastdl_account, "SUPABASE_ANON_KEY", "anon-key")]
        for x in p:
            x.start()
            self.addCleanup(x.stop)
        FakeSupabase.answer, FakeSupabase.checkins, FakeSupabase.refresh = "active", [], {}
        FakeSupabase.deleted = 0
        FakeSupabase.blocked, FakeSupabase.agents = False, []
        FakeSupabase.logouts, FakeSupabase.refreshes, FakeSupabase.reject_access = [], 0, False
        FakeSupabase.plan_reply = {"plan": "free", "plan_until": None}
        self.a = fastdl_account.Account(self.home, 9614, "1.15")

    def sign_in(self):
        url = self.a.sign_in_url()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual((q["provider"], q["redirect_to"]), (["google"], ["http://127.0.0.1:9614/auth/callback"]))
        FakeSupabase.challenge = q["code_challenge"][0]
        return self.a.finish("good-code")

    def test_not_set_up_requires_nothing(self):
        with patch.object(fastdl_account, "SUPABASE_URL", ""):
            a = fastdl_account.Account(self.home, 9614, "1.15")
            self.assertEqual((a.required, a.allowed()), (False, True))

    def test_sign_in_checks_in_and_keeps_the_token_encrypted(self):
        self.assertFalse(self.a.allowed())
        self.assertIsNone(self.sign_in())
        self.assertTrue(self.a.allowed())
        self.assertEqual(self.a.state()["email"], "user@example.com")
        sent = FakeSupabase.checkins[-1]
        self.assertEqual((sent["p_platform"], sent["p_app_version"], len(sent["p_device_key"])), ("windows", "1.15", 32))
        with open(os.path.join(self.home, "account.json"), encoding="utf-8") as f:
            saved = f.read()
        token = next(iter(FakeSupabase.refresh))
        if os.name == "nt":
            self.assertNotIn(token, saved)  # DPAPI: encrypted for this Windows user
            self.assertNotIn(base64.b64encode(token.encode()).decode(), saved)
            self.assertNotIn("access-" + token, saved)
        again = fastdl_account.Account(self.home, 9614, "1.15")  # after a restart
        self.assertTrue(again.allowed())
        self.assertEqual(again.s["device"], self.a.s["device"], "the same device, not a new one")
        again.check()
        self.assertEqual(FakeSupabase.refreshes, 0, "restart reuses the cached access token instead of rotating refresh")

    def test_a_code_without_this_apps_verifier_does_nothing(self):
        self.a.sign_in_url()
        FakeSupabase.challenge = "someone-elses-challenge"
        self.assertIn("didn't complete", self.a.finish("good-code"))
        self.assertFalse(self.a.allowed())
        self.assertIn("expired", self.a.finish("good-code"), "one attempt per sign-in")

    def test_daily_check_reuses_access_and_rotates_on_expiry(self):
        self.sign_in()
        first = next(iter(FakeSupabase.refresh))
        self.a.check()  # access token is still fresh: no refresh needed
        self.assertIn(first, FakeSupabase.refresh)
        self.assertEqual(FakeSupabase.refreshes, 0)
        self.a.s["access_exp"] = time.time() - 1  # access token expired: rotate refresh token
        self.a.check()
        self.assertNotIn(first, FakeSupabase.refresh)
        self.assertEqual(FakeSupabase.refreshes, 1)
        FakeSupabase.reject_access = True  # rejected early (clock skew): retries once with a fresh refresh
        self.a.check()
        self.assertEqual(FakeSupabase.refreshes, 2)
        self.assertTrue(self.a.allowed())
        self.assertEqual(len(FakeSupabase.checkins), 4)

    def test_deactivated_user_is_stopped(self):
        self.sign_in()
        FakeSupabase.answer = "disabled"
        self.a.check()
        self.assertFalse(self.a.allowed())
        self.assertEqual(self.a.state()["status"], "disabled")
        self.assertIn("deactivated", self.a.state()["message"])

    def test_ended_sign_in_signs_out(self):
        self.sign_in()
        self.a.s["access_exp"] = 0  # force refresh: the admin signed this device out, refresh token is gone
        FakeSupabase.refresh.clear()
        self.a.check()
        self.assertFalse(self.a.allowed())
        self.assertIsNone(self.a.state()["email"])
        self.assertIn("signed out", self.a.state()["message"])
        self.sign_in()
        FakeSupabase.answer = "signed_out"  # even with a cached access token, check_in reports signed_out immediately
        self.a.check()
        self.assertFalse(self.a.allowed())
        self.assertEqual(FakeSupabase.refreshes, 1, "check_in='signed_out' signs out without an extra refresh")

    def test_offline_keeps_working_for_seven_days(self):
        self.sign_in()
        with patch.object(fastdl_account, "SUPABASE_URL", "http://127.0.0.1:9"):  # nothing listens there
            self.a.check()
            self.assertTrue(self.a.allowed(), "a short outage changes nothing")
            self.a.s["last_ok"] = time.time() - fastdl_account.GRACE - 1
            self.assertFalse(self.a.allowed(), "after 7 days without a check, sign-in is needed again")

    def test_delete_my_account(self):
        self.assertIn("Sign in first", self.a.delete())
        self.sign_in()
        with patch.object(fastdl_account, "SUPABASE_URL", "http://127.0.0.1:9"):  # offline: nothing is deleted
            self.assertIn("nothing was deleted", self.a.delete())
        self.assertTrue(self.a.allowed())
        self.assertIsNone(self.a.delete())
        self.assertEqual(FakeSupabase.deleted, 1)
        self.assertFalse(self.a.allowed())
        self.assertIn("deleted", self.a.state()["message"])

    def test_relay_carries_the_server_traffic(self):
        fake = self.a  # (only the address changes)
        with patch.object(fastdl_account, "RELAY_URL", fastdl_account.SUPABASE_URL), \
                patch.object(fastdl_account, "SUPABASE_URL", "http://127.0.0.1:9"):  # supabase.co "blocked"
            url = fake.sign_in_url()  # the browser page itself is still Supabase's
            FakeSupabase.challenge = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["code_challenge"][0]
            self.assertTrue(url.startswith("http://127.0.0.1:9/auth/v1/authorize"))
            self.assertIsNone(fake.finish("good-code"), "token and check-in went through the relay")
            fake.check()
            self.assertTrue(fake.allowed())

    def test_admin_action_counts_within_a_minute(self):
        self.sign_in()
        self.a.check()  # just checked
        FakeSupabase.answer = "signed_out"  # the admin signs this device out
        self.a.check_if_stale()
        self.assertTrue(self.a.allowed(), "checked less than a minute ago: no new check yet")
        self.a.checked_at -= 61
        self.a.check_if_stale()
        self.assertFalse(self.a.allowed(), "a minute later, the next download sees it")

    def test_a_filter_in_between_never_signs_out(self):
        self.sign_in()
        self.assertTrue(all(a.startswith("FastDL/1.15") for a in FakeSupabase.agents), "not Python's name (Cloudflare blocks it)")
        FakeSupabase.blocked = True  # e.g. Cloudflare error 1010 in front of the relay
        self.a.check()
        self.assertTrue(self.a.allowed(), "like being offline: still signed in (7-day grace)")
        self.assertIsNotNone(self.a.state()["email"])

    def test_sign_out(self):
        self.sign_in()
        self.a.sign_out()
        self.assertFalse(self.a.allowed())
        self.assertIsNone(self.a.state()["email"])
        self.assertEqual(FakeSupabase.logouts, ["local"], "never sign out the user's other devices")

    def test_plan_badge_and_expiry(self):
        FakeSupabase.plan_reply = {"plan": "pro", "plan_until": None}
        self.assertIsNone(self.sign_in())
        st = self.a.state()
        self.assertEqual((st["plan"], st["plan_until"]), ("pro", None))
        # Future expiry remains Pro
        FakeSupabase.plan_reply = {"plan": "pro", "plan_until": "2099-12-31T23:59:59Z"}
        self.a.check()
        self.assertEqual(self.a.state()["plan"], "pro")
        self.assertEqual(self.a.state()["plan_until"], "2099-12-31T23:59:59Z")
        # Expired Pro automatically downgrades to Free locally even offline
        self.a.s["plan_until"] = "2020-01-01T00:00:00Z"
        self.assertEqual((self.a.state()["plan"], self.a.state()["plan_until"]), ("free", None))
        # Missing RPC (404) never breaks check-in
        FakeSupabase.plan_reply = None
        self.a.check()
        self.assertTrue(self.a.allowed())
        self.a.sign_out()
        self.assertEqual(self.a.state()["plan"], "free")


class AccountApiTests(unittest.TestCase):
    """The local server: downloads wait while signed out; the browser's return page needs no key."""

    @classmethod
    def setUpClass(cls):
        cls.server = fastdl.Server(("127.0.0.1", 0), fastdl.API)
        cls.port = cls.server.server_port
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.patches = [patch.object(fastdl, "PORT", cls.port), patch.object(fastdl, "show_window", lambda: None),
                       patch.object(fastdl, "ACCOUNT", fastdl_account.Account(tempfile.mkdtemp(), cls.port, "1.15")),
                       patch.object(fastdl_account, "SUPABASE_URL", "http://127.0.0.1:9"),
                       patch.object(fastdl_account, "SUPABASE_ANON_KEY", "anon-key")]
        for p in cls.patches:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, method, path, body=b"", key=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body, {"Host": f"127.0.0.1:{self.port}", **({"X-FastDL": fastdl.TOKEN} if key else {})})
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, data

    def test_downloads_wait_for_sign_in(self):
        status, data = self.call("POST", "/api/downloads", json.dumps({"url": "https://example.com/a.zip"}).encode())
        self.assertEqual(status, 401)
        self.assertTrue(json.loads(data)["signin"])
        status, data = self.call("POST", "/api/account")
        self.assertEqual((status, json.loads(data)["required"], json.loads(data)["allowed"]), (200, True, False))
        self.assertEqual(self.call("POST", "/api/account", key=False)[0], 403, "the account API still needs FastDL's key")
        self.assertEqual(self.call("POST", "/api/account/delete", key=False)[0], 403)
        self.assertEqual(self.call("POST", "/api/account/delete")[0], 400, "nobody signed in: nothing to delete")

    def test_return_page_is_public_and_escaped(self):
        status, data = self.call("GET", "/auth/callback?code=<script>x</script>", key=False)
        self.assertEqual(status, 400)  # no sign-in was started: the code is refused
        self.assertIn(b"expired", data)
        self.assertNotIn(b"<script>", data)
        status, data = self.call("GET", "/auth/callback?error=access_denied", key=False)
        self.assertIn(b"cancelled", data)


if __name__ == "__main__":
    unittest.main()
