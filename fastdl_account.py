"""FastDL accounts on Windows: Google sign-in through Supabase. Free for everyone; signing in is required once
SUPABASE_URL below is set (empty, as in tests and dev runs: nothing is required).

Sign-in: the browser opens Supabase's Google page, which comes back to http://127.0.0.1:<PORT>/auth/callback?code=...
(PKCE: that code is useless without the verifier only this app holds, so a code someone else slips in can't sign in).
The refresh token is kept in ~/.fastdl/account.json, encrypted for this Windows user (DPAPI).
At start and once a day the app checks in (public.check_in in supabase/accounts.sql), which records the device and
answers 'active', 'disabled' (an admin deactivated the user) or 'signed_out' (an admin signed this device out).
No answer (offline, Supabase down): FastDL keeps working until 7 days after the last good check."""
import base64
import datetime
import hashlib
import hmac
import json
import os
import platform
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SUPABASE_URL = "https://viuochfrzqodtrvgmtij.supabase.co"
SUPABASE_ANON_KEY = "sb_publishable_yhLVLNRSnAl92s3sndtJ7g_xIWwH9s2"  # public (publishable) key; never the secret / service_role key
# Sign-in tokens, check-in, sign-out and deleting the account go through FastDL's relay (supabase/relay-worker.js) when
# it is set: some networks block supabase.co (seen: a mobile carrier in Pakistan). Empty: straight to SUPABASE_URL.
RELAY_URL = "https://fastdl.usmanakrammu.workers.dev"
GRACE = 7 * 86400       # offline: keep working this long after the last good check-in
CHECK_EVERY = 15 * 60   # also before new downloads (check_if_stale): an admin's action shows within a minute of use
ACCESS_MARGIN = 120     # reuse the 1-hour access token until this many seconds before it expires
PENDING = 600           # a sign-in started in the browser must finish within 10 minutes


def protect(data, unprotect=False):
    """Encrypts (or decrypts) bytes for the current Windows user (DPAPI). Elsewhere (tests): unchanged."""
    if os.name != "nt":
        return data
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src, out = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    crypt = ctypes.windll.crypt32.CryptUnprotectData if unprotect else ctypes.windll.crypt32.CryptProtectData
    if not crypt(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):  # 0x1: never show a prompt
        raise OSError("Windows couldn't decrypt the saved sign-in" if unprotect else "Windows couldn't encrypt the sign-in")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _jwt_aal(token):
    """Extract Supabase Authenticator Assurance Level ('aal1' or 'aal2') from a JWT without verifying signature."""
    try:
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return None
        seg = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8"))
        aal = payload.get("aal")
        return aal if aal in ("aal1", "aal2") else None
    except Exception:
        return None


def _b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _friendly_auth_error(exc, fallback="Authentication request failed."):
    if isinstance(exc, urllib.error.HTTPError):
        why = getattr(exc, "supabase", None)
        if isinstance(why, dict):
            code = str(why.get("error_code") or why.get("error") or "")
            msg = str(why.get("msg") or why.get("message") or why.get("error_description") or "")
            if code == "passkey_disabled":
                return "Passkeys aren't enabled on the server yet (enable in Supabase → Authentication → Passkeys)."
            if code in ("mfa_verification_failed", "invalid_totp"):
                return "Invalid 6-digit code. Check your authenticator app and try again."
            if msg:
                return msg[:220]
    return str(exc)[:220] or fallback


class SignedOut(Exception):
    """Supabase refused the saved sign-in: it was ended (admin, deactivation) or expired."""


class _AccessRejected(SignedOut):
    """HTTP 401/403 on an API call: a cached access token may simply have expired early."""


class Account:
    def __init__(self, home, port, version):
        self.file = os.path.join(home, "account.json")
        self.port, self.version = port, version
        self.lock = threading.RLock()
        self.verifier, self.pending_at = None, 0.0
        self.google_nonce, self.google_direct = None, False
        self.google_state = ""
        self._pk_pending = None  # {mode, state, challenge_id, at}
        self.checked_at = 0.0  # last check-in attempt
        self.s = self._load()

    # ---- saved state ----
    def _load(self):
        try:
            with open(self.file, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, ValueError):
            s = {}
        s.setdefault("device", secrets.token_hex(16))  # this PC's random ID (no hardware serials)
        return s

    def _save(self):
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        with open(self.file + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.s, f)
        os.replace(self.file + ".tmp", self.file)

    def _secret(self, key):
        enc = self.s.get(key)
        return protect(base64.b64decode(enc), unprotect=True).decode() if enc else None

    def _keep_secret(self, key, value):
        self.s[key] = base64.b64encode(protect(value.encode())).decode()

    def _refresh_token(self):
        return self._secret("refresh")

    def _keep(self, refresh):
        self._keep_secret("refresh", refresh)

    def _cached_access(self):
        if time.time() + ACCESS_MARGIN >= self.s.get("access_exp", 0):
            return None
        try:
            return self._secret("access")
        except (OSError, ValueError):
            return None

    def _access_token(self, force_refresh=False):
        """Return a usable access token and whether it was freshly refreshed.
        Reusing the 1-hour access token avoids rotating the single-use refresh token on every check-in."""
        if not force_refresh:
            cached = self._cached_access()
            if cached:
                return cached, False
        refresh = self._refresh_token()
        if not refresh:
            return None, False
        return self._tokens("refresh_token", {"refresh_token": refresh}), True

    # ---- what the app asks ----
    @property
    def required(self):
        return bool(SUPABASE_URL and SUPABASE_ANON_KEY)

    def allowed(self):
        """May FastDL download right now?"""
        if not self.required:
            return True
        with self.lock:
            return (bool(self.s.get("refresh")) and not self.s.get("mfa_pending")
                    and self.s.get("status") == "active"
                    and time.time() - self.s.get("last_ok", 0) < GRACE)

    def _effective_plan(self):
        """Return (plan, plan_until) honoring local expiry so an expired Pro falls back to 'free' even offline."""
        plan = self.s.get("plan")
        until = self.s.get("plan_until")
        if plan != "pro":
            return "free", None
        if until:
            try:
                dt = datetime.datetime.fromisoformat(str(until).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                if dt <= datetime.datetime.now(datetime.timezone.utc):
                    return "free", None
            except ValueError:
                pass
        return "pro", until

    def state(self):
        with self.lock:
            s = self.s
            plan, plan_until = self._effective_plan()
            pk_wait = bool(self._pk_pending and time.time() - self._pk_pending.get("at", 0) < PENDING)
            return {"required": self.required, "allowed": self.allowed(), "email": s.get("email"), "name": s.get("name"),
                    "plan": plan, "plan_until": plan_until,
                    "mfa_required": bool(s.get("mfa_pending")),
                    "mfa_enabled": bool(s.get("mfa_enabled")),
                    "status": s.get("status") if s.get("refresh") or s.get("status") in ("disabled", "mfa_required") else None,
                    "waiting": bool(self.verifier and time.time() - self.pending_at < PENDING) or pk_wait,
                    "message": s.get("message")}

    # ---- Supabase ----
    def _call(self, path, body=None, token=None, method="POST"):
        """Call Supabase (through the relay). A refusal counts as Supabase's own only when it says why in its JSON;
        anything else in between (Cloudflare's bot filter, a hotel Wi-Fi page) is like being offline (OSError)."""
        headers = {
            "apikey": SUPABASE_ANON_KEY,
            "Authorization": "Bearer " + (token or SUPABASE_ANON_KEY),
            # Cloudflare (in front of the relay) blocks Python's default "Python-urllib" name: error 1010, 403
            "User-Agent": f"FastDL/{self.version} (Windows)",
        }
        raw_body = None
        if method in ("POST", "PUT") and body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode()
        req = urllib.request.Request((RELAY_URL or SUPABASE_URL).rstrip("/") + path, raw_body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read() or b"null")
            except (OSError, ValueError):
                why = None
            if not isinstance(why, dict) or not (why.get("error_code") or why.get("code") or why.get("error") or why.get("message")):
                print(f"FastDL's server {path.split('?')[0]}: {e.code} without Supabase's answer (in between: a filter or proxy)")
                raise OSError(f"no answer from Supabase ({e.code})") from e
            e.supabase = why
            raise
        return json.loads(data) if data else None

    def _store_session(self, got):
        self._keep(got["refresh_token"])  # Supabase hands out a new refresh token each time: always keep the latest
        self._keep_secret("access", got["access_token"])
        self.s["access_exp"] = time.time() + max(0, int(got.get("expires_in") or 3600))
        user = got.get("user") or {}
        meta = user.get("user_metadata") or {}
        self.s["email"] = user.get("email") or self.s.get("email")
        self.s["name"] = meta.get("full_name") or meta.get("name") or self.s.get("name")
        self._save()
        return got["access_token"]

    def _tokens(self, grant, body):
        try:
            got = self._call(f"/auth/v1/token?grant_type={grant}", body)
        except urllib.error.HTTPError as e:
            # FastDL's log gets Supabase's reason (an error code like "flow_state_not_found"; never a token)
            why = getattr(e, "supabase", {})
            print(f"sign-in {grant}: refused ({e.code}):", why.get("error_code") or why.get("error"), why.get("msg") or why.get("error_description"))
            if e.code in (400, 401, 403, 404):
                raise SignedOut() from e
            raise
        return self._store_session(got)

    def _fetch_verified_totp(self, access):
        """Return the first verified TOTP factor dict for the current user, or None. No answer is an error, not "no 2FA":
        otherwise a sign-in could skip the code by having this one request fail."""
        user = self._call("/auth/v1/user", None, token=access, method="GET")
        if not isinstance(user, dict):
            return None
        for f in user.get("factors") or ():
            if isinstance(f, dict) and f.get("factor_type") == "totp" and f.get("status") == "verified" and f.get("id"):
                return f
        return None

    def _complete_login(self, access):
        """After receiving fresh tokens: enforce 2FA if verified TOTP is enrolled at aal1, else run check_in."""
        factor = self._fetch_verified_totp(access)
        if factor:
            self.s["mfa_enabled"] = True
            self.s["mfa_factor_id"] = factor["id"]
            if _jwt_aal(access) != "aal2":
                self.s["mfa_pending"] = True
                self.s["status"] = "mfa_required"
                self.s["message"] = None
                self._save()
                return "mfa_required"
        else:
            self.s["mfa_enabled"] = False
            self.s.pop("mfa_factor_id", None)
        self.s["mfa_pending"] = False
        self.s["message"] = None
        self._check_in(access)
        return "ok"

    def _google_broker_client_id(self):
        """Ask the relay whether clean Google Sign-In ('Sign in to FastDL') is configured on Cloudflare Workers.
        Returns the Desktop client_id if enabled, else None (falls back cleanly to Supabase PKCE)."""
        if not RELAY_URL:
            return None
        try:
            req = urllib.request.Request(
                RELAY_URL.rstrip("/") + "/auth/google-exchange",
                method="GET",
                headers={"User-Agent": f"FastDL/{self.version} (Windows)"},
            )
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.loads(r.read() or b"{}")
            if isinstance(data, dict) and data.get("enabled") and data.get("client_id"):
                return str(data["client_id"])
        except Exception:
            pass
        return None

    def sign_in_url(self):
        """The Google sign-in page to open in the browser. Uses direct Google Desktop OAuth via the relay broker
        when enabled (clean 'Sign in to FastDL' screen + works where supabase.co is blocked), otherwise Supabase PKCE."""
        client_id = self._google_broker_client_id()
        redirect = f"http://127.0.0.1:{self.port}/auth/callback"
        with self.lock:
            self.verifier, self.pending_at = secrets.token_urlsafe(48), time.time()
            challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode()
            if client_id:
                raw_nonce = secrets.token_urlsafe(32)
                hashed_nonce = hashlib.sha256(raw_nonce.encode()).hexdigest()
                self.google_nonce, self.google_direct = raw_nonce, True
                self.google_state = secrets.token_urlsafe(24)
                return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
                    "client_id": client_id,
                    "redirect_uri": redirect,
                    "response_type": "code",
                    "scope": "openid email profile",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "nonce": hashed_nonce,
                    "state": self.google_state,
                    "prompt": "select_account",
                })
            self.google_nonce, self.google_direct = None, False
        return SUPABASE_URL.rstrip("/") + "/auth/v1/authorize?" + urllib.parse.urlencode({
            "provider": "google", "redirect_to": redirect,
            "code_challenge": challenge, "code_challenge_method": "s256"})

    def finish(self, code, state=""):
        """The browser came back with a code: sign in and check in. None, or what went wrong (for the browser tab).
        Any web page can send a browser here with a made-up code, so only a code that works uses the sign-in up: a
        wrong one must not cancel the real one."""
        with self.lock:
            if not self.verifier or time.time() - self.pending_at > PENDING:
                return "This sign-in has expired. Start again from FastDL."
            verifier, direct, nonce = self.verifier, self.google_direct, self.google_nonce
            if direct and not hmac.compare_digest(state.encode(), self.google_state.encode()):
                return "This isn't the sign-in FastDL started. Start again from FastDL."
            try:
                if direct:
                    got = self._call("/auth/google-exchange", {
                        "code": code,
                        "code_verifier": verifier,
                        "redirect_uri": f"http://127.0.0.1:{self.port}/auth/callback",
                        "nonce": nonce,
                    })
                    access = self._store_session(got)
                else:
                    access = self._tokens("pkce", {"auth_code": code, "code_verifier": verifier})
            except (SignedOut, urllib.error.HTTPError):
                return "Google sign-in didn't complete. Start again from FastDL."
            except OSError:
                return "Couldn't reach FastDL's sign-in server. Check your connection and try again."
            self.verifier, self.google_direct, self.google_nonce = None, False, None
            self.s["message"] = None
            try:
                self._complete_login(access)
            except SignedOut:
                self._forget("The sign-in was refused. Try again.")
                return "The sign-in was refused. Try again from FastDL."
            except (OSError, ValueError):
                self._forget(None)
                return "Signed in, but FastDL's server didn't answer. Try again in a moment."
            return None

    # ---- 2FA (TOTP) & Passkeys (WebAuthn) ----
    def _authed_call(self, path, body=None, method="POST"):
        """Authenticated Supabase call with single forced refresh retry on 401/403."""
        access, refreshed = self._access_token()
        if not access:
            raise ValueError("Sign in to FastDL first.")
        try:
            return self._call(path, body, token=access, method=method)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and not refreshed:
                fresh, _ = self._access_token(force_refresh=True)
                if not fresh:
                    raise SignedOut() from e
                return self._call(path, body, token=fresh, method=method)
            raise

    def security_status(self):
        """Return live 2FA status and registered Passkeys for Settings -> Account & Security."""
        with self.lock:
            if not self.required or not self.s.get("refresh"):
                return {"mfa_enabled": False, "mfa_factor_id": None, "passkeys_enabled": False, "passkeys": []}
            mfa_enabled, factor_id = bool(self.s.get("mfa_enabled")), self.s.get("mfa_factor_id")
            try:
                user = self._authed_call("/auth/v1/user", None, method="GET")
                if isinstance(user, dict):
                    verified = next((f for f in (user.get("factors") or ())
                                     if isinstance(f, dict) and f.get("factor_type") == "totp" and f.get("status") == "verified"), None)
                    mfa_enabled = bool(verified)
                    factor_id = verified["id"] if verified else None
                    self.s["mfa_enabled"] = mfa_enabled
                    if factor_id:
                        self.s["mfa_factor_id"] = factor_id
                    else:
                        self.s.pop("mfa_factor_id", None)
                    self._save()
            except Exception:
                pass
            passkeys_enabled, passkeys = True, []
            try:
                res = self._authed_call("/auth/v1/passkeys", None, method="GET")
                items = res if isinstance(res, list) else (res.get("passkeys") or res.get("credentials") or [] if isinstance(res, dict) else [])
                for item in items:
                    if isinstance(item, dict) and item.get("id"):
                        passkeys.append({
                            "id": str(item["id"]),
                            "name": str(item.get("friendly_name") or item.get("name") or "Passkey")[:80],
                            "created_at": item.get("created_at") or "",
                            "last_used_at": item.get("last_used_at") or "",
                        })
            except urllib.error.HTTPError as e:
                why = getattr(e, "supabase", {}) or {}
                if e.code == 404 or why.get("error_code") == "passkey_disabled":
                    passkeys_enabled = False
            except Exception:
                passkeys_enabled = False
            return {"mfa_enabled": mfa_enabled, "mfa_factor_id": factor_id, "passkeys_enabled": passkeys_enabled, "passkeys": passkeys}

    def mfa_enroll(self):
        """Start TOTP enrollment; cleans up stale unverified TOTP factors first so setup always succeeds."""
        with self.lock:
            if not self.allowed():
                raise ValueError("Sign in to FastDL first.")
            try:
                user = self._authed_call("/auth/v1/user", None, method="GET")
                if isinstance(user, dict):
                    for f in user.get("factors") or ():
                        if isinstance(f, dict) and f.get("factor_type") == "totp" and f.get("status") != "verified" and f.get("id"):
                            try:
                                self._authed_call(f"/auth/v1/factors/{f['id']}", None, method="DELETE")
                            except Exception:
                                pass
            except Exception:
                pass
            try:
                res = self._authed_call("/auth/v1/factors", {"factor_type": "totp", "friendly_name": "FastDL Authenticator"}, method="POST")
            except (urllib.error.HTTPError, OSError) as e:
                raise ValueError(_friendly_auth_error(e, "Couldn't start 2FA setup.")) from e
            totp = (res or {}).get("totp") or {}
            if not res or not res.get("id") or not totp.get("secret"):
                raise ValueError("Server didn't return a 2FA setup secret.")
            return {
                "id": str(res["id"]),
                "qr_code": str(totp.get("qr_code") or ""),
                "secret": str(totp.get("secret") or ""),
                "uri": str(totp.get("uri") or ""),
            }

    def mfa_verify(self, code, factor_id=None):
        """Verify a 6-digit TOTP code for either login challenge or new 2FA enrollment, upgrading session to aal2."""
        clean = re.sub(r"\s+", "", str(code or ""))
        if not re.fullmatch(r"\d{6}", clean):
            raise ValueError("Enter the 6-digit code from your authenticator app.")
        with self.lock:
            fid = str(factor_id or self.s.get("mfa_factor_id") or "").strip()
            if not fid:
                raise ValueError("No 2FA factor found to verify.")
            try:
                ch = self._authed_call(f"/auth/v1/factors/{fid}/challenge", {}, method="POST")
                cid = (ch or {}).get("id")
                if not cid:
                    raise ValueError("Couldn't start 2FA verification.")
                got = self._authed_call(f"/auth/v1/factors/{fid}/verify", {"challenge_id": cid, "code": clean}, method="POST")
            except (urllib.error.HTTPError, OSError) as e:
                raise ValueError(_friendly_auth_error(e, "Invalid 6-digit code. Try again.")) from e
            if isinstance(got, dict) and got.get("access_token") and got.get("refresh_token"):
                access = self._store_session(got)
            else:
                access, _ = self._access_token()
            was_pending = bool(self.s.get("mfa_pending"))
            self.s["mfa_pending"] = False
            self.s["mfa_enabled"] = True
            self.s["mfa_factor_id"] = fid
            self.s["message"] = None
            if was_pending or self.s.get("status") != "active":
                self._check_in(access)
            else:
                self._save()
            return self.state()

    def mfa_disable(self, code):
        """Confirm a fresh 6-digit code (elevating to aal2) and remove the enrolled TOTP factor."""
        with self.lock:
            fid = str(self.s.get("mfa_factor_id") or "").strip()
            if not fid:
                sec = self.security_status()
                fid = str(sec.get("mfa_factor_id") or "").strip()
            if not fid:
                raise ValueError("2FA is not currently enabled.")
            self.mfa_verify(code, fid)
            try:
                self._authed_call(f"/auth/v1/factors/{fid}", None, method="DELETE")
            except (urllib.error.HTTPError, OSError) as e:
                raise ValueError(_friendly_auth_error(e, "Couldn't disable 2FA.")) from e
            self.s["mfa_enabled"] = False
            self.s["mfa_pending"] = False
            self.s.pop("mfa_factor_id", None)
            self._save()
            return self.state()

    def passkey_start(self, mode="signin"):
        """Fetch public WebAuthn challenge options from Supabase and return the HTTPS Windows Hello bridge URL."""
        if mode not in ("signin", "register"):
            raise ValueError("Invalid passkey mode.")
        if not RELAY_URL:
            raise ValueError("Passkey bridge requires the FastDL relay URL.")
        with self.lock:
            try:
                if mode == "register":
                    if not self.allowed():
                        raise ValueError("Sign in to FastDL first.")
                    opts = self._authed_call("/auth/v1/passkeys/registration/options", {}, method="POST")
                else:
                    opts = self._call("/auth/v1/passkeys/authentication/options", {}, method="POST")
            except (urllib.error.HTTPError, OSError) as e:
                raise ValueError(_friendly_auth_error(e, "Couldn't start Passkey prompt.")) from e
            if not isinstance(opts, dict):
                raise ValueError("Server didn't return Passkey challenge options.")
            state = secrets.token_urlsafe(24)
            challenge_id = opts.get("challenge_id") or opts.get("id")
            self._pk_pending = {"mode": mode, "state": state, "challenge_id": challenge_id, "at": time.time()}
            encoded_opts = _b64u(json.dumps(opts, separators=(",", ":")).encode("utf-8"))
            frag = urllib.parse.urlencode({"mode": mode, "port": str(self.port), "state": state, "opts": encoded_opts})
            return f"{RELAY_URL.rstrip('/')}/auth/passkey#{frag}"

    def _verify_passkey_payload(self, path, cid, cred, authed=False, extra=None):
        """Submit WebAuthn credential to Supabase verify endpoint (supports both wrapped and flat GoTrue schemas)."""
        body = {"credential": cred}
        if cid:
            body["challenge_id"] = cid
        if extra:
            body.update(extra)
        call = (lambda b: self._authed_call(path, b, method="POST")) if authed else (lambda b: self._call(path, b, method="POST"))
        try:
            return call(body)
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and isinstance(cred, dict):
                flat = {**cred}
                if cid:
                    flat["challenge_id"] = cid
                if extra:
                    flat.update(extra)
                return call(flat)
            raise

    def passkey_finish(self, state, mode, payload_json, error_msg=""):
        """Complete Windows Hello Passkey registration or sign-in callback from /auth/passkey-callback."""
        with self.lock:
            pending = self._pk_pending
            if not pending or time.time() - pending["at"] > PENDING:
                self._pk_pending = None
                return "This Passkey request expired. Start again from FastDL."
            # any web page can post here: a wrong state must not cancel the real request
            if not hmac.compare_digest(str(state or ""), pending["state"]) or mode != pending["mode"]:
                return "Invalid Passkey state. Start again from FastDL."
            self._pk_pending = None
            if error_msg:
                return str(error_msg)[:200]
            try:
                cred = json.loads(payload_json)
            except (TypeError, ValueError):
                return "Malformed Passkey response."
            cid, access = pending.get("challenge_id"), None
            try:
                if mode == "register":
                    self._verify_passkey_payload(
                        "/auth/v1/passkeys/registration/verify", cid, cred, authed=True,
                        extra={"friendly_name": self.device_name()},
                    )
                    return None
                got = self._verify_passkey_payload("/auth/v1/passkeys/authentication/verify", cid, cred, authed=False)
                if not isinstance(got, dict) or not got.get("access_token") or not got.get("refresh_token"):
                    return "Passkey sign-in didn't return a session. Try again."
                access = self._store_session(got)
                self._complete_login(access)
                return None
            except (urllib.error.HTTPError, OSError, SignedOut) as e:
                if access:  # signed in, but whether this account has 2FA couldn't be asked: not a sign-in to keep
                    self._forget(None)
                return _friendly_auth_error(e, "Passkey verification failed. Try again.")

    def passkey_delete(self, passkey_id):
        """Remove a registered Passkey from the user's account."""
        pid = str(passkey_id or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", pid):
            raise ValueError("Invalid passkey ID.")
        with self.lock:
            try:
                self._authed_call(f"/auth/v1/passkeys/{pid}", None, method="DELETE")
            except (urllib.error.HTTPError, OSError) as e:
                raise ValueError(_friendly_auth_error(e, "Couldn't remove passkey.")) from e
            return self.security_status()

    def device_name(self):
        return (os.environ.get("COMPUTERNAME") or platform.node() or "Windows PC")[:80]

    def call_rpc(self, path, body):
        """Authenticated POST to a Supabase RPC via the relay. Reuses cached 1-hour access token and retries once
        on 401/403 with a forced refresh. Returns None if offline, signed out, or RPC isn't deployed (404)."""
        if not self.required or not self.allowed():
            return None
        with self.lock:
            try:
                access, refreshed = self._access_token()
                if not access:
                    return None
                try:
                    return self._call(path, body, token=access)
                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        return None
                    if e.code in (401, 403) and not refreshed:
                        fresh, _ = self._access_token(force_refresh=True)
                        if not fresh:
                            return None
                        return self._call(path, body, token=fresh)
                    if e.code in (401, 403):
                        raise SignedOut() from e
                    return None
            except SignedOut:
                self._forget("You were signed out. Sign in again to keep using FastDL.")
                return None
            except (OSError, ValueError, KeyError):
                return None

    def _check_in(self, access):
        try:
            result = self._call("/rest/v1/rpc/check_in", {
                "p_device_key": self.s["device"], "p_device_name": self.device_name(),
                "p_platform": "windows", "p_app_version": self.version}, token=access)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):  # the access token was refused: expired early, or its sign-in has ended
                raise _AccessRejected() from e
            raise
        if result == "signed_out":
            raise SignedOut()
        self.s["status"] = "active" if result == "active" else "disabled"
        self.s["last_ok"] = time.time()
        self.s["message"] = None if result == "active" else "This account was deactivated. Contact FastDL's developer."
        if result == "active":
            try:
                p = self._call("/rest/v1/rpc/get_my_plan", {}, token=access)
                if isinstance(p, dict) and p.get("plan") in ("free", "pro"):
                    self.s["plan"] = p["plan"]
                    self.s["plan_until"] = p.get("plan_until") if p["plan"] == "pro" else None
            except (urllib.error.HTTPError, OSError, ValueError):
                pass  # optional RPC: older deployments stay safely on cached/free plan
        self._save()

    def check_if_stale(self, age=60):
        """Before a new download: check in again if the last check is older than [age] seconds, so an admin's
        Deactivate or Sign out takes effect within a minute of the next use."""
        if self.required and time.time() - self.checked_at > age:
            self.check()

    def check(self):
        """Check in (at start, every 15 minutes, before new downloads). Reuses the 1-hour access token so the
        single-use refresh token isn't rotated on every check; check_in still checks auth.sessions in Postgres.
        Offline: changes nothing (the 7-day grace)."""
        if not self.required:
            return
        with self.lock:
            if self.s.get("mfa_pending"):  # the server refuses this sign-in until the 2FA code is entered
                return
            self.checked_at = time.time()
            try:
                access, refreshed = self._access_token()
                if not access:
                    return
                try:
                    self._check_in(access)
                except _AccessRejected:
                    # A cached access token can be rejected (401) if it expired early (clock skew, sleep/wake):
                    # try one refresh before deciding the session really ended.
                    if refreshed:
                        raise
                    fresh, _ = self._access_token(force_refresh=True)
                    if not fresh:
                        raise
                    self._check_in(fresh)
            except SignedOut:
                self._forget("You were signed out. Sign in again to keep using FastDL.")
            except (OSError, ValueError, KeyError):
                pass  # offline or Supabase down: keep the last answer until the grace runs out

    def sign_out(self):
        with self.lock:
            refresh = self.s.get("refresh")
            try:
                if refresh:  # end only this device's sign-in on the server (default scope is global = all devices!)
                    access, _ = self._access_token()
                    if access:
                        self._call("/auth/v1/logout?scope=local", {}, token=access)
            except (SignedOut, OSError, ValueError, KeyError):
                pass
            self._forget(None)

    def delete(self):
        """Options > Delete my account: the account, its devices and sign-ins are deleted on the server, then FastDL
        is signed out. None, or what went wrong (nothing is deleted then)."""
        with self.lock:
            try:
                access, refreshed = self._access_token()
                if not access:
                    return "Sign in first: only a signed-in account can be deleted."
                try:
                    self._call("/rest/v1/rpc/delete_my_account", {}, token=access)
                except urllib.error.HTTPError as e:
                    if e.code in (401, 403) and not refreshed:
                        fresh, _ = self._access_token(force_refresh=True)
                        self._call("/rest/v1/rpc/delete_my_account", {}, token=fresh)
                    elif e.code in (401, 403):
                        raise SignedOut() from e
                    else:
                        raise
            except SignedOut:
                self._forget("You were signed out. Sign in again, then delete the account.")
                return "You were signed out. Sign in again, then delete the account."
            except (OSError, ValueError, KeyError):
                return "Couldn't reach FastDL's server: nothing was deleted. Check your connection and try again."
            self.s.pop("status", None)
            self._forget("Your account was deleted. Signing in again starts a new one.")
            return None

    def _forget(self, message):
        for k in ("refresh", "access", "access_exp", "email", "name", "last_ok", "plan", "plan_until",
                  "mfa_pending", "mfa_enabled", "mfa_factor_id"):
            self.s.pop(k, None)
        self._pk_pending = None
        if self.s.get("status") != "disabled":
            self.s.pop("status", None)
        self.s["message"] = message
        self._save()

    def loop(self):
        while True:
            self.check()
            time.sleep(CHECK_EVERY)
