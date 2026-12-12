"""The video quality menu: one entry per resolution (with its size, exact or estimated) plus audio and subtitles.
Pure functions over a yt-dlp result; split out of fastdl.py."""
import re
import threading
import time
import urllib.request


def format_size(f, info):
    """Bytes and whether estimated; bitrate is in decimal kilobits per second."""
    import math
    def positive(value):
        try:
            number = float(value)
            return number if math.isfinite(number) and number > 0 else 0
        except (TypeError, ValueError, OverflowError):
            return 0
    exact = positive(f.get("filesize"))
    if exact:
        return int(exact), False
    approximate = positive(f.get("filesize_approx"))
    if approximate:
        return int(approximate), True
    duration = positive(f.get("duration")) or positive(info.get("duration"))
    rate = positive(f.get("tbr")) or positive(f.get("vbr")) + positive(f.get("abr"))
    if duration and rate and not info.get("is_live") and not f.get("is_live"):
        return int(duration * rate * 1000 / 8), True
    return None, False


_SIZE_CACHE = {}  # url -> (when, bytes)
_SIZE_CACHE_TTL = 300
_SIZE_LOCK = threading.Lock()


def probe_quality_sizes(info):
    """Bounded, parallel range probes for a few direct files lacking size/bitrate (with 5-minute RAM cache)."""
    if info.get("is_live"):
        return
    now = time.monotonic()
    candidates = []
    for f in reversed(info.get("formats") or [info]):
        if f.get("protocol") not in ("http", "https") or not str(f.get("url", "")).startswith(("http://", "https://")) or format_size(f, info)[0]:
            continue
        with _SIZE_LOCK:
            hit = _SIZE_CACHE.get(f["url"])
        if hit and now - hit[0] < _SIZE_CACHE_TTL:
            f["filesize"] = hit[1]
            continue
        candidates.append(f)
        if len(candidates) >= 3:
            break
    if not candidates:
        return
    results, lock = [], threading.Lock()
    def check(f):
        try:
            headers = {**(f.get("http_headers") or info.get("http_headers") or {}), "Range": "bytes=0-0", "Accept-Encoding": "identity"}
            with urllib.request.urlopen(urllib.request.Request(f["url"], headers=headers), timeout=2.5) as response:
                ctype = response.headers.get("Content-Type", "").lower()
                if any(t in ctype for t in ("mpegurl", "dash+xml", "text/html", "application/json")):
                    return  # a playlist or error page's length is not the movie size
                match = re.fullmatch(r"bytes 0-0/(\d+)", response.headers.get("Content-Range", ""), re.I)
                total = match[1] if response.status == 206 and match else response.headers.get("Content-Length") if response.status == 200 else None
                if total and str(total).isdigit() and int(total) > 0:
                    with lock:
                        results.append((f, int(total)))
        except Exception:
            pass  # optional metadata must not prevent listing qualities
    deadline = time.monotonic() + 2.5
    threads = [threading.Thread(target=check, args=(f,), daemon=True) for f in candidates]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    with lock:
        done_at = time.monotonic()
        with _SIZE_LOCK:
            if len(_SIZE_CACHE) > 256:
                for k in [k for k, v in _SIZE_CACHE.items() if done_at - v[0] >= _SIZE_CACHE_TTL]:
                    del _SIZE_CACHE[k]
            for f, total in results:
                f["filesize"] = total
                _SIZE_CACHE[f["url"]] = (done_at, total)


def quality_items(info, probe_sizes=False):
    """One menu entry per resolution of a yt-dlp result (best stream for each, audio matched), plus audio only."""
    items = []
    fs = info.get("formats") or [info]
    if probe_sizes:
        probe_quality_sizes(info)
    size = lambda f: format_size(f, info)[0] or 0
    approximate = lambda f: format_size(f, info)[1]
    audio = [f for f in fs if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best = {}  # height -> best video format: direct file first (our fast engine, known size), mp4 (plays everywhere), bitrate
    for f in fs:
        h = f.get("height")
        if h and f.get("vcodec") not in (None, "none"):
            rank = (f.get("protocol") in ("http", "https"), f.get("ext") == "mp4", f.get("tbr") or 0)
            if h not in best or rank > best[h][0]:
                best[h] = (rank, f)
    for h in sorted(best, reverse=True):
        v = best[h][1]
        if v.get("acodec") in (None, "none") and audio:  # video-only stream: add the matching audio
            want = "m4a" if v["ext"] == "mp4" else "webm"
            a = max(audio, key=lambda f: (f.get("ext") == want, f.get("abr") or 0))
            sel, total = f"{v['format_id']}+{a['format_id']}", size(v) + size(a) if size(v) and size(a) else 0
            estimated = approximate(v) or approximate(a)
            ext = "mp4" if (v["ext"], a["ext"]) == ("mp4", "m4a") else "webm" if v["ext"] == a["ext"] == "webm" else "mkv"
        else:
            sel, total, ext = v["format_id"], size(v), v["ext"]
            estimated = approximate(v)
        items.append({"format": sel, "size": total or None, "size_approx": estimated, "ext": ext,
                      "label": f"{ext.upper()} file, quality {h}p" + (" HD" if h >= 720 else "")})
    # Some sites (including OK.ru) name their variants HD/SD without heights.
    # Preserve those choices instead of collapsing the whole list to "Best".
    for f in reversed(fs):
        if not f.get("height") and f.get("format_id") and f.get("url") and f.get("vcodec") != "none" \
                and (f.get("ext") in ("mp4", "webm", "mkv", "flv", "mov") or f.get("vcodec") not in (None, "none")):
            label = str(f.get("format_note") or f.get("resolution") or f["format_id"])[:80]
            ext = f.get("ext") or "mp4"
            items.append({"format": f["format_id"], "size": size(f) or None, "size_approx": approximate(f), "ext": ext,
                          "label": f"{ext.upper()} file, quality {label.upper()}"})
    if audio:
        a = max(audio, key=lambda f: f.get("abr") or 0)
        items.append({"format": a["format_id"], "size": size(a) or None, "size_approx": approximate(a), "ext": a["ext"],
                      "label": f"{a['ext'].upper()} audio only, {round(a.get('abr') or 0)} kbps"})
    if not items:
        items = [{"format": None, "label": "Best quality", "size": None, "ext": info.get("ext") or "mp4"}]
    return items


def subtitle_items(info):
    """Subtitles for the quality menu (IDM lists them too). Real subtitles per language; if there are none,
    the auto-generated ones in the video's own language. One file each, saved like any other download."""
    subs = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat"}
    auto = False
    if not subs:
        lang = info.get("language") or "en"
        captions = info.get("automatic_captions") or {}
        key = f"{lang}-orig" if f"{lang}-orig" in captions else lang  # the original transcript, listed once
        subs = {lang: captions[key]} if key in captions else {}
        auto = True
    items = []
    for lang, files in list(subs.items())[:6]:
        best = sorted(files, key=lambda f: ("srt", "vtt", "ttml").index(f.get("ext")) if f.get("ext") in ("srt", "vtt", "ttml") else 9)
        if best and str(best[0].get("url", "")).startswith("http"):
            f = best[0]
            items.append({"format": None, "sub_url": f["url"], "size": None, "ext": f"{lang}.{f['ext']}",
                          "label": f"{f['ext'].upper()} file, {lang.upper()} subtitles" + (" (auto)" if auto else "")})
    return items
