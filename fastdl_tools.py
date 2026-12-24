"""FastDL Power Tools (Windows):
1. Playlist & Channel Batch Inspector (yt-dlp --flat-playlist)
2. Built-in Media Converter & Trimmer (bundled ffmpeg)
3. Zip-Slip Safe Archive Extractor (.zip, .7z, .rar, .tar.*)"""
import os
import re
import shutil
import subprocess
import urllib.parse
import zipfile

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PLAYLIST_PRESETS = {
    "best":  {"label": "Best Quality",          "format": None,                                              "audio": False},
    "2160p": {"label": "4K (2160p) MP4",        "format": "bv*[height<=2160]+ba/b[height<=2160]/best",       "audio": False},
    "1080p": {"label": "1080p Full HD MP4",     "format": "bv*[height<=1080]+ba/b[height<=1080]/best",       "audio": False},
    "720p":  {"label": "720p HD MP4",           "format": "bv*[height<=720]+ba/b[height<=720]/best",         "audio": False},
    "480p":  {"label": "480p SD MP4",           "format": "bv*[height<=480]+ba/b[height<=480]/best",         "audio": False},
    "mp3":   {"label": "Audio Only (MP3)",      "format": "ba/best",                                         "audio": True, "convert": "mp3"},
    "m4a":   {"label": "Audio Only (M4A)",      "format": "ba[ext=m4a]/ba/best",                             "audio": True},
}

MEDIA_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".flv", ".ts", ".wmv", ".3gp",
    ".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus", ".wma",
}

ARCHIVE_COMPOUND_EXTS = (".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst")
ARCHIVE_SINGLE_EXTS = (".zip", ".7z", ".rar", ".tar", ".tgz", ".tbz2", ".txz")

_BAD_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_TIME_RE = re.compile(r"^(?:(\d+):)?(?:(\d{1,2}):)?(\d{1,2}(?:\.\d+)?)$")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def sanitize_filename(name, fallback="item", maxlen=160):
    s = _BAD_FILENAME.sub(" ", str(name or "")).strip(" .")
    s = re.sub(r"\s+", " ", s)
    return (s[:maxlen].rstrip(" .") or fallback)


def looks_like_playlist(url):
    """True when a URL is clearly a playlist, channel, or multi-video collection."""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        return False
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    host = (p.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    path = (p.path or "").lower()
    qs = urllib.parse.parse_qs(p.query)
    if host in ("youtube.com", "youtu.be", "music.youtube.com"):
        if "list" in qs and qs["list"][0]:
            return True
        if path.startswith(("/playlist", "/@", "/channel/", "/c/", "/user/")):
            return True
    if host == "soundcloud.com" and "/sets/" in path:
        return True
    if host == "tiktok.com" and path.startswith("/@") and "/video/" not in path:
        return True
    return False


def playlist_item_filename(index, total, title, numbered=True):
    clean_title = sanitize_filename(title, fallback=f"Video {index}")
    if not numbered:
        return clean_title
    width = max(2, len(str(max(1, int(total)))))
    return f"{int(index):0{width}d} - {clean_title}"


def inspect_playlist(url, ytdl_opts=None, limit=200):
    """Fast flat-playlist inspection via yt-dlp. Returns playlist metadata and selectable entries."""
    u = str(url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        raise ValueError("Enter a valid http:// or https:// playlist or channel link.")
    import yt_dlp

    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": max(1, min(500, int(limit or 200))),
        "ignoreerrors": True,
        "skip_download": True,
        "socket_timeout": 20,
    }
    if isinstance(ytdl_opts, dict):
        opts.update(ytdl_opts)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(u, download=False)
    if not info:
        raise ValueError("Could not read that playlist or channel. Check the link or sign-in cookies.")

    raw_entries = info.get("entries")
    if raw_entries is None:
        raw_entries = [info]
    else:
        raw_entries = list(raw_entries)

    entries = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            continue
        vid = str(raw.get("id") or "").strip()
        eurl = str(raw.get("webpage_url") or raw.get("url") or "").strip()
        if eurl and not eurl.lower().startswith(("http://", "https://")):
            ie = str(raw.get("ie_key") or info.get("extractor_key") or "").lower()
            if "youtube" in ie or "youtube" in u.lower():
                eurl = f"https://www.youtube.com/watch?v={eurl}"
            else:
                continue
        if not eurl or not eurl.lower().startswith(("http://", "https://")):
            continue
        title = str(raw.get("title") or "").strip() or f"Video {len(entries) + 1}"
        if title in ("[Private video]", "[Deleted video]"):
            continue
        dur = raw.get("duration")
        entries.append({
            "index": len(entries) + 1,
            "id": vid or str(len(entries) + 1),
            "title": title[:200],
            "url": eurl[:2048],
            "duration": int(dur) if isinstance(dur, (int, float)) and dur > 0 else None,
        })
        if len(entries) >= 500:
            break

    if not entries:
        raise ValueError("No downloadable videos found in this playlist or channel.")

    pl_title = sanitize_filename(info.get("title") or info.get("uploader") or "Playlist", fallback="Playlist", maxlen=100)
    return {
        "title": pl_title,
        "uploader": str(info.get("uploader") or info.get("channel") or "")[:120],
        "url": u,
        "count": len(entries),
        "entries": entries,
    }


# ---- Media Converter & Trimmer (ffmpeg) ----

def is_media_file(path):
    return os.path.splitext(str(path or ""))[1].lower() in MEDIA_EXTS


def parse_timecode(value):
    """Parse SS, MM:SS, or HH:MM:SS(.ms) into seconds (float), or None if blank."""
    s = str(value or "").strip()
    if not s:
        return None
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError(f"Invalid time '{s}'. Use mm:ss or hh:mm:ss (e.g. 01:30).")
    g1, g2, g3 = m.groups()
    if g1 is not None and g2 is not None:
        sec = int(g1) * 3600 + int(g2) * 60 + float(g3)
    elif g1 is not None:
        sec = int(g1) * 60 + float(g3)
    else:
        sec = float(g3)
    if sec < 0:
        raise ValueError("Time must be 0 or greater.")
    return sec


def format_timecode(sec):
    if sec is None or sec < 0:
        return ""
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def probe_media(path, ffmpeg_path):
    """Probe a local media file's size and duration using ffmpeg (no ffprobe dependency required)."""
    if not path or not os.path.isfile(path):
        raise ValueError("File not found on disk.")
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        raise ValueError("ffmpeg is not installed yet.")
    r = subprocess.run(
        [ffmpeg_path, "-hide_banner", "-i", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=15, creationflags=CREATE_NO_WINDOW,
    )
    dur = None
    m = _DURATION_RE.search(r.stderr or "")
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return {
        "name": os.path.basename(path),
        "folder": os.path.dirname(path),
        "size": os.path.getsize(path),
        "ext": os.path.splitext(path)[1].lstrip(".").upper() or "FILE",
        "duration": round(dur, 1) if dur is not None else None,
        "duration_text": format_timecode(dur) if dur is not None else "",
    }


def unique_output_path(src_path, suffix, new_ext):
    """Build a non-destructive output file path next to src_path without overwriting existing files."""
    folder = os.path.dirname(src_path) or "."
    stem = os.path.splitext(os.path.basename(src_path))[0]
    ext = "." + new_ext.lstrip(".").lower()
    base = f"{stem}{suffix}"
    candidate = os.path.join(folder, base + ext)
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return candidate


def build_ffmpeg_args(ffmpeg_path, src, dst, preset, start=None, end=None, bitrate="320k", fast_copy=True):
    """Construct safe ffmpeg command-line arguments for mp3, m4a, mp4, or trim."""
    start_s = parse_timecode(start)
    end_s = parse_timecode(end)
    if start_s is not None and end_s is not None and end_s <= start_s:
        raise ValueError("End time must be after Start time.")

    preset = str(preset or "mp3").lower()
    if preset not in ("mp3", "m4a", "mp4", "trim"):
        raise ValueError("Preset must be mp3, m4a, mp4, or trim.")
    if bitrate not in ("128k", "192k", "256k", "320k"):
        bitrate = "320k"

    cmd = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error"]
    if start_s is not None:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", src]
    if end_s is not None:
        dur = end_s - (start_s or 0.0)
        cmd += ["-t", f"{dur:.3f}"]

    if preset == "mp3":
        cmd += ["-vn", "-c:a", "libmp3lame", "-b:a", bitrate]
    elif preset == "m4a":
        cmd += ["-vn", "-c:a", "aac", "-b:a", bitrate]
    elif preset == "mp4":
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    elif preset == "trim":
        if fast_copy:
            cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "aac", "-b:a", "192k"]
    cmd.append(dst)
    return cmd


def convert_media(src, ffmpeg_path, preset="mp3", start=None, end=None, bitrate="320k", fast_copy=True):
    """Run ffmpeg conversion/trimming locally and return output path + size."""
    if not src or not os.path.isfile(src):
        raise ValueError("Source file not found on disk.")
    if not ffmpeg_path or not os.path.isfile(ffmpeg_path):
        raise ValueError("ffmpeg is not available. Install tools from Settings or restart FastDL.")

    start_s = parse_timecode(start)
    end_s = parse_timecode(end)
    preset = str(preset or "mp3").lower()
    src_ext = os.path.splitext(src)[1].lstrip(".").lower() or "mp4"
    out_ext = src_ext if preset == "trim" else preset

    trimmed = start_s is not None or end_s is not None
    if trimmed:
        s_lbl = format_timecode(start_s or 0.0).replace(":", "-")
        e_lbl = format_timecode(end_s).replace(":", "-") if end_s is not None else "end"
        suffix = f" ({s_lbl}_{e_lbl})"
    elif preset == "trim":
        suffix = " (clip)"
    elif out_ext == src_ext:
        suffix = " (converted)"
    else:
        suffix = ""

    dst = unique_output_path(src, suffix, out_ext)
    cmd = build_ffmpeg_args(ffmpeg_path, src, dst, preset, start, end, bitrate, fast_copy)
    r = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=1800, creationflags=CREATE_NO_WINDOW,
    )
    if r.returncode != 0 or not os.path.isfile(dst):
        try:
            if os.path.exists(dst):
                os.remove(dst)
        except OSError:
            pass
        err = (r.stderr or "").strip().splitlines()
        raise IOError("Conversion failed: " + (err[-1] if err else f"ffmpeg exited {r.returncode}"))
    return {
        "output": dst,
        "name": os.path.basename(dst),
        "folder": os.path.dirname(dst),
        "size": os.path.getsize(dst),
    }


# ---- Zip-Slip Safe Archive Extractor ----

def is_archive(path):
    low = os.path.basename(str(path or "")).lower()
    return any(low.endswith(ext) for ext in ARCHIVE_COMPOUND_EXTS) or any(low.endswith(ext) for ext in ARCHIVE_SINGLE_EXTS)


def archive_stem(path):
    name = os.path.basename(str(path or ""))
    low = name.lower()
    for ext in ARCHIVE_COMPOUND_EXTS:
        if low.endswith(ext):
            return sanitize_filename(name[:-len(ext)], fallback="Extracted")
    return sanitize_filename(os.path.splitext(name)[0], fallback="Extracted")


def safe_member_path(dest_root, member_name):
    """Validate an archive member path against Zip-Slip directory traversal & absolute paths."""
    norm = str(member_name or "").replace("\\", "/")
    if not norm or norm.startswith("/") or re.match(r"^[a-zA-Z]:", norm):
        raise ValueError(f"Blocked unsafe archive path: {member_name}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Blocked directory traversal in archive: {member_name}")
    root_abs = os.path.abspath(dest_root)
    target = os.path.abspath(os.path.join(root_abs, *parts))
    if os.path.commonpath([root_abs, target]) != root_abs:
        raise ValueError(f"Blocked path escaping destination: {member_name}")
    return target


def _find_7z():
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        if base:
            p = os.path.join(base, "7-Zip", "7z.exe")
            if os.path.isfile(p):
                return p
    return shutil.which("7z") or shutil.which("7za")


def _fresh_folder(path):
    """Makes `path`, or `path (1)`, `path (2)` ... when it exists: the archive's name is the website's to choose, and
    "Programs.zip" must not overwrite files in the user's Downloads\\Programs."""
    for n in range(10000):
        p = f"{path} ({n})" if n else path
        try:
            os.makedirs(p)
            return p
        except FileExistsError:
            pass
    raise IOError("no free folder name")


def extract_archive(archive_path, password=None, delete_after=False):
    """Safely extract .zip, .7z, .rar, or .tar.* into a new subfolder with Zip-Slip protection. Nothing stays behind
    when it fails (a wrong password, a broken archive)."""
    if not archive_path or not os.path.isfile(archive_path):
        raise ValueError("Archive file not found on disk.")
    if not is_archive(archive_path):
        raise ValueError("Unsupported archive format.")

    target_dir = _fresh_folder(os.path.join(os.path.dirname(os.path.abspath(archive_path)), archive_stem(archive_path)))
    try:
        return _extract_into(target_dir, archive_path, password, delete_after)
    except BaseException:
        shutil.rmtree(target_dir, ignore_errors=True)  # made just above: only this archive's files are in it
        raise


def _extract_into(target_dir, archive_path, password, delete_after):
    low = archive_path.lower()
    pwd = str(password or "")
    files_extracted = 0

    if low.endswith(".zip"):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                for info in infos:
                    if info.is_dir():
                        continue
                    # Reject symlinks inside ZIP (Unix mode 0120000)
                    if (info.external_attr >> 16) & 0o170000 == 0o120000:
                        continue
                    out_path = safe_member_path(target_dir, info.filename)
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    with zf.open(info, "r", pwd=pwd.encode("utf-8") if pwd else None) as src_f, open(out_path, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    files_extracted += 1
        except RuntimeError as e:
            msg = str(e).lower()
            if "password" in msg or "encrypted" in msg:
                raise ValueError("This archive is password-protected. Enter the password and try again.") from e
            raise IOError(f"Could not extract ZIP: {e}") from e
        except zipfile.BadZipFile as e:
            raise IOError("Archive is corrupted or incomplete.") from e
    else:
        seven_z = _find_7z()
        tar_exe = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", "tar.exe")
        tar_exe = tar_exe if os.path.isfile(tar_exe) else shutil.which("tar")
        if pwd and seven_z:
            # Inspect paths first with 7z l -slt
            lst = subprocess.run([seven_z, "l", "-slt", f"-p{pwd}", archive_path],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=60, creationflags=CREATE_NO_WINDOW)
            if lst.returncode != 0:
                raise ValueError("Could not open archive (wrong password or unsupported format).")
            for line in (lst.stdout or "").splitlines():
                if line.startswith("Path = "):
                    p = line[7:].strip()
                    if os.path.abspath(p) != os.path.abspath(archive_path):
                        safe_member_path(target_dir, p)
            r = subprocess.run([seven_z, "x", "-y", f"-p{pwd}", f"-o{target_dir}", archive_path],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=600, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                raise IOError("Extraction failed: " + ((r.stderr or r.stdout or "").strip()[-200:]))
        elif tar_exe:
            if pwd:
                raise ValueError("Password-protected .7z/.rar archives require 7-Zip installed on Windows.")
            # Pre-inspect every member path for Zip-Slip before extracting a single byte
            lst = subprocess.run([tar_exe, "-tf", archive_path],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=60, creationflags=CREATE_NO_WINDOW)
            if lst.returncode != 0:
                raise IOError("Could not read archive (it may be encrypted or unsupported): " + (lst.stderr or "").strip()[-160:])
            for line in (lst.stdout or "").splitlines():
                member = line.strip()
                if member and not member.endswith("/"):
                    safe_member_path(target_dir, member)
            r = subprocess.run([tar_exe, "-xf", archive_path, "-C", target_dir],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=600, creationflags=CREATE_NO_WINDOW)
            if r.returncode != 0:
                raise IOError("Extraction failed: " + (r.stderr or "").strip()[-200:])
        else:
            raise IOError("No extractor (tar / 7-Zip) available for this archive type.")

        for _, _, fnames in os.walk(target_dir):
            files_extracted += len(fnames)

    deleted = False
    if delete_after and files_extracted > 0:
        try:
            os.remove(archive_path)
            deleted = True
        except OSError:
            pass

    return {
        "folder": target_dir,
        "files": files_extracted,
        "archive_deleted": deleted,
    }
