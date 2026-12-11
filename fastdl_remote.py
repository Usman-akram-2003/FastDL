"""FastDL Cross-Device Remote Control & Queue (Windows).

Runs a lightweight background heartbeat while signed in:
- Pushes a privacy-safe live snapshot of local transfers (no disk paths, cookies, or credentials).
- Atomically claims and executes queued remote commands from your other devices
  (add URL, pause, resume, cancel, pause_all).
- Provides on-demand overview + command sending for the Windows 'My Devices' view."""
import threading
import time
import urllib.error
import urllib.parse

import fastdl_account
from fastdl_sync import sanitize_url

FAST_POLL_SEC = 5.0
IDLE_POLL_SEC = 20.0
NOT_DEPLOYED_BACKOFF_SEC = 60.0
HOT_WINDOW_SEC = 60.0
MAX_SNAPSHOT_ITEMS = 30
MAX_DONE_ITEMS = 5


def build_snapshot(items):
    """Build a sanitized remote transfer snapshot from Manager download info dicts.
    Never includes local file paths, cookies, headers, or credentials."""
    active_list = []
    done_list = []
    total_speed = 0
    active_count = 0

    for d in items or ():
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or "").strip()[:64]
        if not did:
            continue
        status = str(d.get("status") or "queued").lower()
        if status not in ("downloading", "queued", "paused", "done", "error", "connecting", "merging"):
            status = "downloading"
        speed = max(0, int(d.get("speed") or 0))
        done = max(0, int(d.get("done") or 0))
        raw_size = d.get("size")
        size = max(0, int(raw_size)) if isinstance(raw_size, (int, float)) and raw_size >= 0 else None
        eta = None
        if status == "downloading" and speed > 0 and size and size > done:
            eta = min(8640000, int((size - done) / speed))
        kind = str(d.get("kind") or "download").lower()
        if kind not in ("download", "video", "torrent"):
            kind = "download"
        conns = max(0, min(128, int(d.get("active") or 0)))
        name = str(d.get("name") or "").strip()[:260]
        url = sanitize_url(d.get("url"))
        if not name:
            name = (urllib.parse.urlparse(url).path.rsplit("/", 1)[-1] if url else "") or "Download"

        row = {
            "id": did,
            "name": name[:260],
            "url": url,
            "size": size,
            "done": done,
            "speed": speed if status in ("downloading", "connecting", "merging") else 0,
            "status": status,
            "kind": kind,
            "eta": eta,
            "conns": conns,
        }
        if status == "done":
            done_list.append(row)
        else:
            active_list.append(row)
            if status in ("downloading", "connecting", "merging"):
                active_count += 1
                total_speed += speed

    # Keep all active/paused/queued/error items first, then up to MAX_DONE_ITEMS most recent finished items
    transfers = (active_list + done_list[:MAX_DONE_ITEMS])[:MAX_SNAPSHOT_ITEMS]
    return transfers, total_speed, active_count


def _friendly_rpc_error(exc):
    msg = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        why = getattr(exc, "supabase", None)
        if isinstance(why, dict):
            msg = str(why.get("message") or why.get("error") or msg)
        if exc.code == 404 or "Could not find the function" in msg or "42883" in msg:
            return "Remote control isn't activated on the server yet (run supabase/remote.sql and deploy relay-worker.js)."
    if isinstance(exc, fastdl_account.SignedOut):
        return "Signed out. Please sign in again."
    return msg[:220]


class Remote:
    def __init__(self, account, get_downloads, add_url, pause_dl, resume_dl, cancel_dl, pause_all, notify=None):
        self.account = account
        self.get_downloads = get_downloads
        self.add_url = add_url
        self.pause_dl = pause_dl
        self.resume_dl = resume_dl
        self.cancel_dl = cancel_dl
        self.pause_all = pause_all
        self.notify = notify or (lambda _t, _m: None)
        self.lock = threading.RLock()
        self._wake = threading.Event()
        self._hot_until = 0.0
        self._not_deployed_until = 0.0
        self._last_overview = None
        self._last_error = None
        self._last_hb = 0.0

    def device_key(self):
        with self.account.lock:
            return str(self.account.s.get("device") or "")

    def mark_hot(self, seconds=HOT_WINDOW_SEC):
        self._hot_until = max(self._hot_until, time.monotonic() + seconds)
        self._wake.set()

    def _enabled(self):
        return bool(self.account.required and self.account.allowed() and len(self.device_key()) >= 16)

    def _execute_command(self, cmd):
        cid = cmd.get("id")
        action = str(cmd.get("action") or "")
        from_name = str(cmd.get("from_device_name") or "another device")
        status, err = "done", None
        try:
            if action == "add":
                url = sanitize_url(cmd.get("url"))
                if not url:
                    raise ValueError("Invalid URL")
                self.add_url(url, from_name)
                host = urllib.parse.urlparse(url).hostname or url[:60]
                self.notify(f"Link from {from_name}", f"Started downloading from {host}")
            elif action == "pause":
                did = str(cmd.get("download_id") or "")
                if not self.pause_dl(did):
                    raise ValueError("Download not found")
            elif action == "resume":
                did = str(cmd.get("download_id") or "")
                if not self.resume_dl(did):
                    raise ValueError("Download not found")
            elif action == "cancel":
                did = str(cmd.get("download_id") or "")
                if not self.cancel_dl(did):
                    raise ValueError("Download not found")
            elif action == "pause_all":
                self.pause_all()
            else:
                raise ValueError(f"Unknown action: {action}")
        except Exception as e:
            status, err = "failed", str(e)[:280]

        if cid:
            try:
                self.account.call_rpc("/rest/v1/rpc/remote_ack_command", {
                    "p_command_id": cid,
                    "p_status": status,
                    "p_error": err,
                })
            except Exception:
                pass
        return status == "done"

    def heartbeat(self, run_commands=True):
        """Push this PC's live snapshot and claim + execute any queued remote commands."""
        if not self._enabled():
            return None
        try:
            transfers, total_speed, active_count = build_snapshot(self.get_downloads())
            res = self.account.call_rpc("/rest/v1/rpc/remote_heartbeat", {
                "p_device_key": self.device_key(),
                "p_transfers": transfers,
                "p_total_speed": total_speed,
                "p_active_count": active_count,
            })
            if not isinstance(res, dict) or res.get("error"):
                return res
            with self.lock:
                self._last_hb = time.time()
                self._last_error = None
                self._not_deployed_until = 0.0
            cmds = res.get("commands") if run_commands else None
            if isinstance(cmds, list) and cmds:
                self.mark_hot(HOT_WINDOW_SEC)
                for cmd in cmds:
                    if isinstance(cmd, dict):
                        self._execute_command(cmd)
                # Push fresh snapshot right away so the sender sees the new state immediately
                self.heartbeat(run_commands=False)
            return res
        except Exception as e:
            msg = _friendly_rpc_error(e)
            with self.lock:
                self._last_error = msg
                if "not activated" in msg or (isinstance(e, urllib.error.HTTPError) and e.code == 404):
                    self._not_deployed_until = time.monotonic() + NOT_DEPLOYED_BACKOFF_SEC
            return None

    def overview(self, refresh=True):
        """Return all signed-in devices, their live transfers, and recent sent commands."""
        if not self.account.required:
            return {"enabled": False, "device_key": self.device_key(), "devices": [], "commands": [], "error": None}
        if not self.account.allowed():
            return {"enabled": False, "device_key": self.device_key(), "devices": [], "commands": [], "error": "Sign in to see your devices."}
        self.mark_hot(45.0)
        if refresh:
            try:
                res = self.account.call_rpc("/rest/v1/rpc/remote_overview", {"p_device_key": self.device_key()})
                if isinstance(res, dict) and not res.get("error"):
                    data = {
                        "enabled": True,
                        "device_key": self.device_key(),
                        "devices": res.get("devices") or [],
                        "commands": res.get("commands") or [],
                        "server_time": res.get("server_time"),
                        "error": None,
                    }
                    with self.lock:
                        self._last_overview = data
                        self._last_error = None
                    return data
                if res is None:
                    with self.lock:
                        self._last_error = "Couldn't reach FastDL's remote server. Check your connection or try Refresh."
            except Exception as e:
                err = _friendly_rpc_error(e)
                with self.lock:
                    self._last_error = err
                    base = dict(self._last_overview) if self._last_overview else {
                        "enabled": True, "device_key": self.device_key(), "devices": [], "commands": [],
                    }
                    base["error"] = err
                    return base
        with self.lock:
            if self._last_overview:
                return dict(self._last_overview)
            return {"enabled": True, "device_key": self.device_key(), "devices": [], "commands": [], "error": self._last_error}

    def send_command(self, target_device_key, action, url=None, download_id=None):
        """Queue a remote action for another signed-in device."""
        if not self._enabled():
            raise ValueError("Sign in to FastDL first.")
        target = str(target_device_key or "").strip()
        if len(target) < 16 or len(target) > 64:
            raise ValueError("Choose a target device first.")
        action = str(action or "").strip().lower()
        if action not in ("add", "pause", "resume", "cancel", "pause_all"):
            raise ValueError("Unsupported remote action.")
        clean_url = None
        if action == "add":
            clean_url = sanitize_url(url)
            if not clean_url:
                raise ValueError("Paste a valid http(s) or magnet link.")
        clean_dl = str(download_id or "").strip()[:64] or None
        if action in ("pause", "resume", "cancel") and not clean_dl:
            raise ValueError("Missing download ID.")

        self.mark_hot(45.0)
        try:
            res = self.account.call_rpc("/rest/v1/rpc/remote_send_command", {
                "p_from_device_key": self.device_key(),
                "p_target_device_key": target,
                "p_action": action,
                "p_url": clean_url,
                "p_download_id": clean_dl,
            })
        except Exception as e:
            raise ValueError(_friendly_rpc_error(e)) from e
        if not isinstance(res, dict):
            raise ValueError("Couldn't reach FastDL's remote server. Check your connection and try again.")
        if res.get("error"):
            raise ValueError(str(res["error"]))
        return res

    def loop(self):
        """Background daemon loop: adaptive 5s (active/hot) vs 20s (idle) polling."""
        time.sleep(4)
        while True:
            try:
                now = time.monotonic()
                if now >= self._not_deployed_until and self._enabled():
                    self.heartbeat()
            except Exception:
                pass
            try:
                items = self.get_downloads() if self._enabled() else ()
                busy = any(isinstance(d, dict) and d.get("status") in ("downloading", "connecting", "merging") for d in items)
            except Exception:
                busy = False
            delay = FAST_POLL_SEC if (busy or time.monotonic() < self._hot_until) else IDLE_POLL_SEC
            self._wake.wait(delay)
            self._wake.clear()
