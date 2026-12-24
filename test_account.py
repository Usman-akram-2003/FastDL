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
    no_user_answer = False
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

    def do_GET(self):  # /auth/v1/user: which 2FA the account has
        if FakeSupabase.no_user_answer:
            return self.reply(500, {"message": "try later"})
        self.reply(200, {"factors": []})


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
        FakeSupabase.deleted, FakeSupabase.no_user_answer = 0, False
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

    def test_a_made_up_code_does_not_cancel_the_real_sign_in(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.a.sign_in_url()).query)
        FakeSupabase.challenge = q["code_challenge"][0]
        self.assertIn("didn't complete", self.a.finish("junk"))  # any web page can open /auth/callback?code=junk
        self.assertIsNone(self.a.finish("good-code"))
        self.assertIn("expired", self.a.finish("good-code"), "a code that worked uses the sign-in up")

    def test_google_answer_must_carry_this_sign_ins_state(self):
        with patch.object(self.a, "_google_broker_client_id", return_value="client"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.a.sign_in_url()).query)
        with patch.object(self.a, "_call", side_effect=AssertionError("nothing may be sent")):
            for wrong in ("", "forged", "\u00e9"):
                self.assertIn("isn't the sign-in", self.a.finish("code", wrong))
        got = {"access_token": "access-x", "refresh_token": "r"}
        with patch.object(self.a, "_call", side_effect=lambda path, *a, **k: got if path == "/auth/google-exchange" else
                          {"factors": []} if path == "/auth/v1/user" else "active"):
            self.assertIsNone(self.a.finish("code", q["state"][0]))
        self.assertTrue(self.a.allowed())

    def test_no_answer_about_2fa_is_not_no_2fa(self):
        FakeSupabase.no_user_answer = True
        self.assertIn("didn't answer", self.sign_in())
        self.assertFalse(self.a.allowed())
        self.a.check()
        self.assertFalse(self.a.allowed(), "and a later check-in must not let it in either")

    def test_a_wrong_passkey_state_does_not_cancel_the_real_request(self):
        import time
        self.a._pk_pending = {"mode": "signin", "state": "s" * 32, "challenge_id": "c", "at": time.time()}
        self.assertIn("Invalid", self.a.passkey_finish("forged", "signin", "{}"))
        self.assertIsNotNone(self.a._pk_pending, "a page posting junk must not cancel the sign-in")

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


class TwoFactorAndPasskeyTests(unittest.TestCase):
    def _make_jwt(self, aal="aal1"):
        import base64
        h = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').rstrip(b"=").decode()
        p = base64.urlsafe_b64encode(json.dumps({"sub": "u1", "aal": aal}).encode()).rstrip(b"=").decode()
        return f"{h}.{p}.sig"

    def test_totp_enroll_login_challenge_and_disable(self):
        with tempfile.TemporaryDirectory() as home:
            acc = fastdl_account.Account(home, 9614, "1.16")
            acc.s["refresh"] = "ref-1"
            acc._keep("ref-1")
            acc._keep_secret("access", self._make_jwt("aal1"))
            acc.s["access_exp"] = time.time() + 3600
            acc.s["status"] = "active"
            acc.s["last_ok"] = time.time()

            fid = "123e4567-e89b-12d3-a456-426614174000"
            cid = "223e4567-e89b-12d3-a456-426614174000"
            enrolled = False
            deleted = []

            def fake_call(path, body=None, token=None, method="POST"):
                nonlocal enrolled
                if path == "/auth/v1/user" and method == "GET":
                    return {"id": "u1", "factors": ([{"id": fid, "factor_type": "totp", "status": "verified"}] if enrolled else [])}
                if path == "/auth/v1/factors" and method == "POST":
                    return {"id": fid, "totp": {"qr_code": "<svg/>", "secret": "JBSWY3DPEHPK3PXP", "uri": "otpauth://totp/FastDL"}}
                if path == f"/auth/v1/factors/{fid}/challenge":
                    return {"id": cid}
                if path == f"/auth/v1/factors/{fid}/verify":
                    self.assertEqual(body["code"], "123456")
                    enrolled = True
                    return {"access_token": self._make_jwt("aal2"), "refresh_token": "ref-aal2", "expires_in": 3600, "user": {"email": "u@example.com"}}
                if path == f"/auth/v1/factors/{fid}" and method == "DELETE":
                    deleted.append(fid)
                    enrolled = False
                    return {}
                if path == "/rest/v1/rpc/check_in":
                    return "active"
                if path == "/rest/v1/rpc/get_my_plan":
                    return {"plan": "free", "plan_until": None}
                raise AssertionError(f"unexpected call: {method} {path}")

            with patch.object(fastdl_account, "SUPABASE_URL", "https://sb.test"), \
                 patch.object(fastdl_account, "SUPABASE_ANON_KEY", "anon"), \
                 patch.object(acc, "_call", side_effect=fake_call):
                # 1. Enroll TOTP
                setup = acc.mfa_enroll()
                self.assertEqual(setup["id"], fid)
                self.assertEqual(setup["secret"], "JBSWY3DPEHPK3PXP")
                st = acc.mfa_verify("123 456", fid)
                self.assertTrue(st["mfa_enabled"])
                self.assertFalse(st["mfa_required"])
                self.assertTrue(acc.allowed())

                # 2. Fresh login at aal1 while TOTP is verified -> must pause at mfa_required
                res = acc._complete_login(self._make_jwt("aal1"))
                self.assertEqual(res, "mfa_required")
                self.assertFalse(acc.allowed())
                self.assertTrue(acc.state()["mfa_required"])

                # 3. Verify 6-digit code -> upgrades to aal2 and unlocks
                st2 = acc.mfa_verify("123456")
                self.assertTrue(st2["allowed"])
                self.assertFalse(st2["mfa_required"])

                # 4. Disable 2FA
                st3 = acc.mfa_disable("123456")
                self.assertFalse(st3["mfa_enabled"])
                self.assertEqual(deleted, [fid])

    def test_passkey_signin_and_state_validation(self):
        with tempfile.TemporaryDirectory() as home:
            acc = fastdl_account.Account(home, 9614, "1.16")

            def fake_call(path, body=None, token=None, method="POST"):
                if path == "/auth/v1/passkeys/authentication/options":
                    return {"challenge_id": "ch-1", "options": {"challenge": "YWJj", "rpId": "fastdl.usmanakrammu.workers.dev"}}
                if path == "/auth/v1/passkeys/authentication/verify":
                    return {"access_token": self._make_jwt("aal2"), "refresh_token": "ref-pk", "expires_in": 3600, "user": {"email": "pk@example.com"}}
                if path == "/auth/v1/user":
                    return {"id": "u1", "factors": []}
                if path == "/rest/v1/rpc/check_in":
                    return "active"
                if path == "/rest/v1/rpc/get_my_plan":
                    return {"plan": "pro", "plan_until": None}
                raise AssertionError(f"unexpected call: {method} {path}")

            with patch.object(fastdl_account, "SUPABASE_URL", "https://sb.test"), \
                 patch.object(fastdl_account, "SUPABASE_ANON_KEY", "anon"), \
                 patch.object(fastdl_account, "RELAY_URL", "https://fastdl.usmanakrammu.workers.dev"), \
                 patch.object(acc, "_call", side_effect=fake_call):
                url = acc.passkey_start("signin")
                self.assertTrue(url.startswith("https://fastdl.usmanakrammu.workers.dev/auth/passkey#"))
                frag = urllib.parse.parse_qs(urllib.parse.urlparse(url).fragment)
                state = frag["state"][0]

                # Wrong state is rejected
                err = acc.passkey_finish("wrong-state", "signin", '{"id":"c1"}')
                self.assertIn("Invalid", err)

                # Restart and complete with valid state
                url2 = acc.passkey_start("signin")
                state2 = urllib.parse.parse_qs(urllib.parse.urlparse(url2).fragment)["state"][0]
                err2 = acc.passkey_finish(state2, "signin", '{"id":"c1","type":"public-key","response":{}}')
                self.assertIsNone(err2)
                self.assertTrue(acc.allowed())
                self.assertEqual(acc.state()["email"], "pk@example.com")
                self.assertEqual(acc.state()["plan"], "pro")


if __name__ == "__main__":
    unittest.main()
