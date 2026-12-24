"""FastDL's localhost HTTP API (the window, the browser extension and the progress/dialog windows talk to it).

Split out of fastdl.py. It needs the app's state (the download manager M, settings, ...), and `import fastdl` here
would load a second copy when FastDL runs as a script, so fastdl.py hands itself over: `fastdl_api.F = <that module>`.
Everything of the app is read as F.<name> at request time, which also keeps test patches on `fastdl.X` working."""
import base64
import gzip
import hmac
import html
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

F = None  # the fastdl module, set by fastdl.py right after it imports this file


class API(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # reuse keep-alive sockets with WebView2 & extension instead of TCP churn
    timeout = 30                   # reap idle keep-alive connections cleanly so daemon threads never pile up

    def send(self, code, body, ctype="application/json", precompressed_gz=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        use_gz = False
        if "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and not ctype.startswith(("image/", "video/", "audio/")):
            if precompressed_gz is not None:
                data = precompressed_gz
                use_gz = True
            elif len(data) >= 2048:
                data = gzip.compress(data, compresslevel=5)
                use_gz = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Frame-Options", "DENY")  # no other site may frame this page and click for the user
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def trusted(self, public=False):
        """The Host check blocks DNS rebinding. Everything except the page itself (public) also needs FastDL's key:
        a web page can't send the custom header (its CORS preflight is never answered) and can't read the key file,
        and neither can another Windows user or a program running as someone else."""
        if self.headers.get("Host") not in (f"127.0.0.1:{F.PORT}", f"localhost:{F.PORT}"):
            return False
        if public:
            return True
        origin = self.headers.get("Origin")  # browsers add it to cross-site requests; ours come from FastDL or the extension
        if origin and not re.fullmatch(rf"(?:chrome|moz)-extension://[a-z0-9-]+|http://(?:127\.0\.0\.1|localhost):{F.PORT}", origin):
            return False
        return hmac.compare_digest(self.headers.get("X-FastDL", "").encode(), F.TOKEN.encode())

    def do_GET(self):
        if not self.trusted(public=urllib.parse.urlparse(self.path).path in ("/", "/logo.png", "/auth/callback", "/api/hello")):
            return self.send(403, {"error": "forbidden"})
        if self.path.startswith("/api/hello?n="):  # "are you FastDL?", asked before the key is sent (fastdl.server_proof)
            nonce = self.path[len("/api/hello?n="):]
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", nonce):
                return self.send(400, {"error": "bad nonce"})
            return self.send(200, {"proof": F.server_proof(nonce)})
        if urllib.parse.urlparse(self.path).path == "/auth/callback":
            # Back from Google sign-in, in the user's own browser (no key: a plain page visit; the Host check applies).
            # Any page could send a browser here, but a code only signs in with the PKCE verifier this app holds.
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code = q.get("code", [""])[0]
            problem = F.ACCOUNT.finish(code, q.get("state", [""])[0]) if code else "Sign-in was cancelled."
            if not problem:
                F.show_window()
                if not F.ACCOUNT.state().get("mfa_required") and getattr(F, "SYNC", None) is not None:
                    threading.Thread(target=F.SYNC.sync_now, daemon=True).start()
            ok_msg = ("Enter your 2FA code in FastDL to finish signing in. You can close this tab."
                      if not problem and F.ACCOUNT.state().get("mfa_required")
                      else "You're signed in to FastDL. You can close this tab.")
            page = ('<!DOCTYPE html><meta charset="utf-8"><title>FastDL</title><body style="font:16px system-ui;margin:3em">'
                    '<h1 style="font-size:22px">FastDL</h1><p>' + html.escape(problem or ok_msg) + "</p>")
            return self.send(400 if problem else 200, page.encode(), "text/html; charset=utf-8")
        if urllib.parse.urlparse(self.path).path == "/":  # also "/?progress=<id>": a download's own window
            if F._UI_BYTES is None:
                with open(F.UI_FILE, "rb") as f:
                    F._UI_BYTES = f.read()
                F._UI_BYTES_GZ = gzip.compress(F._UI_BYTES, compresslevel=6)
            return self.send(200, F._UI_BYTES, "text/html; charset=utf-8", precompressed_gz=F._UI_BYTES_GZ)
        if self.path == "/logo.png":  # header logo and page icon
            if F._LOGO_BYTES is None:
                with open(F.LOGO, "rb") as f:
                    F._LOGO_BYTES = f.read()
            return self.send(200, F._LOGO_BYTES, "image/png")
        q = urllib.parse.urlparse(self.path).path.strip("/").split("/")
        if q[:2] == ["api", "batch"] and len(q) == 3:
            with F.BATCH_LOCK:
                entry = F.BATCH_IMPORTS.pop(q[2], None)
            if entry is None or time.monotonic() - entry[0] > 300:
                return self.send(404, {"error": "These links expired; send them again from your browser"})
            return self.send(200, {"urls": entry[1]})
        if q[:2] == ["api", "dialog"] and len(q) == 3 and q[2] in F.DIALOGS:  # filling a Download File Info window
            s = F.settings()
            spec = F.DIALOGS[q[2]]
            return self.send(200, {
                "url": spec["page"], "filename": spec["filename"], "size": spec["size"], "ext": spec["ext"],
                "size_approx": spec.get("size_approx", False),
                "category": spec["category"], "categories": F.categories(),
                "folders": {c: F.cat_folder(c) for c in F.categories()}, "remembered": sorted((s.get("cat_paths") or {})),
                "recent": s.get("recent", [])})
        if self.path == "/api/settings":
            return self.send(200, F.options())
        if self.path == "/api/categories":
            return self.send(200, {"categories": F.categories(), "custom": F.categories()[len(F.BUILTIN_CATS):]})
        if self.path == "/api/schedule":
            waiting = sum(d.scheduled and d.status in ("paused", "error") for d in F.M.all())
            return self.send(200, {**F.SCHEDULE_DEFAULT, **(F.settings().get("schedule") or {}), "waiting": waiting})
        if self.path == "/api/update":
            return self.send(200, {"current": F.APP_VERSION, "update": {k: v for k, v in F.UPDATE.items()},
                                   "source": F.settings().get("update_url") or F.UPDATE_URL})
        if self.path == "/api/power":
            return self.send(200, {"pending": F.M.power_pending, "note": F.M.power_note})
        if self.path == "/api/links":
            return self.send(200, {"enabled": F.MULTILINK, "links": F.links()})
        if self.path == "/api/downloads":
            return self.send(200, [d.info() for d in F.M.all()])
        if self.path == "/api/sync":
            return self.send(200, F.SYNC.state() if getattr(F, "SYNC", None) else {"enabled": False, "history": []})
        if self.path == "/api/remote/overview" or self.path == "/api/remote/overview?cached=1":
            cached = self.path.endswith("?cached=1")
            return self.send(200, F.REMOTE.overview(refresh=not cached) if getattr(F, "REMOTE", None) else {"enabled": False, "devices": [], "commands": []})
        self.send(404, {"error": "not found"})

    def account(self, p, body=None):
        """The window's sign-in screen and Options: state, Google/Passkey sign-in, 2FA (TOTP), sign out."""
        body = body if isinstance(body, dict) else {}
        if p == ["api", "account"]:
            return self.send(200, F.ACCOUNT.state())
        if p == ["api", "account", "security"]:
            return self.send(200, F.ACCOUNT.security_status())
        if p == ["api", "account", "signin"] and F.ACCOUNT.required:
            F.webbrowser.open(F.ACCOUNT.sign_in_url())  # Google refuses sign-in inside app windows: the user's browser
            return self.send(200, F.ACCOUNT.state())
        if p == ["api", "account", "mfa", "enroll"]:
            try:
                return self.send(200, F.ACCOUNT.mfa_enroll())
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "mfa", "verify"]:
            try:
                st = F.ACCOUNT.mfa_verify(body.get("code"), body.get("factor_id"))
                if st.get("allowed") and getattr(F, "SYNC", None) is not None:
                    threading.Thread(target=F.SYNC.sync_now, daemon=True).start()
                return self.send(200, st)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "mfa", "disable"]:
            try:
                return self.send(200, F.ACCOUNT.mfa_disable(body.get("code")))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "passkey", "signin"] and F.ACCOUNT.required:
            try:
                F.webbrowser.open(F.ACCOUNT.passkey_start("signin"))
                return self.send(200, F.ACCOUNT.state())
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "passkey", "register"] and F.ACCOUNT.required:
            try:
                F.webbrowser.open(F.ACCOUNT.passkey_start("register"))
                return self.send(200, F.ACCOUNT.state())
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "passkey", "delete"] and F.ACCOUNT.required:
            try:
                return self.send(200, F.ACCOUNT.passkey_delete(body.get("id")))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "account", "signout"]:
            F.ACCOUNT.sign_out()
            if getattr(F, "SYNC", None) is not None:
                F.SYNC.forget_account()
            return self.send(200, F.ACCOUNT.state())
        if p == ["api", "account", "delete"]:
            problem = F.ACCOUNT.delete()
            if not problem and getattr(F, "SYNC", None) is not None:
                F.SYNC.forget_account()
            return self.send(400 if problem else 200, {"error": problem} if problem else F.ACCOUNT.state())
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/auth/passkey-callback":
            if not self.trusted(public=True):
                return self.send(403, {"error": "forbidden"})
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= 256 * 1024:
                    return self.send(413, {"error": "request too large"})
                raw = self.rfile.read(size).decode("utf-8", errors="replace")
                form = urllib.parse.parse_qs(raw)
            except Exception:
                return self.send(400, {"error": "bad form"})
            mode = (form.get("mode") or [""])[0]
            problem = F.ACCOUNT.passkey_finish(
                (form.get("state") or [""])[0],
                mode,
                (form.get("payload") or [""])[0],
                (form.get("error") or [""])[0],
            )
            if not problem:
                F.show_window()
                if mode == "signin" and not F.ACCOUNT.state().get("mfa_required") and getattr(F, "SYNC", None) is not None:
                    threading.Thread(target=F.SYNC.sync_now, daemon=True).start()
            ok_msg = ("Passkey added to your FastDL account! You can close this tab." if mode == "register"
                      else ("Enter your 2FA code in FastDL to finish signing in. You can close this tab."
                            if F.ACCOUNT.state().get("mfa_required")
                            else "Signed in to FastDL with your Passkey. You can close this tab."))
            page = ('<!DOCTYPE html><meta charset="utf-8"><title>FastDL</title><body style="font:16px system-ui;margin:3em">'
                    '<h1 style="font-size:22px">FastDL</h1><p>' + html.escape(problem or ok_msg) + "</p>")
            return self.send(400 if problem else 200, page.encode(), "text/html; charset=utf-8")
        if not self.trusted():
            return self.send(403, {"error": "forbidden"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= F.MAX_BODY:  # a negative length would block reading until the client hangs up
                return self.send(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(size) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        p = self.path.strip("/").split("/")
        if p[:2] == ["api", "account"]:
            return self.account(p, body)
        # signed out (or deactivated): new downloads wait; the window shows its sign-in screen instead. A check-in at
        # most once a minute first, so an admin's Deactivate or Sign out counts now, not at tomorrow's check.
        gated = p not in (["api", "show"], ["api", "links"]) and p[:2] != ["api", "update"]
        if gated:
            F.ACCOUNT.check_if_stale()
        if gated and not F.ACCOUNT.allowed():
            F.show_window()
            return self.send(401, {"error": "Sign in to FastDL first: its window shows how.", "signin": True})
        if p == ["api", "batch"]:
            try:
                return self.send(200, F.batch_import(body.get("urls") if isinstance(body, dict) else None))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "sync", "now"]:
            return self.send(200, F.SYNC.sync_now())
        if p == ["api", "sync", "clear"]:
            return self.send(200, F.SYNC.clear_cloud_history())
        if p == ["api", "remote", "send"]:
            try:
                res = F.REMOTE.send_command(
                    body.get("target_device_key"),
                    body.get("action"),
                    body.get("url"),
                    body.get("download_id"),
                )
                return self.send(200, res)
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "remote", "heartbeat"]:
            return self.send(200, F.REMOTE.heartbeat() or {"ok": False})
        if p == ["api", "links"]:
            F.MULTILINK = bool(body.get("enabled"))  # applies to downloads that start from now on
            F.settings(multilink=F.MULTILINK)  # kept after a restart (it used to turn back ON every time)
            if getattr(F, "SYNC", None) is not None:
                F.SYNC.note_settings_changed()
            return self.send(200, {"enabled": F.MULTILINK, "links": F.links()})
        if p == ["api", "settings"]:  # Options
            o, new = F.options(), {}
            try:
                new["conns"] = min(32, max(1, int(body.get("conns", o["conns"]))))
                new["max_active"] = min(10, max(1, int(body.get("max_active", o["max_active"]))))
                new["global_limit"] = max(0, int(body.get("global_limit", o["global_limit"])))
                new["skip_smaller_mb"] = max(0.0, float(body.get("skip_smaller_mb", o["skip_smaller_mb"])))
            except (TypeError, ValueError):
                return self.send(400, {"error": "Numbers only, please"})
            folder = str(body.get("folder", o["folder"]) or "").strip()
            if folder and F.folder_error(folder):
                return self.send(400, {"error": F.folder_error(folder)})
            new["folder"] = folder
            proxy = str(body.get("proxy", o["proxy"]) or "").strip()
            if not F.proxy_ok(proxy):
                return self.send(400, {"error": "Proxy: leave it empty, type none, or give it like http://127.0.0.1:8080"})
            new["proxy"] = proxy
            browser = str(body.get("cookies_browser", o["cookies_browser"]) or "").strip().lower()
            if browser and browser not in F.COOKIE_BROWSERS:
                return self.send(400, {"error": "Browser login: choose Firefox, Chrome, Edge or Brave"})
            cfile = str(body.get("cookies_file", o["cookies_file"]) or "").strip().strip('"')
            if cfile and not os.path.isfile(cfile):
                return self.send(400, {"error": "The cookies file wasn't found: give its full path, like C:/Users/you/cookies.txt"})
            new["cookies_browser"], new["cookies_file"] = browser, cfile
            new["skip_types"] = " ".join(re.findall(r"[a-z0-9]{1,8}", str(body.get("skip_types", o["skip_types"])).lower()))
            for k in ("multilink", "ask_browser", "close_done", "dns_fallback", "scan_done", "sync_enabled", "auto_extract", "delete_archive"):
                new[k] = bool(body.get(k, o[k]))
            theme = str(body.get("theme", o.get("theme", "dark")) or "dark").strip().lower()
            new["theme"] = theme if theme in ("dark", "light", "system") else "dark"
            F.settings(**new)
            # no update_url here: the update address is only changed by hand in settings.json, because whoever
            # sets it chooses the installer FastDL downloads and runs (its hash comes from the same file)
            if "autostart" in body and os.name == "nt":
                F.settings(autostart=bool(body["autostart"]))
                F.set_autostart(bool(body["autostart"]))
            F.apply_options()
            if getattr(F, "SYNC", None) is not None:
                F.SYNC.note_settings_changed()
            return self.send(200, F.options())
        if p == ["api", "schedule"]:
            start, stop = str(body.get("start") or ""), str(body.get("stop") or "")
            days = body.get("days")
            if not F.HHMM.match(start) or (stop and not F.HHMM.match(stop)):
                return self.send(400, {"error": "Times must look like 02:30"})
            if not isinstance(days, list) or not days or not all(isinstance(x, int) and 0 <= x <= 6 for x in days):
                return self.send(400, {"error": "Pick at least one day"})
            sched = {"enabled": bool(body.get("enabled")), "start": start, "stop": stop, "days": sorted(set(days))}
            F.settings(schedule=sched)
            if getattr(F, "SYNC", None) is not None:
                F.SYNC.note_settings_changed()
            return self.send(200, sched)
        if p in (["api", "schedule", "start"], ["api", "schedule", "stop"]):
            F.M.run_schedule(p[2] == "start")
            return self.send(200, {"ok": True})
        if len(p) == 4 and p[:2] == ["api", "progress"] and p[3] in ("open", "close"):
            if p[3] == "close":
                F.close_progress(p[2])
                return self.send(200, {"ok": True})
            return self.send(200, {"window": F.open_progress(p[2])})  # False: no app window, page shows it inline
        if p == ["api", "update", "check"]:
            try:
                found = F.check_update()
            except Exception as e:
                return self.send(200, {"current": F.APP_VERSION, "error": F.friendly_error(e)})
            return self.send(200, {"current": F.APP_VERSION, "update": found or {}})
        if p == ["api", "update", "install"]:
            if not F.UPDATE.get("url"):
                return self.send(400, {"error": "No update to install"})
            threading.Thread(target=F.install_update, daemon=True).start()
            return self.send(200, {"ok": True})
        if p == ["api", "show"]:
            F.show_window(splash=True)
            return self.send(200, {"ok": True})
        if p == ["api", "categories"]:  # the dialog's + button: a category of your own
            name = F.clean(str(body.get("name") or "")).strip()
            if not name:
                return self.send(400, {"error": "Type a name for the category"})
            if name not in F.categories():
                F.settings(categories=F.settings().get("categories", []) + [name])
                if getattr(F, "SYNC", None) is not None:
                    F.SYNC.note_settings_changed()
            return self.send(200, {"name": name, "categories": F.categories(), "folder": F.cat_folder(name)})
        if len(p) == 4 and p[:2] == ["api", "dialog"] and p[3] in ("submit", "cancel") and p[2] in F.DIALOGS:
            if p[3] == "cancel":
                spec = F.DIALOGS.pop(p[2])
                if spec.get("window"):
                    try:
                        threading.Timer(0.2, spec["window"].destroy).start()
                    except Exception:
                        pass
                return self.send(200, {"ok": True})
            folder, filename = str(body.get("folder") or "").strip(), F.clean(str(body.get("filename") or ""))
            if not folder or not filename:
                return self.send(400, {"error": "Choose where to save it"})
            if F.folder_error(folder):
                return self.send(400, {"error": F.folder_error(folder)})
            spec = F.DIALOGS.pop(p[2])
            if spec.get("window"):
                try:
                    threading.Timer(0.2, spec["window"].destroy).start()  # after this reply reaches the window
                except Exception:
                    pass
            cat = str(body.get("category") or spec["category"])
            s = F.settings()
            if body.get("remember"):  # "Remember this path for <category>"
                F.settings(cat_paths={**(s.get("cat_paths") or {}), cat: folder})
            F.settings(recent=[folder] + [r for r in s.get("recent", []) if r != folder][:7])  # Save As history
            later = bool(body.get("later"))
            d = F.M.add(spec["url"], folder, spec["headers"], spec["kind"], spec["streams"], None, later, F.CONNS,
                      spec["format"], str(body.get("desc") or ""), filename, source=spec.get("source") or "")
            d.category = cat
            if "auto_extract" in body:
                d.auto_extract = bool(body["auto_extract"])
            if body.get("extract_password"):
                d.extract_password = str(body["extract_password"])[:128]
            if "delete_archive" in body:
                d.delete_archive = bool(body["delete_archive"])
            if not later:
                F.open_progress(d.id)
            return self.send(200, d.info())
        if p == ["api", "playlist", "inspect"]:
            try:
                return self.send(200, F.inspect_playlist(body.get("url")))
            except Exception as e:
                return self.send(400, {"error": F.friendly_error(e)})
        if p == ["api", "playlist", "download"]:
            try:
                return self.send(200, F.queue_playlist(
                    body.get("title") or "Playlist",
                    body.get("entries") or [],
                    body.get("folder") or "",
                    body.get("preset") or "1080p",
                    body.get("numbered", True),
                    body.get("create_subfolder", True),
                    body.get("later", False),
                ))
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "media", "probe"]:
            try:
                return self.send(200, F.probe_download_media(str(body.get("id") or "")))
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if p == ["api", "media", "convert"]:
            try:
                return self.send(200, F.convert_download_media(
                    str(body.get("id") or ""),
                    body.get("preset") or "mp3",
                    body.get("start"),
                    body.get("end"),
                    body.get("bitrate") or "320k",
                    body.get("fast_copy", True),
                ))
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "extract" and F.M.contains(p[2]):
            try:
                return self.send(200, F.extract_download_archive(p[2], body.get("password"), body.get("delete_after", False)))
            except Exception as e:
                return self.send(400, {"error": str(e)})
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "open_extracted" and F.M.contains(p[2]):
            d = F.M.get(p[2])
            folder = getattr(d, "extracted_to", None) if d else None
            if folder and os.path.isdir(folder) and hasattr(os, "startfile"):
                os.startfile(folder)
            return self.send(200, {"ok": bool(folder)})
        if p == ["api", "grab"]:  # site grabber: list the files a page links to
            url = str(body.get("url", "")).strip()
            if not url.startswith(("http://", "https://")):
                return self.send(400, {"error": "Type the address of a web page (https://...)"})
            try:
                return self.send(200, {"links": F.grab_links(url, {"Cookie": str(body["cookie"])} if body.get("cookie") else {})})
            except Exception as e:
                return self.send(400, {"error": F.friendly_error(e)})
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "checksum" and F.M.contains(p[2]):
            d, value = F.M.get(p[2]), F.parse_checksum(body.get("checksum"))
            if not d:
                return self.send(404, {"error": "not found"})
            if isinstance(d, F.Torrent):
                return self.send(400, {"error": "Torrents are checked piece by piece by BitTorrent itself"})
            if value is None:
                return self.send(400, {"error": "That isn't an MD5, SHA-1, SHA-256 or SHA-512 checksum"})
            d.checksum, d.verified = value, None
            if d.status == "done":
                threading.Thread(target=F.verify, args=(d,), daemon=True).start()
            return self.send(200, d.info())
        if p == ["api", "browse"]:
            return self.send(200, {"folder": F.browse(str(body.get("folder") or F.DEFAULT_FOLDER))})
        if p == ["api", "downloads"] and body.get("torrent"):  # .torrent file from the Add dialog
            folder = str(body.get("folder") or "").strip() or F.DEFAULT_FOLDER
            if folder and F.folder_error(folder):
                return self.send(400, {"error": F.folder_error(folder)})
            try:
                path = F.save_torrent(str(body["torrent"]), str(body.get("torrent_name") or ""))
            except (ValueError, TypeError):
                return self.send(400, {"error": "That is not a valid .torrent file."})
            d = F.M.add(path, folder, {}, "torrent", later=bool(body.get("later")))
            if not body.get("later"):
                F.open_progress(d.id)
            return self.send(200, d.info())
        if p in (["api", "downloads"], ["api", "formats"], ["api", "dialog"]):
            url = str(body.get("url", "")).strip()
            if not url.startswith(("http://", "https://", "magnet:")):
                return self.send(400, {"error": "need an http(s) or magnet link"})
            headers = {h: str(body[k]) for h, k in (("Referer", "referer"), ("Origin", "origin"), ("Cookie", "cookie"), ("User-Agent", "ua")) if body.get(k)}
            streams = [{
                "url": s["url"], "manifest": bool(s.get("manifest")), "isSegment": bool(s.get("isSegment")),
                **({"referer": str(s["referer"])} if str(s.get("referer", "")).startswith(("http://", "https://")) else {}),
                **({"origin": str(s["origin"])} if str(s.get("origin", "")).startswith(("http://", "https://")) else {}),
            } for s in body.get("streams") or []
                       if isinstance(s, dict) and str(s.get("url", "")).startswith(("http://", "https://"))]
            if p[1] == "formats":
                return self.send(200, F.formats(url, headers, streams, body.get("title")))
            if body.get("kind") in (None, "file") and url.startswith("http"):
                old = F.M.match_expired(url, headers)  # the same file again, from a fresh link: continue it
                if old:
                    F.open_progress(old.id)
                    return self.send(200, {**old.info(), "window": "resumed", "resumed": True})
            if p[1] == "dialog":  # quality picked / browser download caught: ask the user first, like IDM
                return self.send(200, {"window": F.open_dialog(F.dialog_spec(body, headers, streams))})
            try:
                conns = min(32, max(1, int(body.get("conns") or F.CONNS)))  # past 32 servers ban you, not speed you up
            except (TypeError, ValueError):
                return self.send(400, {"error": "conns must be a number"})
            raw = body.get("mirrors") or []
            raw = raw.split() if isinstance(raw, str) else raw  # the dialog's box: one link per line
            mirrors = [m.strip() for m in raw if isinstance(m, str) and m.strip().startswith(("http://", "https://"))][:10]
            cat = body.get("category") if body.get("category") in F.categories() else None
            checksum = F.parse_checksum(body.get("checksum"))
            if checksum is None:
                return self.send(400, {"error": "Checksum: paste the MD5, SHA-1, SHA-256 or SHA-512 the site shows"})
            folder = str(body.get("folder") or "").strip() or (F.cat_folder(cat) if cat else F.DEFAULT_FOLDER)
            if folder and F.folder_error(folder):
                return self.send(400, {"error": F.folder_error(folder)})
            post, response = body.get("post"), None
            if post:  # form download: send the form now, while the browser's own download waits paused
                try:
                    post = {"body": base64.b64encode(base64.b64decode(str(post.get("body", "")), validate=True)).decode(),
                            "type": str(post.get("type") or "application/x-www-form-urlencoded")[:200]}
                    probe_dl = F.Download(url, folder, headers)
                    probe_dl.post = post
                    response = probe_dl._open_post()
                except Exception as e:  # e.g. a one-time form: the browser keeps its download
                    return self.send(400, {"error": F.friendly_error(e)})
                if response.geturl() == url and response.headers.get_content_type() == "text/html":
                    response.close()  # the server answered with a page, not the file: leave it to the browser
                    return self.send(400, {"error": "The site answered with a web page, not the file"})
            d = F.M.add(url, folder, headers, body.get("kind"), streams,
                      body.get("title"), bool(body.get("later")), conns,
                      body.get("format") or None, str(body.get("desc") or ""), body.get("filename") or None, mirrors,
                      post, response, F.source_link(body))
            d.category, d.checksum = cat, checksum or d.checksum
            if not body.get("quiet"):  # quiet: "Download all" / the site grabber add many at once: no pile of pop-ups
                F.notify("Download started", body.get("filename") or d.name or urllib.parse.urlparse(url).hostname or url)
                if not body.get("later"):
                    F.open_progress(d.id)  # its own window pops up, like IDM's (also while FastDL sits in the tray)
            return self.send(200, d.info())
        if p == ["api", "power", "cancel"]:
            F.M.cancel_power()
            return self.send(200, {"ok": True})
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "options" and F.M.contains(p[2]):
            d = F.M.get(p[2])
            if not d:
                return self.send(404, {"error": "not found"})
            try:
                limit = None if body.get("limit") is None else max(0, int(body["limit"]))
            except (TypeError, ValueError):
                return self.send(400, {"error": "limit must be bytes per second"})
            on_done = body.get("on_done")
            if on_done is not None and on_done not in F.ON_DONE:
                return self.send(400, {"error": f"on_done must be one of {', '.join(F.ON_DONE)}"})
            sched = body.get("scheduled")
            F.M.options(d, limit, on_done, None if sched is None else bool(sched))
            return self.send(200, d.info())
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "files" and F.M.contains(p[2]):
            d = F.M.get(p[2])  # torrent: which files to download
            if not d:
                return self.send(404, {"error": "not found"})
            known = {f["index"] for f in getattr(d, "files", ())}
            sel = body.get("selected")
            if not isinstance(d, F.Torrent) or not known:
                return self.send(400, {"error": "This download has no file list"})
            if not isinstance(sel, list) or not sel or not all(isinstance(i, int) and i in known for i in sel):
                return self.send(400, {"error": "Pick at least one file"})
            d.choose(sel)
            return self.send(200, d.info())
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] == "remove" and F.M.contains(p[2]):
            d = F.M.get(p[2])
            if d:
                F.M.remove(d, files=bool(body.get("files")))  # files: "also delete the file from disk"
            F.close_progress(p[2])
            return self.send(200, {"ok": True})
        if len(p) == 4 and p[:2] == ["api", "downloads"] and p[3] in ("pause", "resume", "folder") and F.M.contains(p[2]):
            d = F.M.get(p[2])
            if d:
                getattr(F.M, p[3])(d)
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    # Python's default (SO_REUSEADDR) lets a 2nd program on Windows bind the same port and steal requests;
    # off, the port is ours alone, and "port taken" reliably means "FastDL is already running"
    allow_reuse_address = False
    daemon_threads = True
