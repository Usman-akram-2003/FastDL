"""FastDL Cloud Sync (Windows): syncs portable settings and download history per Google account via Supabase RPCs.

Privacy & security:
- NEVER uploads passwords, OAuth tokens, browser/site cookies, proxy credentials, or local filesystem paths.
- Uses Account's authenticated RPC channel through the Cloudflare relay (works where supabase.co is blocked).
- Offline-first: local settings and downloads always work when offline or before supabase/sync.sql is deployed."""
from datetime import datetime, timezone
import json
import os
import re
import threading
import time
import urllib.parse

SHARED_KEYS = ("theme", "conns", "max_active")
WINDOWS_KEYS = (
    "global_limit", "multilink", "ask_browser", "skip_smaller_mb", "skip_types",
    "close_done", "dns_fallback", "scan_done", "auto_extract", "delete_archive",
)
VALID_THEMES = ("dark", "light", "system")
VALID_KINDS = ("download", "video", "torrent")
VALID_STATUSES = ("downloading", "queued", "paused", "done", "error")
HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
SYNC_EVERY = 5 * 60
DEBOUNCE_SEC = 2.0


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _ts_iso(epoch):
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OSError):
        return _now_iso()


def _parse_iso(val):
    if not val or not isinstance(val, str):
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def sanitize_url(url):
    """Return a clean http(s) or magnet URL with any embedded user:pass@ stripped, or '' if local/invalid."""
    u = str(url or "").strip()
    if not u:
        return ""
    low = u.lower()
    if low.startswith("magnet:"):
        return u[:2048]
    if not low.startswith(("http://", "https://")):
        return ""
    try:
        parts = urllib.parse.urlsplit(u)
        if not parts.hostname:
            return ""
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        clean = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        return clean[:2048]
    except ValueError:
        return ""


def extract_portable_settings(opts, raw_settings):
    """Extract only portable, secret-free settings (never folders, paths, proxies, cookies, or tokens)."""
    shared = {
        "theme": opts.get("theme") if opts.get("theme") in VALID_THEMES else "dark",
        "conns": min(32, max(1, int(opts.get("conns", 8)))),
        "max_active": min(10, max(1, int(opts.get("max_active", 3)))),
    }
    win = {}
    for k in WINDOWS_KEYS:
        if k in opts:
            win[k] = opts[k]
    sched = raw_settings.get("schedule")
    if isinstance(sched, dict):
        win["schedule"] = {
            "enabled": bool(sched.get("enabled")),
            "start": str(sched.get("start") or "02:00"),
            "stop": str(sched.get("stop") or ""),
            "days": sorted({int(x) for x in (sched.get("days") or []) if isinstance(x, int) and 0 <= x <= 6}),
        }
    cats = raw_settings.get("categories")
    if isinstance(cats, list):
        win["categories"] = [str(c).strip()[:60] for c in cats if isinstance(c, str) and c.strip()][:40]
    return shared, win


def validate_incoming_settings(shared, win):
    """Validate cloud settings before applying locally; ignores unknown/unsafe keys (never folders/proxy/cookies)."""
    updates = {}
    if isinstance(shared, dict):
        if shared.get("theme") in VALID_THEMES:
            updates["theme"] = shared["theme"]
        try:
            if "conns" in shared:
                updates["conns"] = min(32, max(1, int(shared["conns"])))
        except (TypeError, ValueError):
            pass
        try:
            if "max_active" in shared:
                updates["max_active"] = min(10, max(1, int(shared["max_active"])))
        except (TypeError, ValueError):
            pass
    if isinstance(win, dict):
        for k in ("multilink", "ask_browser", "close_done", "dns_fallback", "scan_done", "auto_extract", "delete_archive"):
            if k in win and isinstance(win[k], bool):
                updates[k] = win[k]
        try:
            if "global_limit" in win:
                updates["global_limit"] = max(0, int(win["global_limit"]))
        except (TypeError, ValueError):
            pass
        try:
            if "skip_smaller_mb" in win:
                updates["skip_smaller_mb"] = max(0.0, float(win["skip_smaller_mb"]))
        except (TypeError, ValueError):
            pass
        if isinstance(win.get("skip_types"), str):
            updates["skip_types"] = " ".join(re.findall(r"[a-z0-9]{1,8}", win["skip_types"].lower()))
        sched = win.get("schedule")
        if isinstance(sched, dict):
            start, stop = str(sched.get("start") or ""), str(sched.get("stop") or "")
            days = sched.get("days")
            if HHMM.match(start) and (not stop or HHMM.match(stop)) and isinstance(days, list):
                clean_days = sorted({int(x) for x in days if isinstance(x, int) and 0 <= x <= 6})
                if clean_days:
                    updates["schedule"] = {"enabled": bool(sched.get("enabled")), "start": start, "stop": stop, "days": clean_days}
        cats = win.get("categories")
        if isinstance(cats, list):
            updates["categories"] = [str(c).strip()[:60] for c in cats if isinstance(c, str) and c.strip()][:40]
    return updates


class Sync:
    def __init__(self, home, account, get_downloads, get_options, get_raw_settings, apply_settings_fn):
        self.file = os.path.join(home, "sync.json")
        self.account = account
        self.get_downloads = get_downloads
        self.get_options = get_options
        self.get_raw_settings = get_raw_settings
        self.apply_settings_fn = apply_settings_fn
        self.lock = threading.RLock()
        self._timer = None
        self.syncing = False
        self.last_error = ""
        self.s = self._load()

    def _load(self):
        try:
            with open(self.file, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("history", {})
                data.setdefault("tombstones", {})
                return data
        except (OSError, ValueError):
            pass
        return {"owner": "", "last_sync": None, "last_ok": 0.0, "settings_at": "", "history": {}, "tombstones": {}}

    def _save(self):
        os.makedirs(os.path.dirname(self.file), exist_ok=True)
        with open(self.file + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.s, f)
        os.replace(self.file + ".tmp", self.file)

    def forget_account(self):
        """Signed out, or the account deleted: its history from other devices doesn't stay on this PC."""
        with self.lock:
            self.s = {"owner": "", "last_sync": None, "last_ok": 0.0, "settings_at": "", "history": {}, "tombstones": {}}
            self._save()

    def _reset_if_account_changed(self):
        email = (self.account.state().get("email") or "").lower()
        if email and self.s.get("owner") and self.s.get("owner") != email:
            self.s = {"owner": email, "last_sync": None, "last_ok": 0.0, "settings_at": "", "history": {}, "tombstones": {}}
            self._save()
        elif email and not self.s.get("owner"):
            self.s["owner"] = email

    def enabled(self):
        return bool(self.get_options().get("sync_enabled", True)) and self.account.required and self.account.allowed()

    def note_settings_changed(self):
        with self.lock:
            self.s["settings_at"] = _now_iso()
            self._save()
        self.schedule_push()

    def note_download_changed(self):
        self.schedule_push()

    def note_deleted(self, item_id):
        if not item_id:
            return
        with self.lock:
            ts = _now_iso()
            self.s.setdefault("tombstones", {})[str(item_id)] = ts
            self.s.setdefault("history", {}).pop(str(item_id), None)
            self._save()
        self.schedule_push()

    def schedule_push(self):
        if not self.enabled():
            return
        with self.lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(DEBOUNCE_SEC, self._bg_sync)
            self._timer.daemon = True
            self._timer.start()

    def _bg_sync(self):
        try:
            self.sync_now()
        except Exception:
            pass

    def _local_history_payload(self):
        dev_name = self.account.device_name()
        rows = []
        now_iso = _now_iso()
        items = sorted(self.get_downloads(), key=lambda d: d.get("added") or 0, reverse=True)
        for d in items[:180]:
            url = sanitize_url(d.get("url"))
            if not url:
                continue
            item_id = str(d.get("id") or "").strip()[:64]
            if not item_id:
                continue
            name = str(d.get("name") or "").strip() or os.path.basename(urllib.parse.urlsplit(url).path) or url[:80]
            kind = d.get("kind") if d.get("kind") in VALID_KINDS else "download"
            status = d.get("status") if d.get("status") in VALID_STATUSES else "done"
            size = d.get("size")
            rows.append({
                "item_id": item_id,
                "url": url,
                "name": name[:260],
                "size": int(size) if isinstance(size, (int, float)) and size >= 0 else None,
                "kind": kind,
                "category": (str(d.get("category") or "").strip()[:60] or None),
                "status": status,
                "platform": "windows",
                "device_name": dev_name,
                "added_at": _ts_iso(d.get("added")),
                "updated_at": now_iso,
                "deleted": False,
            })
        for item_id, ts in list((self.s.get("tombstones") or {}).items())[:20]:
            rows.append({
                "item_id": str(item_id)[:64],
                "url": "",
                "name": "",
                "platform": "windows",
                "device_name": dev_name,
                "updated_at": ts,
                "deleted": True,
            })
        return rows

    def sync_now(self):
        if not self.enabled():
            return self.state()
        with self.lock:
            if self.syncing:
                return self.state()
            self.syncing = True
            self.last_error = ""
            self._reset_if_account_changed()
            since = self.s.get("last_sync")
            local_settings_at = self.s.get("settings_at") or ""

        try:
            # 1. Pull remote settings & history deltas
            pulled = self.account.call_rpc("/rest/v1/rpc/sync_pull", {"p_since": since})
            if pulled is None:
                with self.lock:
                    self.last_error = "Offline or cloud sync not enabled on server yet."
                return self.state()
            if isinstance(pulled, dict) and pulled.get("error") == "signed_out":
                return self.state()

            cloud_settings_at = (pulled.get("settings_updated_at") or "") if isinstance(pulled, dict) else ""
            cloud_settings = pulled.get("settings") if isinstance(pulled, dict) else None
            applied_remote = False
            if isinstance(cloud_settings, dict) and (
                not local_settings_at or _parse_iso(cloud_settings_at) > _parse_iso(local_settings_at)
            ):
                updates = validate_incoming_settings(cloud_settings.get("shared"), cloud_settings.get("windows"))
                if updates:
                    self.apply_settings_fn(updates)
                with self.lock:
                    self.s["settings_at"] = cloud_settings_at or _now_iso()
                applied_remote = True

            with self.lock:
                hist_map = self.s.setdefault("history", {})
                for row in (pulled.get("history") or []) if isinstance(pulled, dict) else []:
                    if not isinstance(row, dict) or not row.get("item_id"):
                        continue
                    iid = str(row["item_id"])
                    if row.get("deleted"):
                        hist_map.pop(iid, None)
                    elif sanitize_url(row.get("url")):
                        hist_map[iid] = row

            # 2. Push portable settings (if local is newer or cloud empty) & local history + tombstones
            opts = self.get_options()
            raw = self.get_raw_settings()
            shared, win = extract_portable_settings(opts, raw)
            push_settings = (not applied_remote) and (
                not cloud_settings_at or _parse_iso(local_settings_at) >= _parse_iso(cloud_settings_at)
            )
            with self.lock:
                history_rows = self._local_history_payload()
                push_at = self.s.get("settings_at") or _now_iso()

            payload = {
                "p_shared": shared if push_settings else None,
                "p_platform": "windows",
                "p_platform_settings": win if push_settings else None,
                "p_settings_at": push_at if push_settings else None,
                "p_history": history_rows,
            }
            pushed = self.account.call_rpc("/rest/v1/rpc/sync_push", payload)
            if pushed is None:
                with self.lock:
                    self.last_error = "Couldn't reach FastDL sync server."
                return self.state()

            server_time = (pushed.get("server_time") if isinstance(pushed, dict) else None) or (
                pulled.get("server_time") if isinstance(pulled, dict) else None
            ) or _now_iso()

            with self.lock:
                hist_map = self.s.setdefault("history", {})
                for r in history_rows:
                    if r.get("deleted"):
                        self.s.setdefault("tombstones", {}).pop(r["item_id"], None)
                        hist_map.pop(r["item_id"], None)
                    else:
                        hist_map[r["item_id"]] = r
                # Keep local cache bounded to newest 500 items
                if len(hist_map) > 500:
                    keep = sorted(hist_map.items(), key=lambda kv: _parse_iso(kv[1].get("added_at")), reverse=True)[:500]
                    self.s["history"] = dict(keep)
                if push_settings and not self.s.get("settings_at"):
                    self.s["settings_at"] = push_at
                self.s["last_sync"] = server_time
                self.s["last_ok"] = time.time()
                self._save()
        except Exception as e:
            with self.lock:
                self.last_error = str(e)
        finally:
            with self.lock:
                self.syncing = False
        return self.state()

    def clear_cloud_history(self):
        if not self.account.required or not self.account.allowed():
            return {"ok": False, "error": "Sign in first to clear cloud history."}
        res = self.account.call_rpc("/rest/v1/rpc/sync_clear_history", {})
        if res is None:
            return {"ok": False, "error": "Couldn't reach FastDL sync server."}
        with self.lock:
            self.s["history"] = {}
            self.s["tombstones"] = {}
            self.s["last_sync"] = (res.get("server_time") if isinstance(res, dict) else None) or _now_iso()
            self.s["last_ok"] = time.time()
            self._save()
        return {"ok": True, **self.state()}

    def state(self):
        with self.lock:
            local_ids = {str(d.get("id")) for d in self.get_downloads()}
            dev_name = self.account.device_name()
            rows = []
            for r in (self.s.get("history") or {}).values():
                if not isinstance(r, dict) or r.get("deleted") or not r.get("url"):
                    continue
                rows.append({
                    **r,
                    "on_this_device": r.get("item_id") in local_ids,
                    "from_this_device": r.get("platform") == "windows" and r.get("device_name") == dev_name,
                })
            rows.sort(key=lambda r: _parse_iso(r.get("added_at")), reverse=True)
            return {
                "enabled": bool(self.get_options().get("sync_enabled", True)),
                "signed_in": bool(self.account.allowed()),
                "syncing": self.syncing,
                "last_ok": self.s.get("last_ok") or 0,
                "last_error": self.last_error,
                "count": len(rows),
                "history": rows[:500],
            }

    def loop(self):
        time.sleep(3)
        while True:
            try:
                if self.enabled():
                    self.sync_now()
            except Exception:
                pass
            time.sleep(SYNC_EVERY)
