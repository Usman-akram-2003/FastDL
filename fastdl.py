"""FastDL - fast multi-connection downloader.

python fastdl.py               -> starts the app at http://127.0.0.1:9614
python fastdl.py URL [folder]  -> download from the command line
"""
import base64, contextlib, copy, datetime, functools, glob, hashlib, hmac, html.parser, http.client, io, ipaddress, json, os, queue, re, secrets, shutil, socket, subprocess, sys, threading, time, types
import urllib.error, urllib.parse, urllib.request, uuid, webbrowser
from email.message import Message

FROZEN = getattr(sys, "frozen", False)  # running as FastDL.exe (PyInstaller)

# Windows' own programs by full path: a powershell.exe planted in some folder must never run instead
SYSTEM32 = os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32")
POWERSHELL = os.path.join(SYSTEM32, "WindowsPowerShell", "v1.0", "powershell.exe")

# Check HTTPS certificates the way Windows (and so Chrome and IDM) does. Python's own check fails on servers
# that send an incomplete certificate chain ("unable to get local issuer certificate", seen on okcdn.ru);
# Windows fetches the missing piece. Expired or fake certificates are still refused.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass


_TOOL_LOCK = threading.Lock()
_TOOL_CACHE = {}  # (name, tools_dir, path_env, localappdata) -> (when, path_or_None)
_TOOL_MISS_TTL = 60.0


def clear_tool_cache(name=None):
    with _TOOL_LOCK:
        if name is None:
            _TOOL_CACHE.clear()
        else:
            for k in [k for k in _TOOL_CACHE if k[0] == name]:
                _TOOL_CACHE.pop(k, None)


def find_tool(name):
    """aria2c / ffmpeg / deno: PATH first, then straight in winget's folders, so it doesn't matter what
    PATH (or process protections) the program that started FastDL handed down."""
    path_env = os.environ.get("PATH", "")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    key = (name, TOOLS_DIR, path_env, local)
    now = time.monotonic()
    with _TOOL_LOCK:
        hit = _TOOL_CACHE.get(key)
        if hit is not None:
            ts, cached = hit
            if cached:
                if os.path.isfile(cached):
                    return cached
            elif now - ts < _TOOL_MISS_TTL:
                own = os.path.join(TOOLS_DIR, name + ".exe")
                if os.path.isfile(own):
                    _TOOL_CACHE[key] = (now, own)
                    return own
                return None

    result = None
    found = shutil.which(name)
    if found and os.path.isfile(found):  # a winget link whose package was removed or moved is no tool at all
        result = found
    else:
        own = os.path.join(TOOLS_DIR, name + ".exe")  # downloaded by fetch_tool: PCs without winget
        if os.path.isfile(own):
            result = own
        else:
            # the real files first: WinGet\Links holds symlinks, and a FastDL started by its installer inherited a
            # Windows 11 "untrusted mount point" guard that refuses to follow them (WinError 448)
            for pattern in (os.path.join(local, "Microsoft", "WinGet", "Packages", "*", "**", name + ".exe"),
                            os.path.join(local, "Microsoft", "WinGet", "Links", name + ".exe")):
                hits = [h for h in glob.glob(pattern, recursive=True) if os.path.isfile(h)]
                if hits:
                    result = sorted(hits)[-1]
                    break
    with _TOOL_LOCK:
        _TOOL_CACHE[key] = (time.monotonic(), result)
    return result

# aria2c, ffmpeg and deno come from winget, which puts them in WinGet\Links. A FastDL started by its
# installer (after an update) didn't always get that folder in PATH: torrents failed "aria2c not found".
_links_dir = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links")
if os.path.isdir(_links_dir) and _links_dir.lower() not in os.environ.get("PATH", "").lower():
    os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + _links_dir
# FASTDL_HOME / FASTDL_PORT: a separate test copy that can't touch the real list, settings or port
HOME = os.environ.get("FASTDL_HOME") or os.path.join(os.path.expanduser("~"), ".fastdl")
PYLIB = os.path.join(os.path.expanduser("~"), ".fastdl", "pylib")  # newer yt-dlp from update_deps.py
TOOLS_DIR = os.path.join(HOME, "tools")  # aria2c / ffmpeg / deno downloaded by FastDL itself (no winget needed)
if os.path.isdir(TOOLS_DIR) and TOOLS_DIR.lower() not in os.environ.get("PATH", "").lower():
    os.environ["PATH"] = TOOLS_DIR + os.pathsep + os.environ.get("PATH", "")


def newer_video_overlay(directory):
    """An old downloaded helper must never downgrade a newer bundled extractor."""
    import ast
    from importlib.metadata import PackageNotFoundError, version
    try:
        bundled = version("yt-dlp")
        # Read its literal version without importing/executing any overlay code.
        with open(os.path.join(directory, "yt_dlp", "version.py"), encoding="utf-8-sig") as f:
            tree = ast.parse(f.read())
        external = next(ast.literal_eval(node.value) for node in tree.body
                        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets))
        def parts(value):
            return tuple(map(int, value.split("."))) if isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)+", value) else None
        own, candidate = parts(bundled), parts(external)
        return bool(own and candidate and candidate > own)
    except (OSError, PackageNotFoundError, ValueError, SyntaxError, StopIteration, TypeError):
        return False  # missing, incomplete, or unverifiable: use the bundled copy


_overlay_tops = set()  # packages loaded from pylib instead of the copies frozen into FastDL.exe


class _PylibFirst:
    """YouTube breaks old yt-dlp versions, so the newer copy must win over the one frozen into the .exe.
    A plain sys.path entry isn't enough: PyInstaller's importer still serves its frozen copies first,
    mixing two versions (that broke every YouTube lookup: "Error -3 while decompressing data").
    So every package that lives in pylib is loaded from pylib, whole."""
    @staticmethod
    def find_spec(name, path=None, target=None):
        if name.split(".")[0] in _overlay_tops:
            import importlib.machinery
            return importlib.machinery.PathFinder.find_spec(name, path if "." in name else [PYLIB])
        return None


def use_pylib_overlay():
    """Load the pylib copies when they are newer than FastDL.exe's (also called after a staged update is installed)."""
    if FROZEN and os.path.isdir(os.path.join(PYLIB, "yt_dlp")) and newer_video_overlay(PYLIB):
        _overlay_tops.clear()
        _overlay_tops.update(n.split(".")[0] for n in os.listdir(PYLIB)
                             if not n.endswith((".dist-info", "__pycache__")) and n not in ("bin", "share") and not n.startswith("."))
        if _PylibFirst not in sys.meta_path:
            sys.meta_path.insert(0, _PylibFirst)


use_pylib_overlay()
if FROZEN:
    if sys.stdout is None:  # windowed .exe has no console, but print() and yt-dlp need somewhere to write
        os.makedirs(HOME, exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(HOME, "fastdl.log"), "a", encoding="utf-8", buffering=1)

PORT = int(os.environ.get("FASTDL_PORT") or 9614)
TOKEN_FILE = os.path.join(HOME, "api-token")


def load_token():
    """The key every API request must carry (header X-FastDL). It sits in the user's own profile folder, so other
    Windows users and web pages can't read it; only this user's FastDL windows and the extension (through FastDL's
    native launcher) get it. Kept across restarts so the extension doesn't have to ask again."""
    try:
        with open(TOKEN_FILE, encoding="ascii") as f:
            token = f.read().strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{32,}", token):
            return token
    except (OSError, UnicodeDecodeError):
        pass
    token = secrets.token_urlsafe(32)
    try:
        os.makedirs(HOME, exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="ascii") as f:
            f.write(token)
    except OSError:
        pass  # the key then lives until FastDL closes; the extension just asks again next time
    return token


TOKEN = load_token()


def server_proof(nonce):
    """What only a FastDL with this user's key can answer to a random number. Another Windows user's program can take
    FastDL's port while FastDL is closed; so whoever is about to send the key (or cookies) asks for this first."""
    return hmac.new(TOKEN.encode(), b"fastdl-server:" + nonce.encode(), hashlib.sha256).hexdigest()


def fastdl_answers():
    """Is the program on FastDL's port this user's FastDL?"""
    nonce = secrets.token_urlsafe(24)
    try:
        with DIRECT.open(f"http://127.0.0.1:{PORT}/api/hello?n={nonce}", timeout=5) as r:
            return hmac.compare_digest(r.read(200).decode("ascii", "replace").encode(), json.dumps({"proof": server_proof(nonce)}).encode())
    except (OSError, http.client.HTTPException):
        return False


MAX_BODY = 32 * 1024 * 1024  # a 20 MB .torrent as base64 is the biggest legitimate request


def app_url(query=""):
    """Address of FastDL's own page. The key rides in the #fragment: browsers never send that to the server."""
    return f"http://127.0.0.1:{PORT}/{query}#t={TOKEN}"


APP_VERSION = "1.19"  # bump for every release: build.py stamps it into the installer and latest.json
# where latest.json is published (Options can override): always the newest GitHub release
UPDATE_URL = "https://github.com/Usman-akram-2003/FastDL/releases/latest/download/latest.json"
CONNS = 8             # max connections per file (IDM's default; some servers ban more)
MULTILINK = True      # spread connections over every internet link (Wi-Fi + Ethernet + phone tethering)
MAX_ACTIVE = 3        # files downloading at the same time
MIN_SPLIT = 1 << 20   # the first split never makes pieces below 1 MB
TAIL_SPLIT = 1 << 18  # the last pieces may be split down to 256 KB: no one slow connection holds up the final percent
CHUNK = 1 << 16       # 64 KB reads: finer progress and speed readings, still cheap
READ_MAX = 1 << 20     # a fast connection reads up to this much at once (about 0.1 s of its data): far fewer Python-level reads
FLUSH_BYTES = 1 << 20  # a connection hands its data to the file in batches of this size (one lock + one write, not one per 64 KB) ...
FLUSH_SECS = 0.2       # ... or at least this often, so progress and the speed reading stay live on a slow line
DEFAULT_FOLDER = os.path.join(os.path.expanduser("~"), "Downloads")
UA = {"User-Agent": "Mozilla/5.0 FastDL"}

_real_create_connection = socket.create_connection


def _tune_socket(s):
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)  # 1 MB receive window for high-BDP fiber/5G links
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return s


def _preallocate_part(path, size):
    """Allocate a .fdpart file of [size] bytes. On Windows NTFS, plain f.truncate(size) synchronously zero-fills the
    file (~2 s per GB before the first byte arrives). Marking the file sparse + SetEndOfFile takes ~1 ms while still
    verifying free disk space up front; non-NTFS drives and non-Windows platforms fall back to f.truncate(size)."""
    if size > 0:
        try:
            if shutil.disk_usage(os.path.dirname(os.path.abspath(path)) or ".").free < size:
                raise OSError(f"Not enough free disk space ({size // (1 << 20)} MB needed)")
        except OSError as e:
            if "disk space" in str(e):
                raise
    with open(path, "wb") as f:
        if os.name == "nt" and size >= MIN_SPLIT:
            try:
                import ctypes, msvcrt
                from ctypes import wintypes
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                                ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
                k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
                k32.SetEndOfFile.argtypes = [wintypes.HANDLE]
                h = msvcrt.get_osfhandle(f.fileno())
                flag, out_n = ctypes.c_ubyte(1), wintypes.DWORD(0)
                if (k32.DeviceIoControl(h, 0x000900C4, ctypes.byref(flag), 1, None, 0, ctypes.byref(out_n), None)
                        and k32.SetFilePointerEx(h, size, None, 0) and k32.SetEndOfFile(h)):
                    return
            except Exception:
                pass
        f.truncate(size)


DNS_FALLBACK = True   # Options: ask a public DNS over HTTPS when Windows' DNS fails or is slow
DOH_SERVERS = ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve")  # by address: needs no DNS itself
DNS_SLOW = 1.5        # seconds Windows' DNS may take before a public one is asked too
DNS_KEEP = 120        # seconds an answer is remembered: a download opens dozens of connections to one host
_dns_cache = {}       # host -> (valid until, [(family, ip), ...])


def _is_ip(host):
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def doh_lookup(host):
    """[(family, ip)] for host from a public DNS over HTTPS (JSON API). Only asked when Windows' own DNS failed or is
    slow, and it only ever sees the host name."""
    for server in DOH_SERVERS:
        for qtype, family in ((1, socket.AF_INET), (28, socket.AF_INET6)):
            try:
                req = urllib.request.Request(f"{server}?name={urllib.parse.quote(host)}&type={qtype}", headers={"Accept": "application/dns-json"})
                with urllib.request.urlopen(req, timeout=3) as r:
                    answer = json.load(r).get("Answer") or []
                found = [(family, a["data"]) for a in answer if a.get("type") == qtype and _is_ip(a.get("data", ""))]
                if found:
                    return found
            except Exception:
                continue
    return []


def resolve(host, port):
    """socket.getaddrinfo(host, port, 0, SOCK_STREAM) with two additions: answers are remembered for DNS_KEEP seconds,
    and if Windows' DNS fails or takes over DNS_SLOW seconds, a public DNS over HTTPS answers too (first answer wins)."""
    if _is_ip(host):
        return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    hit = _dns_cache.get(host)
    ips = hit[1] if hit and hit[0] > time.monotonic() else None
    if ips is None:
        results = queue.Queue()

        def system():
            try:
                results.put(("system", [(i[0], i[4][0]) for i in socket.getaddrinfo(host, 0, 0, socket.SOCK_STREAM)]))
            except OSError as e:
                results.put(("system", e))

        def public():
            found = doh_lookup(host)
            results.put(("public", found or socket.gaierror(socket.EAI_NONAME, "no public DNS answer")))

        threading.Thread(target=system, daemon=True).start()
        asked, waiting, error = not DNS_FALLBACK, 1, None
        while waiting:
            try:
                who, got = results.get(timeout=None if asked else DNS_SLOW)
            except queue.Empty:  # Windows' DNS is slow: ask a public one as well and take whoever answers first
                threading.Thread(target=public, daemon=True).start()
                asked, waiting = True, waiting + 1
                continue
            waiting -= 1
            if isinstance(got, Exception):
                error = error or got
                if not asked:  # it failed outright: no reason to wait
                    threading.Thread(target=public, daemon=True).start()
                    asked, waiting = True, waiting + 1
                continue
            ips = got
            break
        if ips is None:
            raise error
        _dns_cache[host] = (time.monotonic() + DNS_KEEP, ips)
    return [(f, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port) if f == socket.AF_INET else (ip, port, 0, 0)) for f, ip in ips]


def fast_connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **kw):
    """socket.create_connection that doesn't sit for minutes on a dead address. A site usually has several (IPv6 and
    IPv4, or a few servers) and the standard function tries them one after another, each for the whole timeout: one dead
    IPv6 address and a download "looks for the server" for a minute or more. Here the next address starts after 0.25 s
    (at once when one fails) and the first to connect wins ("Happy Eyeballs", RFC 8305)."""
    host, port = address
    try:
        infos = resolve(host, port)
    except socket.gaierror:
        return _tune_socket(_real_create_connection(address, timeout, source_address, **kw))  # the same error as ever
    if source_address:  # bound to one internet link: only addresses of its family can work
        v6 = ":" in source_address[0]
        infos = [i for i in infos if (i[0] == socket.AF_INET6) == v6]
    if len(infos) <= 1:  # by address: the name may only be known to the public DNS
        return _tune_socket(_real_create_connection(infos[0][4][:2] if infos else address, timeout, source_address, **kw))
    families = {}
    for i in infos:
        families.setdefault(i[0], []).append(i)
    lists, order = list(families.values()), []
    while any(lists):  # alternate IPv6 / IPv4, the first family the system offers going first
        order += [group.pop(0) for group in lists if group]
    default = timeout is socket._GLOBAL_DEFAULT_TIMEOUT or timeout is None
    per_try = 10 if default else min(timeout, 10)
    results, done = queue.Queue(), threading.Event()

    def attempt(info):
        fam, typ, proto, _, addr = info
        s = socket.socket(fam, typ, proto)
        try:
            s.settimeout(per_try)
            if source_address:
                s.bind(source_address)
            s.connect(addr)
            if done.is_set():  # lost the race
                s.close()
            else:
                results.put(s)
        except OSError as e:
            s.close()
            results.put(e)

    started, pending, last, error = 0, 0, 0.0, None
    while True:
        if started < len(order) and (pending == 0 or time.time() - last >= 0.25):
            threading.Thread(target=attempt, args=(order[started],), daemon=True).start()
            started, pending, last = started + 1, pending + 1, time.time()
        try:
            got = results.get(timeout=0.05)
        except queue.Empty:
            continue
        pending -= 1
        if isinstance(got, socket.socket):
            done.set()
            got.settimeout(socket.getdefaulttimeout() if default else timeout)
            return _tune_socket(got)
        error = got
        if started == len(order) and pending == 0:
            raise error


socket.create_connection = fast_connect  # http.client (so urllib), and everything else in this process


RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_CLEAN_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def folder_error(folder):
    """Why this can't be a download folder, or None. A \\\\server\\share folder is refused: opening it makes Windows
    send the user's login hash to that server. A mapped drive letter (Z:\\Downloads) is fine."""
    if not os.path.isabs(folder):
        return "The download folder must be a full path, like C:\\Downloads"
    if re.match(r"[\\/]{2}", folder) and not re.match(r"[\\/]{2}[?.][\\/][A-Za-z]:", folder):
        return "Network folders (\\\\server\\share) aren't allowed: map the share to a drive letter first, like Z:\\Downloads"
    return None


def clean(name):
    """Safe Windows filename."""
    name = _CLEAN_RE.sub("_", name or "").strip(". ")[:150]
    if name.split(".")[0].rstrip().upper() in RESERVED:  # "nul.zip" would be written to the NUL device and vanish
        name = "_" + name
    return name


def probe(url, headers):
    """Return (final_url, filename, size or None, supports_ranges). One retry for what is usually a hiccup (a dropped
    connection, a 5xx). Not for a timeout: a server that doesn't answer in 15 s won't in another 15, and the user
    deserves the error now."""
    for attempt in (0, 1):
        try:
            return _probe(url, headers)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt:
                raise
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            if attempt or isinstance(getattr(e, "reason", e), (TimeoutError, socket.timeout)):
                raise
        time.sleep(1)


class Probe(tuple):
    """probe()'s answer, (final_url, name, size, ranged), plus .validator: which version of the file the server has."""
    validator = ""


def validator_of(headers):
    """A strong ETag, else Last-Modified. A resumed download whose validator changed is a different file that
    happens to be the same length, so it starts over instead of mixing two versions. (Servers behind a CDN can
    disagree about ETags; then the cost is a restart, never a corrupt file.)"""
    etag = headers.get("ETag", "").strip()
    return etag if etag and not etag.startswith("W/") else headers.get("Last-Modified", "").strip()


def _probe(url, headers):
    req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-0"})
    try:
        r = urllib.request.urlopen(req, timeout=15)
    except urllib.error.HTTPError as e:
        if e.code != 416:
            raise
        # "range not satisfiable" for byte 0: the file is empty. Ask plainly: 0 bytes, nothing to split.
        r = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15)
    with r:
        final = r.geturl()
        m = Message()
        m["content-disposition"] = r.headers.get("Content-Disposition", "")
        name = m.get_filename() or os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(final).path))
        name = clean(name) or "download"
        found = None
        if r.status == 206:
            total = r.headers.get("Content-Range", "").split("/")[-1]
            if total.isdigit():
                found = Probe((final, name, int(total), True))
        if found is None:
            size = r.headers.get("Content-Length")
            found = Probe((final, name, int(size) if size and r.status == 200 else None, False))
        found.validator = validator_of(r.headers)
        return found


_links = (0.0, [])


def links():
    """Local IPs that really reach the internet: one per Wi-Fi / Ethernet / phone link. Cached 30 s.
    Virtual adapters (VMware, Hyper-V) fail the check because they have no route out."""
    global _links
    if time.time() - _links[0] < 30:
        return _links[1]
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_UNSPEC, socket.SOCK_STREAM):
            ip = info[4][0].split("%")[0]
            if ip.startswith(("127.", "169.254.", "::1", "fe80:")):
                continue
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    ok = []

    def check(ip):
        try:
            target = ("2606:4700:4700::1111", 443) if ":" in ip else ("1.1.1.1", 443)
            with socket.create_connection(target, timeout=2, source_address=(ip, 0)):
                ok.append(ip)
        except OSError:
            pass

    threads = [threading.Thread(target=check, args=(ip,)) for ip in ips]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _links = (time.time(), sorted(ok, key=ips.index))
    return _links[1]


def lan(url):
    """Server on this PC or the local network (NAS, router): only one link can reach it."""
    try:
        host = urllib.parse.urlparse(url).hostname
        return ipaddress.ip_address(socket.getaddrinfo(host, None)[0][4][0].split("%")[0]).is_private
    except (OSError, ValueError, TypeError):
        return False


_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
_proxy_env0 = {k: os.environ.get(k) for k in _PROXY_ENV}  # what Windows / the user had set before FastDL


def proxy_ok(p):
    """Options > Proxy: "" (Windows' proxy settings), "none", or http(s)://[user:pass@]host:port."""
    return p in ("", "none") or bool(re.fullmatch(r"https?://([^\s/@]+@)?[^\s/@:]+:\d{1,5}/?", p))


def set_proxy(p):
    """Through the environment, which every part reads: our engine (urllib), yt-dlp, and aria2 when it starts.
    "" = Windows' own proxy settings (what browsers use), "none" = always connect directly."""
    for k, v in _proxy_env0.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    if p == "none":
        os.environ["NO_PROXY"] = "*"
    elif p:
        os.environ.update(HTTP_PROXY=p, HTTPS_PROXY=p, NO_PROXY="localhost,127.0.0.1")
    opener.cache_clear()  # openers made earlier keep the old proxy
    use_safe_opener()     # ... and so does urlopen's: a proxy changed in Options applied only after a restart


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """The browser's cookies are for the site the download came from. Followed to another site (a CDN, a file host's
    storage servers), they stay behind: urllib would send them along, to a third party."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not may_get_cookies(req.full_url, newurl):
            for h in ("Cookie", "Authorization"):
                new.headers.pop(h, None)
                new.unredirected_hdrs.pop(h, None)
        return new


def use_safe_opener():
    """urllib.request.urlopen (probe, updates ...) goes through _SafeRedirect. Called again by set_proxy: the
    default opener reads the proxy settings once, when it is built."""
    urllib.request.install_opener(urllib.request.build_opener(_SafeRedirect))


use_safe_opener()


@functools.lru_cache(maxsize=None)
def opener(ip):
    """urllib opener whose sockets leave through the link that owns `ip` (None = Windows' default route)."""
    if not ip:
        return urllib.request.build_opener(_SafeRedirect)
    bind = {"source_address": (ip, 0)}

    class Http(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(functools.partial(http.client.HTTPConnection, **bind), req)

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(functools.partial(http.client.HTTPSConnection, **bind), req, context=self._context)

    return urllib.request.build_opener(Http, Https, _SafeRedirect)


def pick_dest(folder, name, url):
    """A free filename in folder, or the half-finished one for this same url (resume)."""
    base, ext = os.path.splitext(name)
    for n in range(10000):
        dest = os.path.join(folder, f"{base} ({n}){ext}" if n else name)
        meta = dest + ".fdl"
        if os.path.exists(meta):
            try:
                with open(meta) as f:
                    if json.load(f)["url"] == url:
                        return dest
            except (OSError, ValueError, KeyError):
                pass
        elif not os.path.exists(dest) and not os.path.exists(dest + ".fdpart"):
            return dest
    raise IOError("no free filename")


def mark_from_internet(path, url=""):
    """Windows' "this came from the internet" mark, as browsers set it: SmartScreen and Office's Protected View go by it.
    For a folder: every file in it. Only the site is noted, never the whole link (it can hold a personal key).
    A disk that can't keep the mark (FAT, some network drives) leaves the file as it is."""
    if os.name != "nt" or not path:
        return
    p = urllib.parse.urlsplit(url)
    host = f"HostUrl={p.scheme}://{p.hostname}/\r\n" if p.scheme in ("http", "https") and p.hostname else ""
    for f in [os.path.join(r, n) for r, _, names in os.walk(path) for n in names] if os.path.isdir(path) else [path]:
        try:
            if not os.path.isfile(f):  # opening the mark would create an empty file (the antivirus just took this one)
                continue
            with open(f + ":Zone.Identifier", "w", encoding="utf-8", newline="") as s:
                s.write("[ZoneTransfer]\r\nZoneId=3\r\n" + host)
        except OSError:
            pass


HTTP_ERRORS = {
    401: "The site wants you to sign in (401).",
    403: "The server refused access (403). The link may have expired: get a fresh one from the page.",
    404: "Not found on the server (404): the link is broken or the file was removed.",
    410: "The file was removed from the server (410).",
    416: "The server can't continue this file (416): delete it and download again.",
    429: "The site says too many requests (429): wait a while, then press Start.",
}


def site_says(e):
    """The site's own words for refusing, when it gives them as JSON ({"value": "max_concurrent_downloads", "message":
    "You have reached ..."}): (all of it, the sentence to show)."""
    if not isinstance(e, urllib.error.HTTPError):
        return "", ""
    if not hasattr(e, "said"):
        try:
            d = json.loads(e.read(4096))
            parts = [str(d[k]) for k in ("value", "code", "error", "message") if isinstance(d.get(k), str)]
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            parts = []
        e.said = " ".join(parts), re.sub(r"\s+", " ", parts[-1]).strip()[:250] if parts else ""
    return e.said


def too_many(e):
    """Refused because of too many connections or requests, not because the link is dead. Usually 429, but some sites
    (pixeldrain) answer 403 and only say so in the text."""
    return getattr(e, "code", None) == 429 or bool(re.search(
        r"concurrent|simultaneous|too.many|maximum number|rate.?limit", site_says(e)[0], re.I))


def link_expired(e):
    """403/410: what signed, time-limited download links answer once they run out."""
    if too_many(e):
        return False
    code = getattr(e, "code", None)
    if not isinstance(code, int):
        m = re.search(r"HTTP Error (\d{3})", str(e))
        code = int(m.group(1)) if m else None
    return code in (403, 410)


COOKIE_BROWSERS = ("firefox", "chrome", "edge", "brave")


def ytdlp_js_runtimes():
    """Give yt-dlp explicit paths to Deno (TOOLS_DIR / PATH) and Node.js so YouTube's JS signature solver works even
    when FastDL is launched from an installer or shortcut whose PATH lacks TOOLS_DIR."""
    runtimes = {}
    for name in ("deno", "node"):
        p = find_tool(name)
        if p:
            runtimes[name] = {"path": p}
    return {"js_runtimes": runtimes} if runtimes else {}


def _cookie_db_error(e):
    return bool(re.search(r"cookie.*(database|DPAPI|decrypt)|(could not|failed to) (copy|decrypt)", str(e), re.I))


def ytdlp_auth(headers=None):
    """Options > "Use my browser's login": yt-dlp reads that browser's cookies (or a cookies.txt file), so a site that asks
    to "sign in to prove you're not a robot" sees the user's own account. When the browser extension already passed a
    live Cookie header from the open tab, prefer it over cookiesfrombrowser so Chrome/Edge/Brave's locked SQLite file
    never crashes the lookup."""
    s = settings()
    if s.get("cookies_file") and os.path.isfile(s["cookies_file"]):
        return {"cookiefile": s["cookies_file"]}
    if headers and any(k.lower() == "cookie" and str(v).strip() for k, v in headers.items()):
        return {}
    if s.get("cookies_browser") in COOKIE_BROWSERS:
        return {"cookiesfrombrowser": (s["cookies_browser"],)}
    return {}


def ytdlp_opts(base, headers=None):
    return {**ytdlp_js_runtimes(), **ytdlp_auth(headers), **base}


def friendly_error(e):
    """Plain words instead of '<urlopen error [WinError 10060] A connection attempt failed because ...'."""
    reason = getattr(e, "reason", e)
    text = str(e) or type(e).__name__
    if re.search(r"\bDRM\b", text):  # encrypted streams (Widevine, FairPlay ...): FastDL doesn't get around DRM
        return ("This video is protected by DRM, so FastDL can't download it. Many services offer an official "
                "offline option in their own app.")
    if "confirm your age" in text.lower():
        return ("This video is age-restricted by YouTube. Click FastDL's Download button directly on the YouTube page "
                "in your browser (while signed in), or pick Firefox / a cookies.txt file in Settings → Network.")
    if "confirm you" in text and "bot" in text or "Sign in to confirm" in text:
        return ("The site wants you to sign in to prove you're not a robot. Click FastDL's Download button on the "
                "video's browser tab, or choose Firefox / a cookies.txt file in Settings → Network.")
    if _cookie_db_error(e):
        return ("FastDL couldn't read your browser's login. Close that browser and try again, pick Firefox in Settings, "
                "or give Settings a cookies.txt file.")
    code = getattr(e, "code", None)
    if not isinstance(code, int):  # yt-dlp reports it as text: "Unable to download webpage: HTTP Error 403: Forbidden"
        m = re.search(r"HTTP Error (\d{3})", text)
        code = int(m.group(1)) if m else None
    if isinstance(code, int):
        if code in (403, 429) and too_many(e) and site_says(e)[1]:
            return f'The site allows no more connections right now. Wait a while, then press Start. It says: "{site_says(e)[1]}"'
        if code in HTTP_ERRORS:
            return HTTP_ERRORS[code]
        if code >= 500:
            return f"The site's server has a problem ({code}). Try again later."
    if isinstance(reason, (TimeoutError, socket.timeout)) or "10060" in text or "timed out" in text:
        return "The server isn't responding. The site may be down, or blocked by your internet provider."
    if isinstance(reason, ConnectionRefusedError) or "10061" in text:
        return "The server refused the connection. The site may be down."
    if isinstance(reason, socket.gaierror) or "11001" in text or "getaddrinfo" in text:
        return "Site not found. Check the link and your internet connection."
    if isinstance(reason, ConnectionResetError) or "10054" in text:
        return "The connection was cut by the server or the network. Press Start to continue."
    if "Unsupported URL" in text:  # yt-dlp got a web page with no video it knows: often a file host's wait page
        return ("This is a web page, not a file or a video. If the site has its own download button "
                "(often after a countdown), click it: FastDL catches the real download.")
    return text.replace("ERROR: ", "")  # yt-dlp messages are already readable


def site_of(url):
    """Site a server belongs to: rr3---sn-x.googlevideo.com and rr5---sn-y.googlevideo.com are one site."""
    host = (urllib.parse.urlparse(url).hostname or "").rstrip(".")
    if host.replace(".", "").isdigit() or ":" in host:
        return host
    labels = host.split(".")
    # a.co.uk and b.co.uk are two sites. ponytail: the usual country endings, not the whole Public Suffix List
    country = len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in ("co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go")
    return ".".join(labels[-3 if country else -2:])


def may_get_cookies(owner, url):
    """The browser's cookies for [owner]'s site may go to [url]: the same site, and never from https down to plain http."""
    return site_of(owner) == site_of(url) and not (owner.lower().startswith("https:") and url.lower().startswith("http:"))


def headers_for(headers, owner, url):
    """The browser's headers for a request to [url], when their cookies belong to [owner]."""
    keep = may_get_cookies(owner, url)
    return {k: v for k, v in (headers or {}).items() if keep or k.lower() not in ("cookie", "authorization")}


def tuned_conns(site):
    return (settings().get("host_conns") or {}).get(site)


def learn_conns(site, started, ended):
    """Self-tuning connections. The server made us back off -> next time start at what it accepted
    (no ban, no slow start against a wall). A smooth download -> try twice as many next time,
    until the normal setting is reached and the site is forgotten. Survives restarts."""
    tuned = dict(settings().get("host_conns") or {})
    if ended < started:
        tuned[site] = ended
    elif site in tuned:
        up = ended if ended > started else tuned[site] * 2  # it climbed on its own this time: keep what worked
        if up >= CONNS:
            del tuned[site]
        else:
            tuned[site] = up
    else:
        return
    settings(host_conns=dict(list(tuned.items())[-200:]))  # keep the 200 most recent sites


def book(L, n):
    """Book n bytes in speed budget L (a download, or GLOBAL); returns how long to wait. 0 = no limit."""
    if not L.limit:
        return 0
    with L._slot_lock:
        now = time.time()
        if L._booked_for != L.limit:  # limit changed: drop bookings made at the old speed, apply now
            L._slot, L._booked_for = now, L.limit
        L._slot = max(L._slot, now) + n / L.limit
        return L._slot - now


# Options > Global speed limit: one budget every connection of every download books in
GLOBAL = types.SimpleNamespace(limit=0, _slot=0.0, _slot_lock=threading.Lock(), _booked_for=0)


def free_name(path):
    """`path`, or `name (1).ext`, `name (2).ext` ... when a file or another download's parts already use it."""
    base, ext = os.path.splitext(path)
    for n in range(10000):
        p = f"{base} ({n}){ext}" if n else path
        if not os.path.exists(p) and not glob.glob(glob.escape(p) + ".f*"):
            return p
    raise IOError("no free filename")


RENEW_PROGRESS = 1 << 20  # bytes a renewed link must bring before the count of failed renewals starts over


class _Reconnect(Exception):
    """A worker is told to drop its connection and reconnect (see Download._replace_slow); not an error."""


class Download:
    measure = True  # speed from byte counts; Video/Torrent get it from their engine
    selected, files = None, ()  # torrents only: chosen file numbers, file list (saved with every download)
    expired = False  # link stopped working (403/410): the same file from a fresh link continues this download
    checksum = ""    # MD5 / SHA-1 / SHA-256 / SHA-512 the site lists for the file: checked once it's finished
    verified = None  # True = matches, False = doesn't, None = not checked (yet)
    validator = ""   # the server's ETag / Last-Modified for the file, saved with the resume data
    source = ""      # the address that redirected the browser to url: asked again, it gives a newly signed link
    is_stream = False  # one stream (video or audio) of a Video
    error_code = None  # 403 when the last error was a refused / expired link
    RENEW_WAITS = (0, 5, 20)  # seconds before each try for a working link; a temporary refusal needs a moment
    SLOW_SCALE = 1.0  # time scale of _replace_slow's limits (tests use less)

    @property
    def page(self):
        """The web page the download came from (the browser sends it as Referer)."""
        return self.given.get("Referer")

    def __init__(self, url, folder=None, headers=None, conns=None, title=None):
        self.id = uuid.uuid4().hex[:8]
        # looked up now, not when Python read this line: Options can change them while FastDL runs
        self.url, self.folder, self.conns, self.title = url, folder or DEFAULT_FOLDER, conns or CONNS, title
        self.given = headers or {}  # headers from the browser (cookie, referer, ua)
        self.headers = {**UA, **self.given}
        self.dest = self.name = self.size = self.error = None
        self.status, self.done, self.active, self.speed = "queued", 0, 0, 0
        self.segs, self.errors = [], []  # segs: [next_byte, last_byte], shared with workers
        self.lock, self.stop = threading.Lock(), threading.Event()
        self._samples = []  # (time, bytes done) over the last 3 s, for the transfer rate
        self.added = time.time()
        self._throttled = 0
        self.max_conns = None   # what was asked for; self.conns is what the server currently allows (it can climb back)
        self._grew, self._probe_every, self._step = 0, 3, 1  # when conns last went up; wait after a refused probe; step size
        self._stable = None     # the level that held for 10 s without a refusal: what is worth remembering for this site
        self.range_cap = None  # max bytes per request (YouTube throttles huge ranges)
        self.multilink = True  # False for links locked to one IP (YouTube stream URLs)
        self.by_link = {}      # bytes received per local IP, to show how the links shared the work
        self.bad_links = set() # links that can't reach this server (blocked / down)
        self.format = None     # yt-dlp format picked in the video button's quality menu
        self.desc = ""         # user's note from the download dialog
        self.workers = []      # one row per connection for the progress window: n, got, info, via
        self.phase = ""        # what happens right now, when it isn't plain downloading
        self.ranged = None     # can it resume? (server accepts ranges)
        self.mirrors = []      # other links to the very same file; connections are spread over all of them
        self.by_source = {}    # bytes received per server link (only shown with mirrors)
        self.bad_sources = set()  # mirrors that failed for this download
        self.scheduled = False # waits for the scheduler's start time ("Download later")
        self.category = None   # picked in the Download File Info window; None = from the file type
        self.limit = 0         # max bytes/sec for this download, 0 = no limit; can change while running
        self.on_done = "nothing"  # Options on completion: one of ON_DONE
        self.limiter = self    # whose speed budget the connections spend (a video's streams share the video's)
        self._slot, self._slot_lock, self._booked_for = 0.0, threading.Lock(), 0
        self._idle, self._conn_lock, self._nopool = {}, threading.Lock(), set()  # kept-alive connections by (link, server); urls urllib must handle

    def _limit(self, n):
        """Speed limiter: all connections book time slots in a shared budget, so the total stays under the
        limit however many connections there are. Two budgets: this download's and the global one (Options)."""
        wait = max(book(self.limiter, n), book(GLOBAL, n))
        if wait > 0:
            self.stop.wait(min(wait, 5))  # wakes on pause; ponytail: 5 s cap, a limit lowered mid-wait takes effect on the next chunk

    def _read_size(self, want=CHUNK):
        """Chunk to read next ([want]: what this connection's own speed allows, see _worker). Under a limit: small
        chunks, booked *before* reading, so 8 connections don't burst 2 MB at the start (the limiter showed 900 KB/s at a
        500 KB/s limit)."""
        lim, glim = self.limiter.limit, GLOBAL.limit
        if not lim and not glim:
            return want
        L = min(lim, glim) if (lim and glim) else (lim or glim)
        n = max(8192, min(CHUNK, L // 4))
        self._limit(n)
        return n

    def _rows(self):
        return [dict(w) for w in self.workers[-64:]]

    def info(self):
        now = time.time()
        if self.status != "downloading":
            self.speed, self._samples = 0, []
        elif self.measure:
            # 3-second sliding window. Data lands a chunk at a time, so a half-second window could only
            # show whole chunks per half second: speed jumped 1, 1.5, 2, 2.5 MB/s instead of the real value.
            self._samples = [(t, b) for t, b in self._samples if now - t <= 3] + [(now, self.done)]
            t0, b0 = self._samples[0]
            if now - t0 >= 0.5:
                self.speed = (self.done - b0) / (now - t0)
        with self.lock:
            gaps = [[p, e] for p, e in self.segs if p <= e][:64] if self.status != "done" else []
            links_dict = dict(self.by_link) if len(self.by_link) > 1 else {}
            sources_dict = dict(self.by_source) if len(self.by_source) > 1 else {}
        return {
            "id": self.id, "url": self.url, "name": self.name, "dest": self.dest, "size": self.size,
            "done": self.done, "speed": self.speed, "status": self.status, "error": self.error,
            "active": self.active, "added": self.added,
            "kind": type(self).__name__.lower(),
            "gaps": gaps, "links": links_dict, "desc": self.desc,
            "workers": self._rows(), "phase": self.phase, "resumable": self.ranged,
            "limit": self.limit, "on_done": self.on_done, "sources": sources_dict,
            "scheduled": self.scheduled, "mirrors": len(self.mirrors), "category": self.category,
            "files": list(getattr(self, "files", ())), "selected": getattr(self, "selected", None),
            "checksum": self.checksum, "verified": self.verified,
            "extracted_to": getattr(self, "extracted_to", None),
            "extract_error": getattr(self, "extract_error", None),
            "is_media": fastdl_tools.is_media_file(self.dest or self.name),
            "is_archive": fastdl_tools.is_archive(self.dest or self.name),
        }

    def run(self):
        self.status, self.error, self.errors, self.expired = "downloading", None, [], False
        tries, mark = 0, None  # renewals in a row that brought nothing, and where the last useful one started
        while True:
            try:
                self._run()
                self.status = "paused" if self.stop.is_set() else "done"
                break
            except Exception as e:
                if link_expired(e) and not self.stop.is_set():
                    if mark is None or self.done - mark >= RENEW_PROGRESS:  # a long download can outlive many links
                        mark, tries = self.done, 0
                    tries = self._refresh_link(tries)
                    if tries:
                        # carry on where it stopped. The errors were about the old link: left in the list they made
                        # the retry start no connection at all and fail again with the same error
                        self.errors, self.conns, self._throttled = [], self.max_conns or self.conns, 0
                        self.bad_sources.clear()
                        if tries > 1:  # the link works but is refused under load: too many connections for this server
                            self.conns = max(1, self.conns // 2)
                        continue
                    if self.stop.is_set():
                        self.status = "paused"
                        break
                self.status, self.error, self.error_code = "error", friendly_error(e), 403 if link_expired(e) else None
                if link_expired(e) and type(self) is Download and not self.post:  # a refused form isn't an old link
                    self.expired = True
                    self.error = ("The link expired. Open its page in your browser and download it again: "
                                  "FastDL recognises the file and continues where it stopped.")
                break
        self.phase, self.active = "", 0
        self._close_pool()

    def _refresh_link(self, tries=0):
        """The link was refused (403/410): get a working one to the *same* file, recognised by its size. Often the refusal
        was temporary, so the same link is asked again, then the address that led to it (it redirects to a newly signed
        link). Else its page: a video site (yt-dlp knows ~1800, e.g. OK.ru) through yt-dlp, any other page by reading its
        links again (links with a token in the address change on every visit). Returns the number of tries used up to now,
        0 = no working link. A video's streams leave the page to Video, which looks both up again."""
        if type(self) is not Download or self.post or not self.size:
            return 0
        try:
            for n in range(tries, len(self.RENEW_WAITS)):
                self.phase = "Link refused by the server: trying again shortly..." if n else "Link expired: getting a fresh one..."
                if self.stop.wait(self.RENEW_WAITS[n]):
                    return 0
                if self._ask_again() or (n == tries and self.page and not self.is_stream and (
                        self._fresh_from_video_site() if is_video_site(self.page) else self._fresh_from_page())):
                    return n + 1
            return 0
        finally:
            self.phase = ""

    def _headers_for(self, url):
        """The browser's headers, without its cookies when url is another site: those belong to self.url's site."""
        return headers_for(self.given, self.url, url)

    def _send(self, url):
        """Everything a request to [url] carries. Every request of a download goes through here or _SafeRedirect."""
        return {**UA, **self._headers_for(url)}

    def _move_to(self, url):
        """This download continues from another address."""
        self.given = self._headers_for(url)
        self.url, self.headers = url, {**UA, **self.given}

    def _ask_again(self):
        for url in dict.fromkeys(u for u in (self.url, self.source) if u):
            try:
                final, _, size, _ = probe(url, self._send(url))
            except Exception:
                continue
            if size == self.size:
                if url != self.url:
                    self._move_to(final)
                return True
        return False

    def _fresh_from_page(self):
        try:
            found = grab_links(self.page, {k: v for k, v in self._headers_for(self.page).items() if k in ("Cookie", "User-Agent", "Referer")})
        except Exception as e:
            print("refresh link (page):", e)
            return False
        ext = os.path.splitext(self.name or "")[1].lower().lstrip(".")
        cands = [l for l in found if l["ext"] == ext and l["url"] != self.url][:20]
        cands.sort(key=lambda l: l["name"] != self.name)  # the same file name first

        def size_of(l):
            try:
                return probe(l["url"], self._send(l["url"]))[2]
            except Exception:
                return None

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as pool:
            sizes = list(pool.map(size_of, cands))
        for l, size in zip(cands, sizes):
            if size == self.size:
                self._move_to(l["url"])
                return True
        return False

    def _fresh_from_video_site(self):
        try:
            import yt_dlp
            hdr = self._headers_for(self.page)
            with yt_dlp.YoutubeDL(ytdlp_opts({"quiet": True, "noplaylist": True, "http_headers": hdr}, hdr)) as ydl:
                info = ydl.extract_info(self.page, download=False)
            for f in sorted(info.get("formats") or [info], key=lambda f: -(f.get("height") or 0)):
                if f.get("protocol") not in ("http", "https") or not f.get("url"):
                    continue
                headers = {**self._headers_for(f["url"]), **(f.get("http_headers") or {})}
                size = f.get("filesize") or probe(f["url"], {**UA, **headers})[2]
                if size == self.size:
                    self.url, self.given, self.headers = f["url"], headers, {**UA, **headers}
                    return True
        except Exception as e:
            print("refresh link:", e)
        finally:
            self.phase = ""
        return False

    post = None       # form download: {"body": base64, "type": content type} the browser sent with the click
    _response = None  # the server's answer to that form, already open (FastDL sent it while the browser waited)

    def _open_post(self):
        req = urllib.request.Request(self.url, data=base64.b64decode(self.post["body"]), method="POST",
                                     headers={**self.headers, "Content-Type": self.post.get("type") or
                                              "application/x-www-form-urlencoded"})
        return urllib.request.urlopen(req, timeout=30)

    def _check_space(self, needed=None):
        needed = self.size if needed is None else needed
        if not needed or not self.folder:
            return
        try:
            free = shutil.disk_usage(self.folder).free
        except (OSError, ValueError):
            return
        if free < needed:
            raise IOError(f"Not enough disk space in {self.folder}: {human(free)} free, {human(needed)} needed")

    def _set_dest(self, name):
        if self.title and clean(self.title):  # Save As name, or a sniffed stream named after its page
            t = clean(self.title)
            # keep its own extension (subtitles.en.vtt, setup.exe); else take the server's ("index" -> "page.mp4")
            name = t if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", os.path.splitext(t)[1]) else t + os.path.splitext(name)[1]
        if not self.dest:
            os.makedirs(self.folder, exist_ok=True)
            self.dest = pick_dest(self.folder, name, self.url)
            self.name = os.path.basename(self.dest)
        self._check_space(self.size - (self.done or 0) if self.done else self.size)

    def _run(self):
        self.phase = "Connecting..."
        if self.post:  # a form download (POST), like IDM: send the same form the browser sent
            r, self._response = self._response or self._open_post(), None
            if r.geturl() != self.url:  # the form led to the real file's address: an ordinary link from here on
                r.close()
                self.post = None
                self._move_to(r.geturl())
            else:  # the server answered the form with the file itself: one connection, from the start
                m = Message()
                m["content-disposition"] = r.headers.get("Content-Disposition", "")
                name = clean(m.get_filename() or os.path.basename(urllib.parse.urlparse(self.url).path)) or "download"
                self.size, self.ranged, self.phase = int(r.headers.get("Content-Length") or 0) or None, False, ""
                self._set_dest(name)
                part = self.dest + ".fdpart"
                self._single(self.url, part, r)
                if not self.stop.is_set():
                    os.replace(part, self.dest)
                return
        found = probe(self.url, self._send(self.url))
        url, name, self.size, ranged = found
        self.validator = found.validator
        self.ranged, self.phase = ranged, ""
        self._set_dest(name)
        part, meta = self.dest + ".fdpart", self.dest + ".fdl"
        if ranged:
            sources = [url]
            if self.mirrors:
                self.phase = "Checking mirrors..."
                sources += self._check_mirrors(url)
                self.phase = ""
            site = site_of(url)
            self.max_conns = self.conns
            learned = tuned_conns(site)
            if learned:  # this site pushed back before: start where it was happy (and probe upward from there)
                self.conns = min(self.conns, learned)
            started = self.conns
            self._multi(sources, part, meta)
            if not self.stop.is_set():
                try:
                    learn_conns(site, started, self._stable or self.conns)
                except OSError as e:  # only a hint for next time: the file itself is complete
                    print("settings:", e)
        else:
            self._single(url, part)
        if not self.stop.is_set():
            os.replace(part, self.dest)
            if os.path.exists(meta):
                os.remove(meta)

    def _single(self, url, part, response=None):
        # server has no range support (or answered a form with the file): one connection, restarts from zero
        self.done = 0
        self.active = 1
        row = {"n": 1, "got": 0, "info": "Connecting...", "via": None}
        self.workers = [row]
        opened = response or urllib.request.urlopen(urllib.request.Request(url, headers=self._send(url)), timeout=30)
        with opened as r, open(part, "wb") as f:
            row["info"] = "Receiving data..."
            batch, flushed, want = bytearray(), time.monotonic(), CHUNK
            try:
                while not self.stop.is_set():
                    chunk = r.read(self._read_size(want))
                    if not chunk:
                        break
                    batch += chunk
                    now = time.monotonic()
                    if len(batch) >= FLUSH_BYTES or now - flushed >= FLUSH_SECS:
                        rate = len(batch) / max(now - flushed, 0.001)
                        want = max(CHUNK, min(READ_MAX, 1 << (int(rate * 0.1).bit_length() >> 0) >> 1))
                        full, batch, flushed = batch, bytearray(), now
                        f.write(full)
                        self.done += len(full)
                        row["got"] = self.done
            finally:
                if batch:
                    f.write(batch)
                    self.done += len(batch)
                    row["got"] = self.done
            if self.stop.is_set():
                row["info"] = "Paused"
                return
        row["info"] = "Finished"
        if self.size and self.done != self.size:
            raise IOError(f"incomplete: {self.done} of {self.size} bytes")

    def _sample(self, url):
        """The first and last 4 KB of the file at url, to tell two same-size files apart."""
        out = b""
        for a, b in ((0, min(self.size, 4096) - 1), (max(0, self.size - 4096), self.size - 1)):
            req = urllib.request.Request(url, headers={**self._send(url), "Range": f"bytes={a}-{b}"})
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status != 206:
                    raise IOError("no range support")
                out += r.read(b - a + 2)
        return out

    def _check_mirrors(self, main=None):
        """Mirrors that serve the very same file: same size, split downloads allowed, and the same first and last
        4 KB as the main link. Wrong ones (a different version, an error page) are left out instead of
        corrupting the file."""
        good = {}
        try:
            reference = self._sample(main) if main else None
        except Exception:
            reference = None  # can't read the main link's bytes: size is all there is to compare

        def check(m):
            try:
                final, _, size, ranged = probe(m, self._send(m))
                if ranged and size == self.size and (reference is None or self._sample(final) == reference):
                    good[m] = final
            except Exception:
                pass  # mirror down or refusing: just not used

        threads = [threading.Thread(target=check, args=(m,)) for m in self.mirrors]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return [good[m] for m in self.mirrors if m in good]  # keep the user's order

    def _multi(self, sources, part, meta):
        url = sources[0]
        size = self.size
        self.segs = []
        if os.path.exists(part) and os.path.exists(meta):
            with open(meta) as f:
                m = json.load(f)
            saved = m.get("validator")  # missing in resume files from older versions: trust the size alone
            if m.get("size") == size and (not saved or not self.validator or saved == self.validator):
                self.segs = m["segs"]
        if not self.segs:
            n = max(1, min(self.conns, size // MIN_SPLIT))
            self.segs = [[i * size // n, (i + 1) * size // n - 1] for i in range(n)]
            _preallocate_part(part, size)

        owned = {}  # id(seg) -> the worker thread on it
        pool = links() if MULTILINK and self.multilink and not lan(url) else []  # url = the main link
        pool = pool if len(pool) > 1 else [None]  # one link: let Windows route as usual
        started = [0]
        self.workers = []

        def spawn(seg):
            started[0] += 1  # round-robin: connection 1 on link A, 2 on link B, 3 on A ...
            row = {"n": started[0], "got": 0, "info": "Connecting...", "via": None}
            self.workers.append(row)
            t = threading.Thread(target=self._worker, args=(sources, part, seg, pool, started[0], row), daemon=True)
            owned[id(seg)] = t
            t.start()

        self.done = size - self._left()
        self._samples = []  # resumed bytes arrived "instantly": counting them showed 1554 MB/s after a restart
        saved, allowed, grown = 0, 4, time.time()
        began, track = grown, {}
        tail = min(MIN_SPLIT, TAIL_SPLIT)
        while True:
            for k in [k for k, t in owned.items() if not t.is_alive()]:
                del owned[k]
            now = time.time()
            self._climb(now, began)
            # slow start: four at once (a browser opens six), then one more every 0.15 s (0.25 s if server pushed back)
            step = 0.25 if self._throttled else 0.15
            if allowed < self.conns and now - grown > step:
                allowed, grown = allowed + 1, now
            allowed = min(allowed, self.conns)
            while len(owned) < allowed and not self.stop.is_set() and not self.errors:
                with self.lock:
                    free = [s for s in self.segs if s[0] <= s[1] and id(s) not in owned]
                    if free:  # a piece nobody works on (start, resume, or handed back)
                        seg = free[0]
                    else:  # dynamic segmentation: steal half of the biggest piece left
                        big = max(self.segs, key=lambda s: s[1] - s[0])
                        left = big[1] - big[0] + 1
                        if left < 2 * tail:  # the last pieces are split small too: one slow connection can't hold up the end
                            break
                        seg = [big[0] + left // 2, big[1]]
                        big[1] = seg[0] - 1
                        self.segs.append(seg)
                spawn(seg)
            self.active = len(owned)
            self._replace_slow(now, began, track)
            with self.lock:
                self.done = size - self._left()
            if not owned or time.time() - saved > 1:
                self._save(meta)
                saved = time.time()
            if not owned:
                break
            time.sleep(0.1)
        if self.stop.is_set():
            return
        if self.errors:
            raise next((e for e in self.errors if link_expired(e)), self.errors[0])
        if self.done != size:
            raise IOError(f"incomplete: {self.done} of {size} bytes")

    def _climb(self, now, began):
        """_push_back lowers the cap to what the server accepts when it refuses; this brings it back up, because a refusal
        is often temporary (a rate limit, other downloads on the server) and a cap stuck low made the rest of a big download
        crawl. One step at a time; while the probes aren't refused it speeds up (+1, +2, +4 ...), after a refused probe it
        waits longer each time."""
        cap = self.max_conns or self.conns
        if self.conns < cap:
            worked = self._grew > self._throttled  # the last probe up was not refused (yet): carry on quickly
            if now - max(self._throttled, self._grew) > (2 if worked else self._probe_every):
                self.conns, self._grew = min(cap, self.conns + self._step), now
                self._step = min(self._step * 2, 4)
        if now - max(self._throttled, began) > 10:
            self._stable = self.conns  # held for 10 s without a refusal: this level is what the server really gives

    def _left(self):
        return sum(max(0, e - p + 1) for p, e in self.segs)

    def _save(self, meta):
        with self.lock:
            data = json.dumps({"url": self.url, "size": self.size, "segs": self.segs, "validator": self.validator})
        with open(meta + ".tmp", "w") as f:
            f.write(data)
        os.replace(meta + ".tmp", meta)  # atomic, a crash never leaves half a resume file

    def _push_back(self):
        """A connection got nothing: the server may limit connections (at most one reaction every 3 s). The cap becomes
        what the server really gives us: the connections that are receiving data right now (halving blindly cut a 3-connection
        server down to 2, and never came back up). Nobody receiving yet: halve.
        True = too many are open, this worker should hand its piece back and quit."""
        with self.lock:
            if self.conns > 1 and time.time() - self._throttled > 3:
                receiving = sum(1 for w in self.workers if str(w.get("info", "")).startswith("Receiving"))
                self.conns = max(1, min(self.conns - 1, receiving) if receiving else self.conns // 2)
                if time.time() - self._grew < 4:  # that was the probe up being refused (not the first ramp): probe less often
                    self._probe_every = min(self._probe_every * 2, 30)
                self._throttled, self._step = time.time(), 1
            return self.active > self.conns

    # ---- connections kept alive between pieces ----
    @staticmethod
    def _proxied(scheme, host):
        return bool(urllib.request.getproxies().get(scheme)) and not urllib.request.proxy_bypass(host)

    def _take_conn(self, key, ip):
        """(connection, reused): an idle kept-alive one to this server over this link, or a new one."""
        with self._conn_lock:
            idle = self._idle.get(key) or []
            while idle:
                conn, since = idle.pop()
                if time.monotonic() - since < 10:  # servers close idle connections after a few seconds
                    return conn, True
                conn.close()
        _, scheme, host, port = key
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        return cls(host, port, timeout=30, source_address=(ip, 0) if ip else None), False

    def _give_conn(self, conn, response, key):
        """Keep a connection for the next piece, but only if its response was read to the very end."""
        if response.isclosed() and not response.will_close and conn.sock is not None:
            with self._conn_lock:
                idle = self._idle.setdefault(key, [])
                if len(idle) < max(2, self.conns) and not self.stop.is_set():
                    idle.append((conn, time.monotonic()))
                    return
        conn.close()

    def _close_pool(self):
        with self._conn_lock:
            conns = [c for idle in self._idle.values() for c, _ in idle]
            self._idle.clear()
        for c in conns:
            c.close()

    @contextlib.contextmanager
    def _range_response(self, url, ip, headers):
        """The response to one range request. Connections are kept alive and reused for the next piece: a new one costs a
        TCP and a TLS handshake each time (the last pieces are small, and a stolen half starts a whole new connection).
        urllib still handles what a plain connection can't: a proxy, a redirect, an unusual address."""
        parts = urllib.parse.urlsplit(url)
        if not (parts.scheme in ("http", "https") and parts.hostname and not parts.username and url not in self._nopool
                and not self._proxied(parts.scheme, parts.hostname)):
            with opener(ip).open(urllib.request.Request(url, headers=headers), timeout=30) as r:
                yield r
            return
        key = (ip, parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        for attempt in (0, 1):
            conn, reused = self._take_conn(key, ip)
            try:
                conn.request("GET", target, headers=headers)
                response = conn.getresponse()
                break
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                if reused and attempt == 0:
                    continue  # it sat idle and the server closed it meanwhile: try a fresh connection
                if isinstance(e, OSError):
                    raise urllib.error.URLError(e) from e  # what urllib raises, so errors read the same
                raise
        if 300 <= response.status < 400:  # a redirect: urllib follows it (and keeps cookies off other sites)
            conn.close()
            self._nopool.add(url)
            with opener(ip).open(urllib.request.Request(url, headers=headers), timeout=30) as r:
                yield r
            return
        if response.status >= 400:
            try:
                body = response.read(4096)  # why it refused (site_says)
            except (OSError, http.client.HTTPException):
                body = b""
            conn.close()
            raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, io.BytesIO(body))
        finished = False
        try:
            yield response
            finished = True
        finally:
            if finished:
                self._give_conn(conn, response, key)
            else:
                conn.close()

    def _replace_slow(self, now, began, track):
        """One connection far below the others is probably on a slow server node (a CDN gives some connections to a
        congested one). Reconnecting it usually lands on a better one, and its piece carries on where it was.
        Careful by design: sampled once a second over 3 s, needs 3+ receiving connections and a clear gap (under a
        quarter of the median), never under a speed limit, one reconnect per 5 s, three per connection."""
        x = self.SLOW_SCALE  # 1 in real use; tests shrink every time limit below
        if now - track.get("sampled", 0) < x:
            return
        track["sampled"] = now
        rows = track.setdefault("rows", {})
        speeds, live = [], set()
        for w in list(self.workers):
            if not str(w.get("info", "")).startswith("Receiving"):
                continue
            live.add(id(w))
            s = rows.setdefault(id(w), {"t": now, "b": w.get("got", 0), "since": now})
            if now - s["t"] >= 3 * x:
                s["v"], s["t"], s["b"] = (w.get("got", 0) - s["b"]) / (now - s["t"]), now, w.get("got", 0)
            if "v" in s and now - s["since"] >= 4 * x:
                speeds.append((s["v"], w))
        for k in [k for k in rows if k not in live]:
            del rows[k]
        if now - began < 8 * x or now - track.get("restarted", 0) < 5 * x or self.limiter.limit or GLOBAL.limit:
            return
        if speeds:
            cur_med = sorted(v for v, _ in speeds)[len(speeds) // 2]
            track["peak"] = max(track.get("peak", 0), cur_med)
        if self._left() < 4 * MIN_SPLIT:
            # Tail stall rescue: in the last 4 MB, rescue only a genuinely stalled (< 8 KB/s) connection on a fast line (>= 500 KB/s)
            if speeds and track.get("peak", 0) >= 500_000:
                slowest_speed, slowest = min(speeds, key=lambda pair: pair[0])
                if slowest_speed < 8_000 and slowest.get("restarts", 0) < 3:
                    slowest["restart"], slowest["restarts"] = True, slowest.get("restarts", 0) + 1
                    track["restarted"] = now
                    rows.pop(id(slowest), None)
            return
        if len(speeds) < 3:
            return
        median = sorted(v for v, _ in speeds)[len(speeds) // 2]
        slowest_speed, slowest = min(speeds, key=lambda pair: pair[0])
        if median >= 150_000 and slowest_speed < median / 4 and slowest.get("restarts", 0) < 3:
            slowest["restart"], slowest["restarts"] = True, slowest.get("restarts", 0) + 1
            track["restarted"] = now
            rows.pop(id(slowest), None)

    def _commit(self, f, seg, end, data, row, ip, sources, url):
        """Account for and write one batch of received bytes at the piece's next byte (the piece's back half may have been
        taken by another connection meanwhile: those bytes are dropped, the other connection fetches them)."""
        with self.lock:
            pos = seg[0]
            take = max(0, min(len(data), min(seg[1], end) - pos + 1))
            seg[0] += take
            row["got"] = row.get("got", 0) + take
            if ip:
                self.by_link[ip] = self.by_link.get(ip, 0) + take
            if len(sources) > 1:
                self.by_source[url] = self.by_source.get(url, 0) + take
        if take > 0:
            f.seek(pos)
            f.write(memoryview(data)[:take])

    def _worker(self, sources, part, seg, pool=(None,), k=0, row=None):
        if isinstance(sources, str):
            sources = [sources]
        row = row if row is not None else {}  # this connection's line in the progress window
        fails, err = 0, None
        while fails < 6 and not self.stop.is_set() and seg[0] <= seg[1]:
            before = seg[0]
            end = seg[1] if not self.range_cap else min(seg[1], seg[0] + self.range_cap - 1)
            try:
                live = [p for p in pool if p not in self.bad_links] or [None]  # all links failed: let Windows route
                ip = live[(k + fails) % len(live)]  # a retry moves to the next link
                srcs = [s for s in sources if s not in self.bad_sources] or sources[:1]
                url = srcs[(k + fails) % len(srcs)]  # mirrors: connection 1 on server A, 2 on server B ...
                host = urllib.parse.urlparse(url).hostname if len(sources) > 1 else None
                row["info"], row["via"], row["restart"] = "Connecting...", " · ".join(x for x in (host, ip) if x) or None, False
                headers = {**self._send(url), "Range": f"bytes={seg[0]}-{end}"}
                with self._range_response(url, ip, headers) as r, open(part, "r+b") as f:
                    if r.status != 206:
                        raise IOError("server stopped accepting ranges")
                    content_range = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", "").strip(), re.IGNORECASE)
                    if not content_range or tuple(map(int, content_range.groups())) != (before, end, self.size):
                        raise IOError("server returned an incorrect Content-Range")
                    row["info"] = "Receiving data..."
                    # Data is collected in `batch` and handed over (lock, counters, one disk write) per FLUSH_BYTES or
                    # FLUSH_SECS. seg[0] moves only then, so the resume file never claims bytes that are not on disk;
                    # whatever is collected is also handed over when the connection ends, drops, is replaced or paused.
                    batch, flushed = bytearray(), time.monotonic()
                    want = CHUNK  # read size: grows with this connection's speed (a read waits until it is full, so on a slow line it stays small)
                    try:
                        while not self.stop.is_set() and seg[0] + len(batch) <= min(seg[1], end):
                            if row.get("restart"):  # _replace_slow: this connection is far slower than the others
                                raise _Reconnect()
                            chunk = r.read(self._read_size(want))
                            if not chunk:
                                raise IOError("connection closed early")
                            batch += chunk
                            now = time.monotonic()
                            if len(batch) >= FLUSH_BYTES or now - flushed >= FLUSH_SECS:
                                rate = len(batch) / max(now - flushed, 0.001)  # bytes/s of this connection since the last hand-over
                                want = max(CHUNK, min(READ_MAX, 1 << int(rate * 0.1).bit_length() >> 1))  # ~0.1 s of data, a power of 2
                                full, batch, flushed = batch, bytearray(), now  # emptied first: a failing write is never repeated
                                self._commit(f, seg, end, full, row, ip, sources, url)
                    finally:
                        if batch:
                            self._commit(f, seg, end, batch, row, ip, sources, url)
                fails = 0  # finished this request; range_cap means the loop asks for the next one
            except _Reconnect:
                row["info"] = "Switching to a faster connection..."  # the piece's progress is kept; not a failure
                continue
            except Exception as e:
                err = e
                code = getattr(e, "code", None)
                others = [s for s in sources if s not in self.bad_sources and s != url]
                if others and seg[0] == before and (code is not None or len(pool) == 1):
                    # this mirror failed (HTTP error, or no answer while the link itself is fine): drop it,
                    # the other servers carry on. Never drops the last one.
                    self.bad_sources.add(url)
                    row["info"] = "Mirror failed, switching server"
                    continue
                # refused while the same link serves our other connections: a limit on connections, not a dead link
                busy = too_many(e) or code == 403 and any(str(w.get("info", "")).startswith("Receiving") for w in self.workers)
                if code and 400 <= code < 500 and code != 408 and not busy:
                    fails = 6  # 403/404/410: link expired or gone, retrying won't help
                elif seg[0] > before:
                    fails = 0  # it was working, the connection just dropped
                else:
                    fails += 1
                    if ip and code is None and ip not in self.bad_links and len(pool) > 1:
                        # no HTTP answer at all over this link: the link is the problem, not the server.
                        # ponytail: dropped for the rest of this download, even if the outage was brief
                        self.bad_links.add(ip)
                        row["info"] = "Network can't reach server, switching"
                        continue  # retry at once on another link, no back-off
                    if self._push_back():
                        row["info"] = "Server busy, piece handed to others"
                        return  # the piece goes back to the pool for the connections that still work
                    row["info"] = f"Retrying in {min(2 ** fails, 15)} sec..."
                    self.stop.wait(min(2 ** fails, 15))
        if fails >= 6:
            row["info"] = f"Error: {err}"[:120]
            self.errors.append(err)
        else:
            row["info"] = "Paused" if self.stop.is_set() and seg[0] <= seg[1] else "Finished"


class Video(Download):
    """YouTube, Bilibili, Dailymotion and ~1800 other sites via yt-dlp."""
    measure = False
    parts = ()

    def _work_folder(self):
        # Same volume as the destination: finishing can rename instead of copying GB.
        key = hashlib.sha256(str(self.id).encode()).hexdigest()[:16]
        return os.path.abspath(os.path.join(self.folder, ".fastdl", key))

    def _stream_temp_folder(self, output=None):
        if output:
            stem = os.path.splitext(output)[0]
            patterns = [glob.escape(output) + ".part*", glob.escape(output) + ".ytdl",
                        glob.escape(stem) + ".f*.part*", glob.escape(stem) + ".f*.ytdl"]
            if any(glob.glob(pattern) for pattern in patterns):
                return self.folder  # resume pre-update downloads where their parts already are
        work = self._work_folder()
        os.makedirs(work, exist_ok=True)
        if os.name == "nt":
            try:
                import ctypes
                root = os.path.dirname(work)
                attrs = ctypes.windll.kernel32.GetFileAttributesW(root)
                if attrs != -1:
                    ctypes.windll.kernel32.SetFileAttributesW(root, attrs | 2)  # hidden
            except (AttributeError, OSError):
                pass
        return work

    def _cleanup_work_folder(self):
        parent = os.path.abspath(os.path.join(self.folder, ".fastdl"))
        work = self._work_folder()
        if any(os.path.islink(p) or (hasattr(os.path, "isjunction") and os.path.isjunction(p)) for p in (parent, work)):
            return
        root = os.path.realpath(parent)
        resolved = os.path.realpath(work)
        # Delete only this job's directory, never the output folder or a linked target.
        try:
            contained = resolved != root and os.path.commonpath((root, resolved)) == root
        except ValueError:
            contained = False
        if not contained:
            return
        try:
            if os.path.isdir(work):
                shutil.rmtree(work)
        except OSError as e:
            print("could not remove video temporary files:", e)

    def _rows(self):
        # both streams' connections in one table, labelled so video and audio can be told apart
        rows = [{**w, "info": f"{label}: {w['info']}"} for p, label in zip(self.parts, ("Video", "Audio"))
                for w in p._rows()]
        for n, w in enumerate(rows, 1):
            w["n"] = n
        return rows

    def _run(self):
        import yt_dlp
        # the installer fetches these in the background; if this video is first (or it was skipped), get them now
        for tool in ("ffmpeg", "deno") if site_of(self.url) in ("youtube.com", "youtu.be") else ("ffmpeg",):
            if not find_tool(tool):
                self.phase = f"Getting {tool} (once, about {'100' if tool == 'ffmpeg' else '40'} MB)..."
                try:
                    fetch_tool(tool)
                except Exception as e:
                    print("fetch", tool, "failed:", e)  # carry on: yt-dlp falls back to what it can do without it
        self.phase = ""

        def progress(d):
            if self.stop.is_set():
                raise yt_dlp.utils.DownloadCancelled()
            if d["status"] == "downloading":
                self.name = os.path.basename(d.get("filename") or "")
                self.size = d.get("total_bytes") or d.get("total_bytes_estimate")
                self.done, self.speed = d.get("downloaded_bytes") or 0, d.get("speed") or 0

        def finished(path):
            self.dest, self.name = path, os.path.basename(path)

        opts = {
            "paths": {"home": self.folder},
            "outtmpl": clean(self.title).replace("%", "%%") + ".%(ext)s" if self.title and clean(self.title) else "%(title).150B [%(id)s].%(ext)s",
            # best video + best audio merged needs ffmpeg; without it take the best single file
            # direct (http) streams first: they split over 8 connections. YouTube's "best" is often an
            # HLS stream (many small pieces, one at a time), which made it 3x slower than IDM.
            "format": self.format or ("bv*[protocol^=http]+ba[protocol^=http]/b[protocol^=http]/bv*+ba/b"
                                      if find_tool("ffmpeg") else "b[protocol^=http]/b"),
            "ffmpeg_location": find_tool("ffmpeg"),  # winget's ffmpeg even when PATH lacks it
            # watch?v=X&list=Y means "this video" (IDM does the same); without it a YouTube Mix (list=RD...)
            # is an endless playlist and the download sat at 0 B. Pure playlist links still download all.
            "noplaylist": True, **ytdlp_js_runtimes(), **ytdlp_auth(self.given),
            "concurrent_fragment_downloads": 16,  # HLS/DASH pieces at once (the last ones were crawling in, 8 at a time)
            "continuedl": True, "keep_fragments": False,
            "skip_unavailable_fragments": False,  # a missing scene is an error, not a completed movie
            "socket_timeout": 15, "retries": 5, "fragment_retries": 10,  # a stalled piece is retried in 15 s, not 20 x 3
            "ratelimit": self.limit or None,  # HLS/playlist path only; ponytail: fixed at start, the fast path follows changes live
            "http_headers": self.given,
            "progress_hooks": [progress],
            "post_hooks": [finished],
            "quiet": True, "noprogress": True,
        }
        self.active, self.ranged = 1, True
        first, tries, mark = True, 0, None
        try:
            while True:
                fetching = False
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        self.phase = "Finding video streams..."
                        raw = recall_extraction(self.url) if first else None  # the quality menu just did this work
                        if raw is not None:
                            getattr(ydl, "_apply_header_cookies", lambda u: None)(self.url)  # what extract_info does first
                            info = ydl.process_ie_result(raw, download=False)
                        else:
                            info = ydl.extract_info(self.url, download=False)
                        self.phase, fetching = "", True
                        fmts = info.get("requested_formats") or [info]
                        ids = [str(f.get("format_id") or "") for f in fmts]
                        if first and all(re.fullmatch(r"[\w-]+", i) for i in ids):  # after a renewal: the same streams, so their parts continue
                            opts["format"] = "+".join(f"b*[format_id={i}]" for i in ids) + "/" + opts["format"]
                        first = False
                        if info.get("_type") in ("playlist", "multi_video") or any(f.get("protocol") not in ("http", "https") for f in fmts):
                            self.phase = "Downloading with yt-dlp (stream in pieces)"
                            output = None if info.get("_type") in ("playlist", "multi_video") else ydl.prepare_filename(info)
                            ydl.params["paths"]["temp"] = self._stream_temp_folder(output)
                            ydl.process_ie_result(info, download=True)  # playlists, HLS/DASH fragments: yt-dlp, 8 fragments at once
                        else:
                            if self.dest and not os.path.isfile(self.dest):
                                out = self.dest  # resuming: keep the name its part files were saved under
                            else:  # new download: never reuse a finished file's name (two copies mixed their parts)
                                out = free_name(ydl.prepare_filename(info))
                            self.dest, self.name = out, os.path.basename(out)
                            est = sum((f.get("filesize") or f.get("filesize_approx") or 0) for f in fmts)
                            self.size = self.size or (est if est > 0 else None)
                            self._check_space(self.size)
                            self._fast(fmts, out)
                    break
                except Exception as e:
                    if opts.get("cookiesfrombrowser") and _cookie_db_error(e):
                        print("browser cookie database locked, retrying without cookiesfrombrowser:", e)
                        opts = {k: v for k, v in opts.items() if k != "cookiesfrombrowser"}
                        continue
                    # The stream links ran out (they are signed for a limited time), or YouTube refused a fresh one: look the
                    # video up again for new links. The parts already downloaded are kept and resumed, as often as it
                    # takes while each round brings something.
                    INFO_CACHE.pop(self.url, None)  # the kept links may be the stale ones
                    if not (fetching and link_expired(e)) or self.stop.is_set():
                        raise
                    if mark is None or self.done - mark >= RENEW_PROGRESS:
                        mark, tries = self.done, 0
                    tries += 1
                    if tries > 3:
                        raise
                    first, self.phase = False, "Link expired: getting a fresh one..."
                    if self.stop.wait(self.RENEW_WAITS[tries - 1]):
                        return
            if not self.stop.is_set() and self.dest and os.path.isfile(self.dest):
                self.size = self.done = os.path.getsize(self.dest)  # the last progress tick can lag the finish
                self._cleanup_work_folder()
        except Exception:
            if not self.stop.is_set():
                raise
        finally:
            self.phase = ""

    def _fast(self, fmts, out):
        """IDM's trick: each stream (video, audio) over many connections with our engine, then ffmpeg joins them.
        One YouTube connection is throttled to about playback speed; 8 of them are not."""
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        parts = []
        for f in fmts:
            d = Download(f["url"], self.folder, f.get("http_headers"), conns=self.conns)
            # format_id and ext come from the page (a DASH manifest can name them "\\..\\..\\x.bat"): cleaned, so the part stays beside out
            d.dest = out if len(fmts) == 1 else f"{out}.f{clean(str(f['format_id'])) or 'x'}.{clean(str(f['ext'])) or 'bin'}"
            d.stop = self.stop  # one pause button for both streams
            d.range_cap = (f.get("downloader_options") or {}).get("http_chunk_size")
            d.multilink = False  # YouTube stream URLs carry the requesting IP; another link gets 403
            d.is_stream, d.RENEW_WAITS = True, (0,)  # expired: _run looks the video up again
            if len(fmts) > 1 and os.path.isfile(d.dest):  # finished before the other stream's link expired
                d.status, d.size = "done", os.path.getsize(d.dest)
                d.done = d.size
            d.limiter = self     # video + audio share this download's speed limit
            parts.append(d)
        self.parts = parts
        threads = [threading.Thread(target=d.run, daemon=True) for d in parts if d.status != "done"]
        for t in threads:
            t.start()
        while any(t.is_alive() for t in threads):
            infos = [d.info() for d in parts]
            self.done = sum(i["done"] for i in infos)
            self.size = sum(i["size"] or 0 for i in infos) or None
            self.speed = sum(i["speed"] for i in infos)
            self.active = sum(i["active"] for i in infos)
            time.sleep(0.5)
        if self.stop.is_set():
            return
        bad = [d for d in parts if d.status != "done"]
        if bad:
            worst = next((d for d in bad if not d.error_code), bad[0])  # a full disk isn't cured by new links
            err = IOError(worst.error or "stream download failed")
            err.code = worst.error_code
            raise err
        if len(parts) > 1:
            self.phase = "Joining video and audio..."  # takes a few seconds; no bytes move, speed shows 0
            inputs = [a for d in parts for a in ("-i", d.dest)]
            maps = [a for i in range(len(parts)) for a in ("-map", str(i))]
            r = subprocess.run([find_tool("ffmpeg"), "-y", "-loglevel", "error", *inputs, *maps, "-c", "copy", out],
                               capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode:
                raise IOError("ffmpeg could not join video and audio: " + r.stderr.strip()[-300:])
            for d in parts:
                os.remove(d.dest)


DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # for programs on this PC (aria2)
ARIA_PORT, ARIA_SECRET, aria_lock, aria_proc = 6801, secrets.token_hex(16), threading.Lock(), None


def find_free_port(preferred):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", preferred))
            return preferred
    except OSError:
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def aria2(method, *params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "aria2." + method, "params": [f"token:{ARIA_SECRET}", *params]})
    req = urllib.request.Request(f"http://127.0.0.1:{ARIA_PORT}/jsonrpc", body.encode(), {"Content-Type": "application/json"})
    try:
        with DIRECT.open(req, timeout=10) as r:
            return json.load(r)["result"]
    except urllib.error.HTTPError as e:
        raise IOError(json.load(e).get("error", {}).get("message", str(e)))


# Helper programs for torrents (aria2c), video merging (ffmpeg) and YouTube (deno): name -> (zip, its SHA-256 or
# the address of a file that lists it). Official release pages; the zip must match the checksum before anything is run.
TOOLS = {
    "aria2c": ("https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0-win-64bit-build1.zip",
               "67d015301eef0b612191212d564c5bb0a14b5b9c4796b76454276a4d28d9b288"),
    "ffmpeg": ("https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
               "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"),
    "deno": ("https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip",
             "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip.sha256sum"),
}
WINGET_IDS = {"aria2c": "aria2.aria2", "ffmpeg": "Gyan.FFmpeg", "deno": "DenoLand.Deno"}


def fetch_tool(name, replace=False):
    """Download a helper program straight from its official release into TOOLS_DIR; returns the .exe path.
    Uses FastDL's own download engine (many connections: a 100 MB ffmpeg took minutes over one).
    replace=True: a newer release replaces the copy already there (the weekly update_tools)."""
    url, want = TOOLS[name]
    if not re.fullmatch(r"[0-9a-f]{64}", want):  # a checksum file: Deno prints "Hash : ABC...", Gyan just the hash
        with urllib.request.urlopen(want, timeout=30) as r:
            want = parse_checksum(r.read().decode("utf-8", "replace"))
    if not want or len(want) != 64:
        raise IOError(f"no SHA-256 published for {name}")
    os.makedirs(TOOLS_DIR, exist_ok=True)
    zpath, exe = os.path.join(TOOLS_DIR, name + ".zip"), os.path.join(TOOLS_DIR, name + ".exe")
    lock = os.path.join(TOOLS_DIR, name + ".lock")  # the installer's background step and the app may both want it
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:  # the other one is fetching it: wait for it (a lock older than 30 min is a killed run's)
            try:
                if time.time() - os.path.getmtime(lock) > 1800:
                    os.remove(lock)
            except OSError:
                pass  # it was just removed: the next round takes it
            time.sleep(1)
    if os.path.isfile(exe) and not replace:  # it finished while we waited
        os.remove(lock)
        clear_tool_cache(name)
        return exe
    for p in (zpath, zpath + ".fdpart", zpath + ".fdl"):  # leftovers of an interrupted try: start clean
        if os.path.exists(p):
            os.remove(p)
    try:
        for attempt in range(4):  # a dropped connection (GitHub's CDN did that) resumes from the parts already there
            d = Download(url, TOOLS_DIR, conns=4, title=name + ".zip")  # 4: gentle, release CDNs cut busy clients
            d.run()
            if d.status == "done":
                break
            if attempt == 3:
                raise IOError(d.error or "download failed")
            time.sleep(3 * (attempt + 1))
        h = hashlib.sha256()
        with open(d.dest, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
        if h.hexdigest() != want:
            raise IOError(f"{name}: the download doesn't match its published checksum, not using it")
        import zipfile
        with zipfile.ZipFile(d.dest) as z:
            member = next(n for n in z.namelist() if n.lower().rsplit("/", 1)[-1] == name + ".exe")
            with z.open(member) as src, open(exe + ".tmp", "wb") as dst:
                shutil.copyfileobj(src, dst)
        os.replace(exe + ".tmp", exe)
        settings(tool_sha={**(settings().get("tool_sha") or {}), name: want})  # what update_tools compares against
    finally:
        for p in glob.glob(glob.escape(zpath) + "*") + [exe + ".tmp", lock]:
            if os.path.exists(p):
                os.remove(p)
    clear_tool_cache(name)
    return exe


WEBVIEW2_GUIDS = ("{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}",  # runtime, then Beta / Dev / Canary: what pywebview accepts
                  "{2CD8A007-E189-409D-A2C8-9AF4EF3C72AA}", "{0D50BFEC-CD6A-4F9A-964C-C7416E3ACB10}",
                  "{65C35B14-6C1D-4122-AC46-7148CC9D6497}")
WEBVIEW2_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"  # Microsoft's Evergreen bootstrapper (signed)


def webview2_installed():
    """The same registry test pywebview makes, so we know before it silently picks the wrong engine."""
    if os.name != "nt":
        return True
    import winreg
    for guid in WEBVIEW2_GUIDS:
        for hive, wow in ((winreg.HKEY_CURRENT_USER, ""), (winreg.HKEY_LOCAL_MACHINE, "WOW6432Node\\")):
            try:
                with winreg.OpenKey(hive, rf"SOFTWARE\{wow}Microsoft\EdgeUpdate\Clients\{guid}") as k:
                    if version_tuple(winreg.QueryValueEx(k, "pv")[0]) >= (86, 0, 622):
                        return True
            except OSError:
                pass
    return False


def install_webview2():
    """Download Microsoft's WebView2 bootstrapper, check it is really Microsoft-signed, run it silently."""
    if webview2_installed():
        return True
    os.makedirs(TOOLS_DIR, exist_ok=True)
    path = os.path.join(TOOLS_DIR, "MicrosoftEdgeWebview2Setup.exe")
    for p in glob.glob(glob.escape(path) + "*") + glob.glob(os.path.join(TOOLS_DIR, "MicrosoftEdgeWebview2Setup (*")):
        os.remove(p)
    try:
        d = Download(WEBVIEW2_URL, TOOLS_DIR, title="MicrosoftEdgeWebview2Setup.exe")
        d.run()
        if d.status != "done":
            raise IOError(d.error or "download failed")
        who = file_identity(d.dest) if FROZEN else None
        if who and (who["status"] != "Valid" or "O=Microsoft Corporation" not in who["signer"]):
            raise IOError("the WebView2 installer isn't signed by Microsoft, not running it")
        subprocess.run([d.dest, "/silent", "/install"], timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        print("webview2 install failed:", e)
    finally:
        for p in glob.glob(os.path.join(TOOLS_DIR, "MicrosoftEdgeWebview2Setup*")):
            try:
                os.remove(p)
            except OSError:
                pass
    return webview2_installed()


def install_tools():
    """`FastDL.exe --install-tools`, run by the installer: whichever of the helpers is missing, via winget when the
    PC has it, otherwise (a clean Windows has no winget) straight from the official release."""
    o = options()  # this process is not the app: take the proxy from Options (a PC behind a proxy needs it for these downloads)
    set_proxy(o["proxy"] if proxy_ok(o["proxy"]) else "")
    install_webview2()  # (does nothing when it's there, the usual case)
    for name in TOOLS:
        if find_tool(name):
            continue
        if shutil.which("winget"):
            try:
                subprocess.run([shutil.which("winget"), "install", "--id", WINGET_IDS[name], "-e", "--silent", "--accept-source-agreements",
                                "--accept-package-agreements"], timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.TimeoutExpired) as e:
                print("winget", name, e)
        if not find_tool(name):
            try:
                fetch_tool(name)
            except Exception as e:  # offline, or the site changed: say so in the log, the app still works for files
                print("install", name, "failed:", e)


TRACKERS_FILE = os.path.join(HOME, "trackers.txt")
TRACKERS_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
DEFAULT_TRACKERS = (  # used until the list below has been fetched (and when GitHub can't be reached)
    "udp://tracker.opentrackr.org:1337/announce", "udp://open.stealth.si:80/announce", "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce", "udp://open.demonii.com:1337/announce", "udp://explodie.org:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce", "udp://tracker.tiny-vps.com:6969/announce", "udp://tracker.dler.org:6969/announce")


def trackers():
    """Public trackers to add to a magnet link: with only DHT, finding the first peers (and so the torrent's file list)
    can take minutes; trackers answer in seconds."""
    try:
        with open(TRACKERS_FILE, encoding="utf-8") as f:
            found = [t.strip() for t in f if t.strip().startswith(("udp://", "http://", "https://"))]
        if len(found) >= 5:
            return found[:25]
    except OSError:
        pass
    return list(DEFAULT_TRACKERS)


def refresh_trackers():
    """The public tracker list, from GitHub, at most once a week (background; the built-in list covers until then)."""
    try:
        if time.time() - os.path.getmtime(TRACKERS_FILE) < 7 * 86400:
            return
    except OSError:
        pass
    try:
        with urllib.request.urlopen(urllib.request.Request(TRACKERS_URL, headers=UA), timeout=15) as r:
            text = r.read(200_000).decode("utf-8", "replace")
        if sum(1 for t in text.split() if t.startswith(("udp://", "http://", "https://"))) >= 5:
            os.makedirs(HOME, exist_ok=True)
            with open(TRACKERS_FILE + ".tmp", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(TRACKERS_FILE + ".tmp", TRACKERS_FILE)
    except Exception as e:
        print("tracker list:", e)


def is_private(torrent):
    """A private torrent (its tracker's members only) must not be announced to public trackers."""
    return b"7:privatei1e" in torrent


def start_aria2():
    global aria_proc, ARIA_PORT
    with aria_lock:
        if aria_proc and aria_proc.poll() is None:
            return
        ARIA_PORT = find_free_port(ARIA_PORT)
        threading.Thread(target=refresh_trackers, daemon=True).start()
        os.makedirs(HOME, exist_ok=True)
        exe = find_tool("aria2c")
        if not exe:  # a PC without winget (or whose installer step was skipped): get it now, it's 2.5 MB
            try:
                exe = fetch_tool("aria2c")
            except Exception as e:
                raise IOError(f"Torrents need aria2c and FastDL could not download it ({friendly_error(e)}). "
                              "Check your internet connection, then press Start.")
        aria_proc = subprocess.Popen(
            [exe, "--enable-rpc", f"--rpc-listen-port={ARIA_PORT}", f"--rpc-secret={ARIA_SECRET}",
             "--seed-time=0", "--continue=true", f"--stop-with-process={os.getpid()}", "--quiet",
             f"--max-overall-download-limit={GLOBAL.limit}",  # Options > global speed limit
             # aria2's default allocates the whole file before the first byte (minutes for a big torrent: "stuck at 0%"):
             # NTFS makes sparse files at once
             "--file-allocation=none", "--disk-cache=64M",
             # finding peers: DHT needs an entry point on a first run (aria2 has none: magnets sat waiting for minutes), and
             # remembering its routing table makes the next start quick. More peers, tried more eagerly; dead trackers
             # given up on after 10-15 s instead of 60.
             "--enable-dht=true", "--enable-dht6=true", "--bt-enable-lpd=true",
             "--dht-entry-point=dht.transmissionbt.com:6881", "--dht-entry-point6=dht.transmissionbt.com:6881",
             f"--dht-file-path={os.path.join(HOME, 'dht.dat')}", f"--dht-file-path6={os.path.join(HOME, 'dht6.dat')}",
             "--bt-max-peers=150", "--bt-request-peer-speed-limit=10M",
             "--bt-tracker-connect-timeout=10", "--bt-tracker-timeout=15"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for _ in range(50):
            try:
                return aria2("getVersion")
            except OSError:
                time.sleep(0.1)
        raise IOError("aria2c did not start")


def direct_child(folder, path):
    """[path] is a file or folder right inside [folder]: not elsewhere, and not [folder] itself."""
    folder, path = os.path.normcase(os.path.abspath(folder)), os.path.normcase(os.path.abspath(path))
    return path != folder and os.path.dirname(path) == folder


def torrent_bytes(url, headers):
    """A .torrent behind a link, fetched by FastDL itself: the certificate is checked, and the browser's cookies stay with
    their site (aria2 would send them along to wherever the link redirects)."""
    with urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **headers}), timeout=30) as r:
        data = r.read(MAX_BODY + 1)
    if len(data) > MAX_BODY or not data.startswith(b"d"):
        raise IOError("The link didn't give a .torrent file. Open its page in your browser and download it again.")
    return data


class Torrent(Download):
    """Magnet links and .torrent files via aria2. A torrent with several files waits until you pick
    which ones you want (Files tab in its window); the choice can be changed later."""
    measure = False
    gid = None
    selected = None  # aria2's file numbers (1-based) to download; None = not chosen yet
    files = ()       # [{index, path, size, done}] once the torrent's info is known
    reselect = False # choice changed while downloading: apply it

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.chosen = threading.Event()

    def choose(self, indices):
        """From the window's Files tab."""
        self.selected = sorted(set(indices))
        if self.chosen.is_set():
            self.reselect = True  # already downloading: the loop pauses, applies, continues
        self.chosen.set()

    def _read_files(self):
        found = aria2("getFiles", self.gid)
        # Where aria2 really writes: the torrent's own name is its author's to choose ("..\\..", "C:\\x", "\\\\server\\share"),
        # and Remove with files deletes what dest names.
        root = os.path.abspath(self.folder)
        rel = [os.path.relpath(os.path.abspath(f["path"]), root) if f.get("path") and
               os.path.splitdrive(os.path.abspath(f["path"]))[0].lower() == os.path.splitdrive(root)[0].lower() else ".." for f in found]
        if any(p.split(os.sep)[0] in ("..", ".") for p in rel):
            aria2("forceRemove", self.gid)
            self.gid = None
            raise IOError("This torrent wants to write outside your download folder, so FastDL refused it.")
        self.files = [{"index": int(f["index"]), "size": int(f["length"]), "done": int(f["completedLength"]), "path": p}
                      for f, p in zip(found, rel)]
        if rel:
            self.name = rel[0].split(os.sep)[0]
            self.dest = os.path.join(self.folder, self.name)

    def _start_files(self):
        """The torrent's info is in, its download is paused: ask which files (if several), then go."""
        self._read_files()
        if self.selected is None and len(self.files) > 1:
            self.phase = "Choose the files you want (Files tab), then press Start Download"
            open_progress(self.id)
            while not self.chosen.wait(0.5):
                if self.stop.is_set():
                    return False
            self.phase = ""
        if self.selected is None:
            self.selected = [f["index"] for f in self.files]
        self.chosen.set()
        aria2("changeOption", self.gid, {"select-file": ",".join(map(str, self.selected))})
        aria2("unpause", self.gid)
        return True

    def _apply_selection(self):
        """A paused download is the only kind aria2 lets you change the files of: pause, change, carry on."""
        self.reselect = False
        aria2("forcePause", self.gid)
        for _ in range(40):
            if aria2("tellStatus", self.gid, ["status"])["status"] == "paused":
                break
            time.sleep(0.25)
        aria2("changeOption", self.gid, {"select-file": ",".join(map(str, self.selected))})
        aria2("unpause", self.gid)

    def _run(self):
        start_aria2()
        sent_limit = None  # what aria2 was told; a re-added torrent (new gid) needs it again
        if self.gid:
            try:
                aria2("unpause", self.gid)
            except IOError:
                self.gid = None  # aria2 restarted, add again (it resumes from the files on disk)
        if not self.gid:
            # pause-metadata: a magnet's (or .torrent link's) real download waits paused for the file choice
            # bt-remove-unselected-file: files you didn't pick don't stay behind as full-size placeholders
            opts = {"dir": self.folder, "pause-metadata": "true", "bt-remove-unselected-file": "true"}
            if self.selected:
                opts["select-file"] = ",".join(map(str, self.selected))
            data = None
            if os.path.isfile(self.url):  # a .torrent file picked from disk (saved under TORRENT_DIR)
                with open(self.url, "rb") as f:
                    data = f.read()
            elif self.url.startswith(("http://", "https://")):
                data = torrent_bytes(self.url, self.given)
            if data is None or not is_private(data):  # magnet, or a public .torrent: add public trackers
                opts["bt-tracker"] = ",".join(trackers())
            if data is not None:
                self.gid = aria2("addTorrent", base64.b64encode(data).decode(), [], {**opts, "pause": "true"})
            else:
                self.gid = aria2("addUri", [self.url], opts)
        while True:
            s = aria2("tellStatus", self.gid)
            if s.get("followedBy"):  # magnet finished fetching metadata, the real download is a new gid
                self.gid, sent_limit = s["followedBy"][0], None
                continue
            if s["status"] == "paused" and (s.get("bittorrent") or {}).get("info") and not self.stop.is_set():
                if not self._start_files():
                    return  # paused by the user while choosing
                continue
            if self.reselect:
                self._apply_selection()
                continue
            if (s.get("bittorrent") or {}).get("info"):
                self._read_files()  # per-file progress for the Files tab
            self.size = int(s["totalLength"]) or None
            if self.size and not getattr(self, "_space_checked", False):
                self._check_space(self.size)
                self._space_checked = True
            self.done, self.speed = int(s["completedLength"]), int(s["downloadSpeed"])
            self.active, self.ranged = int(s["connections"]), True
            if sent_limit != self.limit:  # speed limiter, live: aria2 takes it per download
                aria2("changeOption", self.gid, {"max-download-limit": str(self.limit or 0)})
                sent_limit = self.limit
            self.phase = "" if self.size else "Fetching torrent info from peers..."
            self.workers = [{"n": 1, "got": self.done, "via": None,
                             "info": f"BitTorrent: {self.active} peers, {s.get('numSeeders', 0)} seeders"}]
            if s["status"] == "complete":
                # aria2 reports 0 bytes per file once a torrent has stopped: it said complete, so the chosen ones are
                self.files = [{**f, "done": f["size"] if f["index"] in (self.selected or ()) else f["done"]} for f in self.files]
                return
            if s["status"] in ("error", "removed"):
                raise IOError(s.get("errorMessage") or s["status"])
            if self.stop.is_set():
                aria2("forcePause", self.gid)
                return
            time.sleep(0.5)


_extractors = None


_KNOWN_VIDEO_DOMAINS = {
    "youtube.com", "youtu.be", "vimeo.com", "dailymotion.com", "bilibili.com",
    "tiktok.com", "twitch.tv", "facebook.com", "fb.watch", "instagram.com",
    "twitter.com", "x.com", "reddit.com", "ok.ru", "vk.com", "rumble.com",
    "soundcloud.com", "streamable.com", "ted.com", "kick.com", "loom.com",
}


def is_video_site(url):
    global _extractors
    host = site_of(url)
    if any(host == d or host.endswith("." + d) for d in _KNOWN_VIDEO_DOMAINS):
        return True
    # Direct file links (.zip, .exe, .iso, .mp4, .pdf, ...) never need yt-dlp's ~1800 site extractors (~1-2 s + 50 MB RAM)
    if looks_like_file(url):
        return False
    try:
        import yt_dlp
    except ImportError:
        return False
    if _extractors is None:
        _extractors = [ie for ie in yt_dlp.extractor.gen_extractor_classes() if ie.ie_key() != "Generic"]
    return any(ie.suitable(url) for ie in _extractors)


def _stream_headers(base_headers, stream):
    """Build standard CDN request headers for a sniffed stream: strip page cookies, and honor the stream's own
    requesting frame Referer/Origin when present (needed by embedded HLS/DASH players)."""
    hdr = {k: v for k, v in (base_headers or {}).items() if k.lower() != "cookie"}
    if isinstance(stream, dict):
        if str(stream.get("referer", "")).startswith(("http://", "https://")):
            hdr["Referer"] = str(stream["referer"])
        if str(stream.get("origin", "")).startswith(("http://", "https://")):
            hdr["Origin"] = str(stream["origin"])
    return hdr


def make(url, folder=None, headers=None, kind=None, streams=(), title=None):
    """kind: 'torrent' / 'video' / 'page' from the extension, otherwise guessed from the link.
    'page' = video button: url is the page, streams are what the extension sniffed while it played."""
    if kind == "page":
        if is_video_site(url) or not streams:
            return Video(url, folder, headers)
        s = streams[0]  # extension sends manifests first, then the playing/biggest file
        if is_video_site(s.get("url", "")):
            return Video(s["url"], folder, headers_for(headers, url, s["url"]), title=title)
        hdr = _stream_headers(headers, s)
        return (Video if s["manifest"] else Download)(s["url"], folder, hdr, title=title)
    if kind == "torrent" or url.startswith("magnet:") or urllib.parse.urlparse(url).path.lower().endswith(".torrent"):
        return Torrent(url, folder, headers)
    if kind == "file" or (kind != "video" and looks_like_file(url)):
        return Download(url, folder, headers)  # direct link: no need to load yt-dlp's ~1800 site modules
    if kind == "video" or is_video_site(url):
        return Video(url, folder, headers)
    return Download(url, folder, headers)


def looks_like_file(url):
    """A link that ends in a known file type (.zip .exe .iso .pdf .mp4 ...): a file, never a video page."""
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower().lstrip(".")
    return any(ext in exts for exts in CAT_EXT.values()) or ext in ("bin", "dat", "img", "7z", "jar")


def detected_stream_items(streams):
    """Offer an actual playable source, never an individual HLS/DASH chunk."""
    sources = [s for s in streams if isinstance(s, dict) and str(s.get("url", "")).startswith(("http://", "https://"))
               and (s.get("manifest") or not (s.get("isSegment") or re.search(r"\.(?:ts|m4s)($|[?#])", s["url"], re.I)))
               and (s.get("manifest") or not is_video_site(s["url"]))]
    if not sources:
        return [{"format": None, "label": "Best quality", "size": None, "ext": "mp4"}]
    s = next((s for s in sources if s.get("manifest")), sources[0])
    item = {"format": None, "label": "Detected video stream", "size": s.get("size") or None,
            "ext": "mp4", "url": s["url"], "manifest": bool(s.get("manifest"))}
    if s.get("referer"):
        item["referer"] = s["referer"]
    if s.get("origin"):
        item["origin"] = s["origin"]
    return [item]


INFO_CACHE = {}  # url -> (when, yt-dlp's unprocessed result): the quality menu's extraction, kept for the download that follows
INFO_KEEP = 900  # seconds. Stream links stay valid for hours; this only has to outlive the Download File Info window


def extract_keeping(ydl, url):
    """ydl.extract_info(url, download=False) in two steps, so the extraction (the slow part: the page, the player, the
    signatures, 5-10 s) can be kept. Starting the download used to repeat all of it ("finding server" for 5 s)."""
    raw = ydl.extract_info(url, download=False, process=False)
    if isinstance(raw, dict) and raw.get("_type", "video") == "video" and raw.get("formats"):
        try:
            kept, now = copy.deepcopy(raw), time.monotonic()  # processing changes the result: keep a pristine copy
        except Exception:
            kept = None
        if kept is not None:
            for k in [k for k, v in INFO_CACHE.items() if now - v[0] > INFO_KEEP]:
                del INFO_CACHE[k]
            while len(INFO_CACHE) >= 8:
                del INFO_CACHE[next(iter(INFO_CACHE))]
            INFO_CACHE[url] = (now, kept)
    return ydl.process_ie_result(raw, download=False)


def recall_extraction(url):
    """The unprocessed extraction the quality menu made for this url a moment ago, or None."""
    hit = INFO_CACHE.get(url)
    if hit and time.monotonic() - hit[0] <= INFO_KEEP:
        return copy.deepcopy(hit[1])
    return None


FORMATS_CACHE = {}  # (page url, stream urls) -> (when, result): a slow lookup isn't repeated for 5 minutes
FORMATS_CACHE_MIN, FORMATS_CACHE_TTL = 0.5, 300  # seconds: cache lookups >= 0.5 s for 5 minutes
_FORMATS_LOCK = threading.Lock()
_FORMATS_INFLIGHT = {}  # key -> [Event, result_or_None]: deduplicate concurrent hover + click lookups


def warm_video_engine(delay=8.0):
    """Load yt-dlp and its ~1800 extractors after startup settles so the UI paints immediately without
    competing for disk/CPU, while still keeping the first video lookup fast."""
    if delay > 0:
        time.sleep(delay)
    try:
        is_video_site("https://example.com/")
    except Exception as e:
        print("video engine warm-up:", e)


def formats(url, headers=None, streams=(), title=None):
    """Quality menu for the video button. The same page asked again (hover, then click; or two tabs) gets the
    earlier answer or joins the in-flight lookup instead of spawning duplicate yt-dlp runs. Errors are never kept."""
    key = (url, tuple(sorted({str(s.get("url")) for s in streams if isinstance(s, dict) and not s.get("isSegment")})))
    wait_slot = None
    with _FORMATS_LOCK:
        hit = FORMATS_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < FORMATS_CACHE_TTL:
            return hit[1]
        existing = _FORMATS_INFLIGHT.get(key)
        if existing is not None:
            wait_slot = existing
        else:
            slot = [threading.Event(), None]
            _FORMATS_INFLIGHT[key] = slot
    if wait_slot is not None:
        wait_slot[0].wait(timeout=45)
        if wait_slot[1] is not None:
            return wait_slot[1]
        # In-flight lookup failed or produced nothing: fall through to a fresh lookup
        return _formats(url, headers, streams, title)
    began = time.monotonic()
    result = None
    try:
        result = _formats(url, headers, streams, title)
        if not result.get("error") and result.get("items") and time.monotonic() - began >= FORMATS_CACHE_MIN:
            with _FORMATS_LOCK:
                now = time.monotonic()
                for k in [k for k, v in FORMATS_CACHE.items() if now - v[0] >= FORMATS_CACHE_TTL]:
                    del FORMATS_CACHE[k]
                FORMATS_CACHE[key] = (now, result)
        return result
    finally:
        with _FORMATS_LOCK:
            slot[1] = result
            slot[0].set()
            if _FORMATS_INFLIGHT.get(key) is slot:
                del _FORMATS_INFLIGHT[key]


def _formats(url, headers=None, streams=(), title=None):
    """Quality menu for the video button, IDM style: one entry per resolution, best stream for each,
    plus audio only. Each entry's 'format' is a yt-dlp format selector the download then uses."""
    result = {"title": title or "", "folder": DEFAULT_FOLDER, "items": []}
    if not is_video_site(url) and streams:  # a page yt-dlp doesn't know, but the extension saw it play
        embed = next((s for s in streams if is_video_site(s.get("url", ""))), None)
        if embed:
            try:
                import yt_dlp
                hdr = headers_for(headers, url, embed["url"])  # another site's player: the page's cookies aren't its business
                with yt_dlp.YoutubeDL(ytdlp_opts({"quiet": True, "noplaylist": True, "socket_timeout": 8, "retries": 0, "extractor_retries": 0, "http_headers": hdr}, hdr)) as ydl:
                    info = extract_keeping(ydl, embed["url"])
                result["title"] = info.get("title") or result["title"]
                result["items"] = quality_items(info, probe_sizes=True) + subtitle_items(info)
                return result
            except Exception:
                pass
        manifest = next((s for s in streams if s.get("manifest")), None)
        if manifest:
            try:
                import yt_dlp
                hdr = _stream_headers(headers, manifest)
                with yt_dlp.YoutubeDL(ytdlp_opts({"quiet": True, "socket_timeout": 8, "retries": 0, "extractor_retries": 0, "http_headers": hdr}, hdr)) as ydl:
                    info = extract_keeping(ydl, manifest["url"])
                found = quality_items(info, probe_sizes=True)
                if len(found) > 1 or (found and found[0]["format"]):
                    meta = {"url": manifest["url"], "manifest": True,
                            **({"referer": manifest["referer"]} if manifest.get("referer") else {}),
                            **({"origin": manifest["origin"]} if manifest.get("origin") else {})}
                    result["items"] = [{**it, **meta} for it in found]
                    return result
            except Exception as e:
                if re.search(r" DRM ", str(e)):
                    result["error"] = friendly_error(e)
        result["items"] = detected_stream_items(streams)
        return result
    try:
        import yt_dlp
        opts = ytdlp_opts({"quiet": True, "noplaylist": True, "socket_timeout": 8, "retries": 0, "extractor_retries": 0, "http_headers": headers or {}}, headers)

        def run_extract(use_opts):
            got = None
            if site_of(url) in ("youtube.com", "youtu.be"):
                # The HLS manifest is one more round trip (1-2 s) and adds no quality FastDL would download: direct (http)
                # formats are what it prefers. Videos that have none (live streams) get the full lookup below.
                try:
                    with yt_dlp.YoutubeDL({**use_opts, "extractor_args": {"youtube": {"skip": ["hls"]}}}) as ydl:
                        got = extract_keeping(ydl, url)
                    if not any(f.get("protocol") in ("http", "https") and f.get("vcodec") not in (None, "none") for f in got.get("formats") or []):
                        got = None
                except Exception as e:
                    if not re.search(r"format|live|premiere", str(e), re.I):
                        raise
            if got is None:
                with yt_dlp.YoutubeDL(use_opts) as ydl:
                    got = extract_keeping(ydl, url)
            return got

        try:
            info = run_extract(opts)
        except Exception as e:
            if opts.get("cookiesfrombrowser") and _cookie_db_error(e):
                print("browser cookie database locked, retrying lookup without cookiesfrombrowser:", e)
                info = run_extract({k: v for k, v in opts.items() if k != "cookiesfrombrowser"})
            else:
                raise
    except Exception as e:
        result["error"] = friendly_error(e)[:300]
        result["items"] = [] if "DRM" in result["error"] else detected_stream_items(streams)
        return result
    result["title"] = info.get("title") or result["title"]
    result["items"] = quality_items(info, probe_sizes=True) + subtitle_items(info)
    return result


from fastdl_quality import format_size, probe_quality_sizes, quality_items, subtitle_items  # the quality menu's items


def browse(start):
    """Windows' own "choose folder" window for the dialog's ... button. Via PowerShell, because inside
    FastDL.exe there is no separate Python to run a Tk dialog in. The start folder goes in through the
    environment, so no path can break the command."""
    ps = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms;"
          "$top = New-Object System.Windows.Forms.Form -Property @{TopMost = $true};"
          "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
          "$f.Description = 'Save to'; $f.SelectedPath = $env:FASTDL_START;"
          "if ($f.ShowDialog($top) -eq 'OK') { [Console]::Out.Write($f.SelectedPath) }")
    try:
        r = subprocess.run([POWERSHELL, "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True,
                           encoding="utf-8", timeout=600, env={**os.environ, "FASTDL_START": start},
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return os.path.normpath(r.stdout.strip()) if r.stdout.strip() else None


class _LinkParser(html.parser.HTMLParser):
    """Every link and media source in a page (a href, img src/srcset, video, audio, source, embed)."""
    def __init__(self):
        super().__init__()
        self.links, self.base = [], None

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if not v:
                continue
            if tag == "base" and k == "href":
                self.base = v
            elif k in ("href", "src", "data-src"):
                self.links.append(v)
            elif k == "srcset":
                self.links += [part.split()[0] for part in v.split(",") if part.split()]


PAGE_EXT = {"", "html", "htm", "shtml", "xhtml", "php", "asp", "aspx", "jsp", "cgi", "css", "js", "json", "xml", "rss"}
IMAGE_EXT = ("jpg", "jpeg", "png", "gif", "webp", "svg", "bmp", "ico", "avif", "tif", "tiff")


def grab_links(url, headers):
    """Site grabber: the files a web page links to (pdf, zip, images, videos ...), for you to pick from.
    ponytail: this one page as the server sends it; links a page only adds later with JavaScript aren't seen."""
    with urllib.request.urlopen(urllib.request.Request(url, headers={**UA, **headers}), timeout=30) as r:
        if r.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
            raise ValueError("That link is a file, not a web page: add it with Add URL instead.")
        base = r.geturl()
        p = _LinkParser()
        charset = r.headers.get_content_charset() or "utf-8"
        total = 0
        while chunk := r.read(65536):
            total += len(chunk)
            p.feed(chunk.decode(charset, "replace"))
            if total >= 5_000_000:
                break
    base = urllib.parse.urljoin(base, p.base or "")
    seen, out = set(), []
    for link in p.links:
        u = urllib.parse.urljoin(base, link.strip()).split("#")[0]
        name = os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(u).path))
        ext = os.path.splitext(name)[1].lower().lstrip(".")
        if not u.startswith(("http://", "https://")) or u in seen or ext in PAGE_EXT or len(ext) > 5:
            continue
        seen.add(u)
        out.append({"url": u, "name": clean(name), "ext": ext, "cat": "Images" if ext in IMAGE_EXT else category_of(name)})
    return out[:2000]


STATE_FILE = os.path.join(HOME, "downloads.json")
TORRENT_DIR = os.path.join(HOME, "torrents")  # copies of uploaded .torrent files


def save_torrent(data_b64, name):
    """Keep an uploaded .torrent file, so the download can resume after a restart. Returns its path."""
    data = base64.b64decode(data_b64, validate=True)
    if not data.startswith(b"d") or len(data) > 20_000_000:  # a .torrent is a bencoded dictionary
        raise ValueError("not a .torrent file")
    os.makedirs(TORRENT_DIR, exist_ok=True)
    stem = clean(os.path.splitext(name or "")[0]) or "download"
    path = free_name(os.path.join(TORRENT_DIR, stem + ".torrent"))
    with open(path, "wb") as f:
        f.write(data)
    return path
SAVED = ("id", "url", "folder", "given", "title", "dest", "name", "size", "done", "status", "error", "added", "conns", "format", "desc",
         "limit", "on_done", "mirrors", "scheduled", "category", "selected", "expired", "post", "checksum", "verified", "source", "files")
BUILTIN_CATS = ("Video", "Music", "Documents", "Compressed", "Programs", "Other")
CAT_EXT = {
    "Video": ("mp4", "mkv", "webm", "avi", "mov", "flv", "m4v", "wmv", "3gp", "ts", "vtt", "srt", "ttml"),
    "Music": ("mp3", "m4a", "aac", "flac", "wav", "ogg", "opus", "wma"),
    "Documents": ("pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "odt", "ods", "rtf", "epub"),
    "Compressed": ("zip", "rar", "7z", "tar", "gz", "bz2", "xz", "tgz"),
    "Programs": ("exe", "msi", "apk", "dmg", "iso", "deb", "rpm", "appx", "msix"),
}


def category_of(filename):
    ext = os.path.splitext(filename or "")[1].lower().lstrip(".")
    return next((c for c, exts in CAT_EXT.items() if ext in exts), "Other")


def cat_folder(cat):
    """Where a category saves: the remembered path, else Downloads\\<category> like IDM (Other: Downloads)."""
    remembered = (settings().get("cat_paths") or {}).get(cat)
    return remembered or (DEFAULT_FOLDER if cat == "Other" else os.path.join(DEFAULT_FOLDER, clean(cat) or "Other"))


def categories():
    return list(BUILTIN_CATS) + [c for c in settings().get("categories", []) if c not in BUILTIN_CATS]
ON_DONE = ("nothing", "open", "folder", "sleep", "shutdown")
HASHES = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}  # told apart by length


_HASH_RE = re.compile(r"[0-9a-fA-F]+")


def parse_checksum(text):
    """The hash in whatever was pasted ("SHA256: AB12...", "ab12...  file.zip"); "" for nothing, None if no hash."""
    text = str(text or "").strip()
    if not text:
        return ""
    found = [h for h in _HASH_RE.findall(text) if len(h) in HASHES]
    return found[0].lower() if found else None


def verify(d):
    """Compare the finished file with the checksum the site lists. A mismatch = damaged or not the same file."""
    if not d.checksum or not d.dest or not os.path.isfile(d.dest):
        return
    d.verified, d.phase = None, f"Checking {HASHES[len(d.checksum)].upper()}..."
    h = hashlib.new(HASHES[len(d.checksum)])
    try:
        with open(d.dest, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
    finally:
        d.phase = ""
    d.verified = h.hexdigest() == d.checksum
    d.error = None if d.verified else ("Checksum does not match: the file is damaged or isn't the one the site lists. "
                                       "Delete it (with the file) and download it again.")
HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d$")
SCHEDULE_DEFAULT = {"enabled": False, "start": "02:00", "stop": "07:00", "days": list(range(7))}


def scheduler():
    """IDM-style scheduler: at the start time every scheduled download starts; at the stop time
    (optional) they pause, and carry on at the next start. Checked every 15 s."""
    last = time.time()
    while True:
        time.sleep(15)
        now = time.time()
        s = settings().get("schedule") or {}
        if s.get("enabled"):
            days = s.get("days", range(7))
            began, ended = crossed(s.get("start"), days, last, now), crossed(s.get("stop"), days, last, now)
            if began and ended:
                pass  # the PC slept through the whole window: starting only to stop again would be silly
            elif began:
                M.run_schedule(True)
            elif ended:
                M.run_schedule(False)
        last = now


def crossed(hhmm, days, t0, t1):
    """Did the clock pass hh:mm, on one of the chosen weekdays, between t0 and t1? Because it looks at the whole
    span since the last check, a start time that went by while the PC slept still fires when it wakes up
    (and starting FastDL at 15:00 doesn't fire a 02:00 start that went by long before)."""
    if not hhmm or not HHMM.match(str(hhmm)):
        return False
    h, m = int(hhmm[:2]), int(hhmm[3:])
    today = datetime.date.fromtimestamp(t1)
    for day in (today - datetime.timedelta(days=1), today):  # longer gaps: only the latest of each counts
        at = time.mktime((day.year, day.month, day.day, h, m, 0, 0, 0, -1))
        if t0 < at <= t1 and day.weekday() in days:
            return True
    return False


def power(action):
    """Put Windows to sleep or shut it down. Shutdown waits 60 s: Windows shows a warning and FastDL a Cancel button."""
    if action == "shutdown":
        subprocess.run([os.path.join(SYSTEM32, "shutdown.exe"), "/s", "/t", "60", "/c", "FastDL: downloads finished, shutting down in 60 seconds."])
    elif action == "sleep":
        # ponytail: Windows hibernates instead when hibernation is switched on; fine for "PC off when done"
        subprocess.run([os.path.join(SYSTEM32, "rundll32.exe"), "powrprof.dll,SetSuspendState", "0,1,0"])


class Manager:
    def __init__(self, path=None):
        self.items, self.lock, self.path, self._saved, self.dirty = {}, threading.Lock(), path, None, True
        self.power_pending, self.power_note = None, ""  # sleep/shutdown waiting for the other downloads

    def get(self, did, default=None):
        with self.lock:
            return self.items.get(did, default)

    def all(self):
        with self.lock:
            return list(self.items.values())

    def contains(self, did):
        with self.lock:
            return did in self.items

    def save(self):
        """Write the list (only if it changed). Cookies are kept too, so logged-in downloads can resume."""
        if not self.path:
            return
        with self.lock:
            busy = any(d.status in ("downloading", "queued") for d in self.items.values())
            if not busy and not self.dirty:
                return
            rows = [{"kind": type(d).__name__.lower(), **{k: getattr(d, k) for k in SAVED}}
                    for d in self.items.values()]
            self.dirty = False
        data = json.dumps(rows, ensure_ascii=False)
        if data == self._saved:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(self.path + ".tmp", self.path)  # atomic: a crash never leaves half a list
        self._saved = data

    def autosave(self):
        while True:
            time.sleep(2)
            try:
                self.save()
            except OSError:
                pass  # disk hiccup: try again next round

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                rows = json.load(f)
        except FileNotFoundError:
            return
        except ValueError:  # corrupt list: keep it for inspection, start empty rather than crash
            os.replace(self.path, self.path + ".bad")
            return
        kinds = {"download": Download, "video": Video, "torrent": Torrent}
        with self.lock:
            for r in rows:
                d = kinds.get(r.get("kind"), Download)(r["url"], r.get("folder") or DEFAULT_FOLDER, r.get("given"), title=r.get("title"))
                for k in SAVED:
                    if k not in ("given", "title") and k in r:
                        setattr(d, k, r[k])
                if d.error:
                    d.error = friendly_error(IOError(d.error))  # lists saved before plain-language errors
                if d.status in ("downloading", "queued"):
                    d.status = "queued"  # was running when the app closed: carry on (resume files are on disk)
                elif d.status == "done" and d.dest and not isinstance(d, Torrent) and os.path.isfile(d.dest):
                    d.size = d.done = os.path.getsize(d.dest)  # trust the finished file over the last progress tick
                if isinstance(d, Torrent) and d.dest and not direct_child(d.folder, d.dest):
                    d.dest = None  # saved by a version that believed the torrent's own name
                self.items[d.id] = d
            self.dirty = True
        self.kick()

    def add(self, url, folder, headers, kind=None, streams=(), title=None, later=False, conns=None,
            format=None, desc="", filename=None, mirrors=(), post=None, response=None, source=""):
        d = make(url, folder, headers, kind, streams, title)
        d.conns, d.format, d.desc = conns or CONNS, format, desc
        d.source = source if type(d) is Download else ""
        d.post, d._response = post, response  # form download: set before it can start
        d.mirrors = [m for m in mirrors if m != d.url] if type(d) is Download else []  # mirrors: plain files only
        if filename:  # "Save As" from the dialog wins over the site's title
            # a video's extension comes from the streams yt-dlp joins; a plain file keeps the name as typed
            d.title = filename if type(d) is Download else os.path.splitext(filename)[0]
        with self.lock:
            for old in self.items.values():
                if old.url == d.url and old.status in ("queued", "downloading"):
                    return old
            if later:
                d.status, d.scheduled = "paused", True  # "Download later": waits for the scheduler (or Resume)
            self.items[d.id] = d
            self.dirty = True
        self.kick()
        if SYNC is not None:
            SYNC.note_download_changed()
        return d

    def kick(self):
        with self.lock:
            free = MAX_ACTIVE - sum(d.status == "downloading" for d in self.items.values())
            for d in self.items.values():
                if free <= 0:
                    break
                if d.status == "queued":
                    d.status = "downloading"
                    d.stop.clear()
                    self.dirty = True
                    free -= 1
                    threading.Thread(target=self._go, args=(d,), daemon=True).start()

    def _go(self, d):
        try:
            d.run()
            self.dirty = True
            if d.status == "done":
                if isinstance(d, Torrent):  # its own files: the folder can hold others too
                    for f in d.files or ():
                        if os.path.isfile(p := os.path.join(d.folder, f["path"])):
                            mark_from_internet(p)
                else:
                    mark_from_internet(d.dest, d.url)
                verify(d)
                if options()["scan_done"] and not defender_scan(d.dest):
                    # never "open when done" a flagged file; Defender has quarantined it already
                    d.status, d.error = "error", "Windows Defender found a threat in this file and removed it."
                    notify("Threat found and removed", d.name or d.url)
                else:
                    if getattr(d, "post_convert", None) == "mp3" and d.dest and os.path.isfile(d.dest):
                        try:
                            ff = find_tool("ffmpeg")
                            if ff:
                                d.phase = "Converting to MP3..."
                                res = fastdl_tools.convert_media(d.dest, ff, preset="mp3", bitrate="320k")
                                old_dest = d.dest
                                d.dest, d.name, d.size = res["output"], res["name"], res["size"]
                                d.done = res["size"]
                                d.phase = ""
                                if old_dest != d.dest and os.path.isfile(old_dest):
                                    try:
                                        os.remove(old_dest)
                                    except OSError:
                                        pass
                        except Exception as ce:
                            d.phase = ""
                            print("post-convert mp3 failed:", ce)
                    want_ext = getattr(d, "auto_extract", None)
                    if want_ext is None:
                        want_ext = bool(options().get("auto_extract"))
                    if want_ext and d.dest and fastdl_tools.is_archive(d.dest):
                        try:
                            d.phase = "Extracting archive..."
                            del_arc = getattr(d, "delete_archive", None)
                            if del_arc is None:
                                del_arc = bool(options().get("delete_archive"))
                            res = fastdl_tools.extract_archive(
                                d.dest, password=getattr(d, "extract_password", None), delete_after=bool(del_arc),
                            )
                            mark_from_internet(res["folder"], d.url)
                            d.extracted_to = res["folder"]
                            d.extract_error = None
                            d.phase = f"Extracted {res['files']} file{'s' if res['files'] != 1 else ''}"
                            notify("Archive extracted", f"{d.name} → {os.path.basename(res['folder'])} ({res['files']} files)")
                        except Exception as ee:
                            d.extract_error = str(ee)
                            d.phase = ""
                            print("auto-extract failed:", ee)
                    self.finished(d)
        except Exception as e:  # e.g. antivirus holding the new file while it is checksummed: never stall the queue over it
            print("after-download step failed:", e)
        finally:
            self.kick()
            self.power_check()
            if SYNC is not None:
                SYNC.note_download_changed()

    def finished(self, d):
        """Options on completion."""
        notify("Download complete", d.name or d.url)
        if os.name == "nt":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        try:
            if d.on_done == "open" and d.dest and hasattr(os, "startfile"):
                os.startfile(d.dest)
            elif d.on_done == "folder":
                self.folder(d)
        except OSError:
            pass  # file moved or no app for this type: nothing to open
        if d.on_done in ("sleep", "shutdown"):
            self.power_pending = d.on_done

    def power_check(self):
        """Sleep / shut down only once nothing is downloading or waiting, so no other download gets cut off."""
        with self.lock:
            busy = any(x.status in ("downloading", "queued") for x in self.items.values())
        if self.power_pending and not busy:
            action, self.power_pending = self.power_pending, None
            self.power_note = "Shutting down in 60 seconds" if action == "shutdown" else ""
            power(action)

    def cancel_power(self):
        self.power_pending = None
        if self.power_note:
            subprocess.run([os.path.join(SYSTEM32, "shutdown.exe"), "/a"])  # abort the 60-second shutdown
            self.power_note = ""

    def options(self, d, limit=None, on_done=None, scheduled=None):
        if limit is not None:
            d.limit = limit
        if on_done is not None:
            d.on_done = on_done
        if scheduled is not None:
            d.scheduled = scheduled
        self.dirty = True

    def match_expired(self, url, headers):
        """IDM's "refresh download address": a download whose link expired, and the browser now hands over
        the same file again (same size and type) with a fresh link: continue that one instead of starting over."""
        with self.lock:
            waiting = [d for d in self.items.values() if d.expired and type(d) is Download and d.status != "done"]
        if not waiting:
            return None
        try:
            _, name, size, _ = probe(url, {**UA, **headers})
        except Exception:
            return None
        ext = os.path.splitext(name)[1].lower()
        for d in waiting:
            if size and d.size == size and os.path.splitext(d.name or "")[1].lower() == ext:
                d.url, d.given = url, {**headers_for(d.given, d.url, url), **headers}
                d.headers, d.expired, d.error = {**UA, **d.given}, False, None
                self.dirty = True
                self.resume(d)
                return d
        return None

    def run_schedule(self, start):
        """Scheduler fired (or Start now / Stop now): start, or pause, every scheduled download."""
        for d in self.all():
            if not d.scheduled:
                continue
            if start and d.status in ("paused", "error"):
                self.resume(d)
            elif not start and d.status in ("queued", "downloading"):
                self.pause(d)

    def pause(self, d):
        if d.status == "queued":
            d.status = "paused"
        d.stop.set()
        self.dirty = True

    def resume(self, d):
        if d.status in ("paused", "error"):
            d.status = "queued"
            self.dirty = True
            self.kick()

    def remove(self, d, files=False):
        """Take it off the list. files=False keeps .fdpart/.fdl, so re-adding the link resumes;
        files=True ("also delete the file") removes the file and every part it left behind."""
        d.stop.set()
        with self.lock:
            self.items.pop(d.id, None)
            self.dirty = True
        if SYNC is not None:
            SYNC.note_deleted(d.id)
        if files:
            threading.Thread(target=self._delete_files, args=(d,), daemon=True).start()

    @staticmethod
    def _delete_files(d):
        for _ in range(60):  # Windows can't delete a file a connection still holds open: let them stop first
            if d.status not in ("downloading", "queued"):
                break
            time.sleep(0.25)
        if isinstance(d, Torrent) and d.gid:
            try:
                aria2("forceRemove", d.gid)
                time.sleep(1)  # aria2 closes the torrent's files
            except Exception:
                pass
        if isinstance(d, Video):
            d._cleanup_work_folder()
        if not d.dest:
            return  # never got far enough to have a file
        # the file, its resume data (.fdpart .fdl), a video's stream parts (.f399.mp4 ...) and aria2's .aria2;
        # only names built from this download's own file name, nothing else in the folder
        paths = [d.dest, d.dest + ".aria2", *glob.glob(glob.escape(d.dest) + ".f*")]
        folders = []
        if isinstance(d, Torrent):
            # Only the torrent's own files, then the folders that leaves empty. A torrent called "Video" shares its folder
            # with everything else in Downloads\\Video: deleting the folder would take the user's other files along.
            if not direct_child(d.folder, d.dest):
                return
            root = os.path.abspath(d.folder)
            own = [os.path.abspath(os.path.join(root, f["path"])) for f in d.files or ()]
            own = [p for p in own if p.startswith(os.path.join(root, ""))]
            paths = [*own, d.dest + ".aria2", *([d.dest] if os.path.isfile(d.dest) else [])]
            for p in own:
                while (p := os.path.dirname(p)) != root:
                    folders.append(p)
        for p in paths:
            err = None
            for _ in range(10):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                    err = None
                    break
                except FileNotFoundError:
                    err = None
                    break
                except OSError as e:
                    err = e
                    time.sleep(0.1)
            if err and os.path.exists(p):
                print("could not delete", p, err)
        for p in sorted(set(folders), key=len, reverse=True):
            try:
                os.rmdir(p)  # refuses a folder that still holds something
            except OSError:
                pass

    def folder(self, d):
        if d.dest and hasattr(os, "startfile"):
            os.startfile(os.path.dirname(d.dest))


M = Manager()

OPTIONS_DEFAULT = {"conns": 8, "max_active": 3, "folder": "", "global_limit": 0, "multilink": True,
                   "ask_browser": True, "skip_smaller_mb": 0, "skip_types": "jpg jpeg png gif webp svg ico bmp",
                   "close_done": True, "dns_fallback": True, "proxy": "", "cookies_browser": "", "cookies_file": "",
                   "scan_done": False, "theme": "dark", "sync_enabled": True,
                   "auto_extract": False, "delete_archive": False}


def options():
    s = settings()
    return {**OPTIONS_DEFAULT, **{k: s[k] for k in OPTIONS_DEFAULT if k in s}, "autostart": s.get("autostart", True),
            "default_folder": os.path.join(os.path.expanduser("~"), "Downloads"), "version": APP_VERSION,
            "update_url": s.get("update_url") or UPDATE_URL}


def apply_options():
    """Options take effect at once: new downloads, the queue, the global speed limit, the links switch."""
    global CONNS, MAX_ACTIVE, DEFAULT_FOLDER, MULTILINK, DNS_FALLBACK
    o = options()
    DNS_FALLBACK = bool(o["dns_fallback"])
    CONNS, MAX_ACTIVE, MULTILINK, GLOBAL.limit = o["conns"], o["max_active"], o["multilink"], o["global_limit"]
    set_proxy(o["proxy"] if proxy_ok(o["proxy"]) else "")
    DEFAULT_FOLDER = o["folder"] or o["default_folder"]
    if aria_proc and aria_proc.poll() is None:  # torrents: aria2 keeps its own overall limit
        try:
            aria2("changeGlobalOption", {"max-overall-download-limit": str(GLOBAL.limit)})
        except Exception:
            pass
    M.kick()  # more downloads at once allowed: start waiting ones now


# inside FastDL.exe the bundled files are unpacked to sys._MEIPASS, not next to the program
UI_FILE = os.path.join(sys._MEIPASS if FROZEN else os.path.dirname(os.path.abspath(__file__)), "ui.html")


NATIVE_HOST = "com.fastdl.launcher"
EXTENSION_IDS = (
    "ncandpkokkmoafpomjemanhficndppjf",  # the extension loaded from the install folder: pinned by the "key" in extension/manifest.json
    # the Chrome Web Store and Edge Add-ons give their own listing a different ID: add each one here once it exists
)
BROWSERS = (r"Software\Google\Chrome", r"Software\Microsoft\Edge", r"Software\BraveSoftware\Brave-Browser")
FIREFOX_ID = "fastdl@usman-akram-2003.github.io"  # the Firefox extension's id (build.py puts it in its manifest)


def launch_cmd():
    """Command line that starts FastDL: the .exe, or pythonw + this script (no console window)."""
    if FROZEN:
        return f'"{sys.executable}"'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pyw if os.path.exists(pyw) else sys.executable}" "{os.path.abspath(__file__)}"'


SETTINGS_FILE = os.path.join(HOME, "settings.json")
SETTINGS_LOCK = threading.Lock()  # download threads write it too (learned connections per site)
_SETTINGS_CACHE = [None, None, None, {}]  # [path, mtime_ns, size, parsed_dict]


def settings(**changes):
    """Read the small settings file (mtime-cached in memory); with keyword args, update and save it first."""
    with SETTINGS_LOCK:
        path = SETTINGS_FILE
        try:
            st = os.stat(path)
            sig = (path, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = (path, None, None)
        if _SETTINGS_CACHE[0] == sig[0] and _SETTINGS_CACHE[1] == sig[1] and _SETTINGS_CACHE[2] == sig[2]:
            s = copy.deepcopy(_SETTINGS_CACHE[3])
        else:
            try:
                with open(path, encoding="utf-8") as f:
                    loaded = json.load(f)
                s = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError) as e:
                if changes and isinstance(e, OSError) and not isinstance(e, FileNotFoundError):
                    raise  # it exists but can't be read right now: saving over it would lose every other setting
                s = {}
            _SETTINGS_CACHE[:] = [sig[0], sig[1], sig[2], copy.deepcopy(s)]
        if changes:
            s.update(changes)
            os.makedirs(os.path.dirname(path) or HOME, exist_ok=True)
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(s, f, indent=2)
            for n in range(10):
                try:
                    os.replace(path + ".tmp", path)  # all or nothing, never half a file
                    break
                except PermissionError:  # an antivirus or backup has it open for a moment
                    if n == 9:
                        raise
                    time.sleep(0.05)
            try:
                st = os.stat(path)
                _SETTINGS_CACHE[:] = [path, st.st_mtime_ns, st.st_size, copy.deepcopy(s)]
            except OSError:
                _SETTINGS_CACHE[:] = [path, None, None, copy.deepcopy(s)]
        return s


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_autostart(on):
    """Start with Windows: quietly into the tray (--tray), per user, no admin."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, "FastDL", 0, winreg.REG_SZ, launch_cmd() + " --tray")
        else:
            try:
                winreg.DeleteValue(k, "FastDL")
            except FileNotFoundError:
                pass


def make_shortcuts():
    """Desktop + Start menu shortcuts, made once: if the user deletes them, they stay deleted."""
    ps = ("$s = New-Object -ComObject WScript.Shell;"
          "foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {"
          " $l = $s.CreateShortcut((Join-Path $dir 'FastDL.lnk')); $l.TargetPath = $env:FASTDL_EXE;"
          " $l.WorkingDirectory = Split-Path $env:FASTDL_EXE; $l.Description = 'FastDL download manager'; $l.Save() }")
    subprocess.run([POWERSHELL, "-NoProfile", "-Command", ps], env={**os.environ, "FASTDL_EXE": sys.executable},
                   capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


LOGO = os.path.join(os.path.dirname(UI_FILE), "assets", "logo.png")  # the FastDL logo (bundled in the .exe)


def app_icon(size=256):
    """The FastDL logo at any size: tray icon here, app/installer icon in build.py."""
    from PIL import Image
    return Image.open(LOGO).convert("RGBA").resize((size, size), Image.LANCZOS)


def launcher_ps(cmd):
    """What the extension's native host runs: start FastDL if nothing listens on its port, then answer the browser
    with FastDL's key as a native message (4-byte length + JSON). Only the extension can call a native host (the
    host manifest names it), and the key file is in this user's profile, so this is how the extension gets the key."""
    q = lambda s: s.replace("'", "''")
    # WMI starts FastDL as its own process: started directly, it would sit in the browser's job object
    # and be killed when the short-lived host script exits. Nothing but the reply may reach stdout.
    return (f"$c = New-Object Net.Sockets.TcpClient; try {{ $c.Connect('127.0.0.1', {PORT}); $up = $true }} catch {{ $up = $false }}; $c.Close(); "
            f"if (-not $up) {{ Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{q(cmd)}'}} | Out-Null }}; "
            f"$t = (Get-Content -LiteralPath '{q(TOKEN_FILE)}' -Raw).Trim(); "
            "$b = [Text.Encoding]::UTF8.GetBytes('{\"token\":\"' + $t + '\"}'); "
            "$o = [Console]::OpenStandardOutput(); $o.Write([BitConverter]::GetBytes([int]$b.Length), 0, 4); $o.Write($b, 0, $b.Length); $o.Flush()")


def register_launcher():
    """Let the browser extension start FastDL when it's closed (Chrome/Edge/Brave native messaging).
    Per user (HKCU), no admin. Re-written on every start, so moving FastDL.exe keeps it working."""
    if os.name != "nt":
        return
    import winreg
    ps = launcher_ps(launch_cmd())
    bat = os.path.join(HOME, "launch-fastdl.bat")
    manifest = os.path.join(HOME, "native-host.json")
    os.makedirs(HOME, exist_ok=True)
    encoded = base64.b64encode(ps.encode("utf-16-le")).decode()  # no quoting can break, spaces in paths are fine
    with open(bat, "w") as f:
        f.write(f"@echo off\n\"{POWERSHELL}\" -NoProfile -WindowStyle Hidden -EncodedCommand {encoded} 2>nul\n")  # stdout is the reply
    with open(manifest, "w") as f:
        json.dump({"name": NATIVE_HOST, "description": "Starts FastDL", "path": bat, "type": "stdio",
                   "allowed_origins": [f"chrome-extension://{i}/" for i in EXTENSION_IDS]}, f, indent=2)
    firefox = os.path.join(HOME, "native-host-firefox.json")  # Firefox names extensions by id, not origin
    with open(firefox, "w") as f:
        json.dump({"name": NATIVE_HOST, "description": "Starts FastDL", "path": bat, "type": "stdio",
                   "allowed_extensions": [FIREFOX_ID]}, f, indent=2)
    for browser, path in [(b, manifest) for b in BROWSERS] + [(r"Software\Mozilla", firefox)]:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{browser}\NativeMessagingHosts\{NATIVE_HOST}") as k:
            winreg.SetValue(k, "", winreg.REG_SZ, path)


UPDATE = {}  # newer version found: {"version", "url", "sha256", "notes"}; "state" while installing


def version_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4])


def same_version(a, b):
    """1.19 and 1.19.0.0 are the same."""
    a, b = version_tuple(a), version_tuple(b)
    return a + (0,) * (4 - len(a)) == b + (0,) * (4 - len(b))


def check_update():
    """Read latest.json from the update address; remember it if it's newer than this FastDL."""
    url = settings().get("update_url") or UPDATE_URL
    if not url.startswith("https://"):  # only over https: what we'd install must not be swappable on the way
        return None
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
        info = json.load(r)
    if re.fullmatch(r"\d+(\.\d+){1,3}", str(info.get("version"))) and version_tuple(info["version"]) > version_tuple(APP_VERSION) and str(info.get("url", "")).startswith("https://") \
            and re.fullmatch(r"[0-9a-f]{64}", str(info.get("sha256", "")).lower()):
        if not UPDATE or version_tuple(info["version"]) > version_tuple(UPDATE.get("version")):
            UPDATE.clear()
            UPDATE.update(version=str(info["version"]), url=info["url"], sha256=info["sha256"].lower(),
                          notes=str(info.get("notes", ""))[:500])
            notify("FastDL update available", f"Version {info['version']} is ready to install.")
        return UPDATE
    return None


PYPI = "https://pypi.org/pypi"
YTDLP_PACKAGES = (("yt-dlp", "yt_dlp"), ("yt-dlp-ejs", "yt_dlp_ejs"))  # the extractor, and its YouTube challenge solver
PYLIB_NEW = PYLIB + ".new"  # a downloaded yt-dlp waits here until the next start


def _pylib_version(module):
    """Version of [module] that FastDL would use: the pylib copy's, else the one inside FastDL.exe; "0" if unknown."""
    for folder in (PYLIB_NEW, PYLIB):
        for info in glob.glob(os.path.join(folder, module + "-*.dist-info")):
            return os.path.basename(info)[len(module) + 1:-len(".dist-info")]
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version(module.replace("_", "-"))
    except PackageNotFoundError:
        return "0"


def update_ytdlp():
    """Daily: the newest yt-dlp (and yt-dlp-ejs) from PyPI, no Python needed. YouTube breaks old yt-dlp versions every
    few weeks, and the copy frozen into FastDL.exe only changed with a FastDL release. Each wheel must match the
    SHA-256 PyPI publishes. It is staged in pylib.new and becomes pylib at the next start (install_staged_pylib), so a
    running FastDL never mixes two yt-dlp versions. Returns what was staged, e.g. ["yt-dlp 2026.11.20"]."""
    import zipfile
    wanted = []
    for package, module in YTDLP_PACKAGES:
        with urllib.request.urlopen(urllib.request.Request(f"{PYPI}/{package}/json", headers=UA), timeout=30) as r:
            meta = json.load(r)
        latest = str(meta["info"]["version"])
        wheel = next((u for u in meta["urls"] if u.get("packagetype") == "bdist_wheel" and u["filename"].endswith("-none-any.whl")), None)
        if wheel and version_tuple(latest) > version_tuple(_pylib_version(module)):
            wanted.append((package, module, latest, wheel))
    if not wanted:
        return []
    staging = PYLIB + ".staging"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    # keep what isn't being replaced (the other of the two packages), so pylib.new is complete on its own
    current = PYLIB_NEW if os.path.isdir(PYLIB_NEW) else PYLIB
    replaced = {module for _, module, _, _ in wanted}
    for name in os.listdir(current) if os.path.isdir(current) else []:
        if name.split("-")[0] not in replaced and name != ".complete":
            src = os.path.join(current, name)
            (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, os.path.join(staging, name))
    try:
        for package, module, latest, wheel in wanted:
            with urllib.request.urlopen(urllib.request.Request(wheel["url"], headers=UA), timeout=60) as r:
                data = r.read()
            if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
                raise IOError(f"{package} {latest}: the download doesn't match PyPI's checksum, not using it")
            root = os.path.realpath(staging)
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for member in z.namelist():
                    target = os.path.realpath(os.path.join(staging, member))
                    if os.path.commonpath((root, target)) != root:  # "../" in a member name: never write outside
                        raise IOError(f"{package} {latest}: unsafe file name in the download")
                z.extractall(staging)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)  # a refused or broken download leaves nothing behind
        raise
    open(os.path.join(staging, ".complete"), "w").close()
    shutil.rmtree(PYLIB_NEW, ignore_errors=True)
    os.replace(staging, PYLIB_NEW)
    return [f"{package} {latest}" for package, _, latest, _ in wanted]


def install_staged_pylib():
    """At start, before anything imports yt-dlp: a downloaded update (pylib.new) becomes pylib. Only the FastDL that
    owns the port calls this, so no running copy has its yt-dlp swapped underneath it."""
    if not os.path.isfile(os.path.join(PYLIB_NEW, ".complete")):
        return False
    old = PYLIB + ".old"
    shutil.rmtree(old, ignore_errors=True)
    try:
        if os.path.isdir(PYLIB):
            os.replace(PYLIB, old)
        os.replace(PYLIB_NEW, PYLIB)
    except OSError as e:
        print("yt-dlp update not applied yet:", e)
        return False
    shutil.rmtree(old, ignore_errors=True)
    use_pylib_overlay()
    return True


def _tools_busy():
    """A download may be running ffmpeg (joining a video) or aria2c (torrents): don't replace them under it."""
    return (aria_proc is not None and aria_proc.poll() is None) or any(d.status == "downloading" for d in M.all())


def update_tools():
    """Weekly: newer ffmpeg / aria2c / deno. Copies from winget through `winget upgrade`; FastDL's own copies (TOOLS_DIR)
    again from their official release when its published checksum changed. Postponed while a download runs.
    Returns what happened per tool."""
    if _tools_busy():
        return {"all": "postponed: a download is running"}
    done, recorded = {}, dict(settings().get("tool_sha") or {})
    for name, winget_id in WINGET_IDS.items():
        path = find_tool(name)
        if not path:
            continue  # not installed: fetched when first needed
        if os.path.normcase(os.path.abspath(path)).startswith(os.path.normcase(os.path.abspath(TOOLS_DIR))):
            url, want = TOOLS[name]
            if re.fullmatch(r"[0-9a-f]{64}", want):
                continue  # pinned to one release (aria2c): nothing newer to look for
            with urllib.request.urlopen(want, timeout=30) as r:
                published = parse_checksum(r.read().decode("utf-8", "replace"))
            if not published:
                continue
            if not recorded.get(name):
                recorded[name] = published  # first look: what is installed is taken as current
                settings(tool_sha=recorded)
                done[name] = "noted"
            elif published != recorded[name]:
                fetch_tool(name, replace=True)  # records the new checksum
                done[name] = "updated"
        elif "winget" in path.lower() and shutil.which("winget"):
            r = subprocess.run([shutil.which("winget"), "upgrade", "--id", winget_id, "-e", "--silent", "--accept-source-agreements",
                                "--accept-package-agreements", "--disable-interactivity"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            done[name] = "updated" if r.returncode == 0 else "up to date or not upgradable"
    return done


def update_checker():
    """A minute after start, then every 6 hours: FastDL itself; yt-dlp once a day; the helper programs once a week."""
    time.sleep(60)
    while True:
        try:
            check_update()
        except Exception as e:
            print("update check:", e)
        for job, every, key in ((update_ytdlp, 24 * 3600, "ytdlp_checked"), (update_tools, 7 * 24 * 3600, "tools_checked")):
            if not FROZEN or time.time() - float(settings().get(key) or 0) < every:
                continue  # from source (python fastdl.py) pip and winget are the developer's business
            try:
                result = job()
                if not (isinstance(result, dict) and "all" in result):  # postponed: try again in 6 hours
                    settings(**{key: time.time()})
                print(f"{job.__name__}:", result or "nothing new")
            except Exception as e:
                print(f"{job.__name__}:", e)
        time.sleep(6 * 3600)


def install_update():
    """Download the new installer, check it (update_problem), run it silently and step aside. The installer closes
    FastDL and restarts it."""
    import hashlib
    UPDATE["state"], UPDATE["error"] = "Downloading the update...", ""
    folder = os.path.join(HOME, "updates")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"FastDL-Setup-{UPDATE['version']}.exe")
    # FastDL's own engine: several connections (a plain single download took 107 s for 37 MB)
    dl = Download(UPDATE["url"], folder)
    dl.dest = path
    t = threading.Thread(target=dl.run, daemon=True)
    t.start()
    while t.is_alive():
        if dl.size:
            UPDATE["state"] = f"Downloading the update... {100 * dl.done // dl.size}%"
        t.join(0.5)
    if dl.status != "done":  # "error" (not "state"): the Update button stays, so it can be tried again
        UPDATE["state"], UPDATE["error"] = "", f"Couldn't download the update: {dl.error}"
        return
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    if h.hexdigest() != UPDATE["sha256"]:
        os.remove(path)
        UPDATE["state"], UPDATE["error"] = "", "The download didn't match the published file, so it was not installed."
        return
    problem = update_problem(path, UPDATE["version"])
    if problem:
        os.remove(path)
        UPDATE["state"], UPDATE["error"] = "", problem + " It was not installed."
        return
    UPDATE["state"] = "Installing... FastDL will restart."
    M.save()
    subprocess.Popen([path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    time.sleep(1)
    quit_app()  # free FastDL's files; the installer starts the new version when it's done


def update_problem(path, version):
    """Why this installer must not run, or None. Its SHA-256 only proves it is the file latest.json names, and both come
    from the same place. So: it must be the version announced (no older one passed off as new), and once a signed FastDL
    or a signed update has been seen, only the same publisher's signature will do, from then on."""
    if os.name != "nt" or not FROZEN:
        return None
    new = file_identity(path)
    if not same_version(new["version"], version):
        return f"The update says it is version {version}, but the file is {new['version'] or 'something else'}."
    own = file_identity(sys.executable)
    publisher = own["signer"] if own["status"] == "Valid" else settings().get("update_signer")
    if publisher and (new["status"] != "Valid" or new["signer"] != publisher):
        return "The update isn't signed by FastDL's publisher."
    if new["status"] == "Valid" and new["signer"]:
        settings(update_signer=new["signer"])
    return None


def file_identity(path):
    """{"status": Windows' verdict on the signature (Valid, NotSigned ...), "signer": who signed it, "version": the file's own}."""
    ps = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; $s = Get-AuthenticodeSignature -LiteralPath $env:F; "
          "$v = [Diagnostics.FileVersionInfo]::GetVersionInfo($env:F); "
          "@{status = [string]$s.Status; signer = [string]$s.SignerCertificate.Subject; "
          "version = \"$($v.FileMajorPart).$($v.FileMinorPart).$($v.FileBuildPart).$($v.FilePrivatePart)\"} | ConvertTo-Json -Compress")
    # started from PowerShell 7, FastDL inherits its module folders, and Windows PowerShell can't load the signature check from those
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    try:
        r = subprocess.run([POWERSHELL, "-NoProfile", "-Command", ps], capture_output=True, text=True, encoding="utf-8", env={**env, "F": path},
                           timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "UnknownError", "signer": "", "version": ""}


def signature_status(path):
    """Windows' verdict on a file's code signature: Valid, NotSigned, UnknownError ..."""
    return file_identity(path)["status"] if os.name == "nt" and FROZEN else "NotSigned"


WINDOW = None   # the app window, once open
TRAY = None     # the tray icon, once running
HIDDEN = False  # window hidden in the tray (closed with X, or started with Windows)


def show_window(splash=False):
    """Bring the app window to the front (tray, second launch, the video button's ? icon)."""
    global HIDDEN
    if WINDOW is None:
        webbrowser.open(app_url())
        return
    HIDDEN = False
    if splash:
        try:
            # Show the splash before WINDOW.show() so it covers the window on the very first visible frame.
            WINDOW.evaluate_js("window.showSplash && window.showSplash()")
        except Exception:
            pass
    WINDOW.show()     # pywebview also activates it
    WINDOW.restore()  # un-minimize
    # (no "on_top" trick: pywebview sets that from the calling thread, and WinForms hangs on it)
    try:
        WINDOW.evaluate_js("offerUpdate()")  # opened from the tray: a newer FastDL is offered every time
    except Exception:
        pass


BATCH_IMPORTS = {}
BATCH_LOCK = threading.Lock()


def batch_import(urls):
    """Validate browser links and open an editable review dialog, never downloads."""
    if not isinstance(urls, list) or not urls or len(urls) > 500:
        raise ValueError("Send between 1 and 500 links")
    unique = []
    for url in urls:
        if not isinstance(url, str) or len(url) > 8192 or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError("Every link must be an HTTP or HTTPS URL")
        try:
            parsed = urllib.parse.urlsplit(url)
            valid = parsed.scheme in ("http", "https") and bool(parsed.hostname)
            parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Every link must be an HTTP or HTTPS URL")
        if url not in unique:
            unique.append(url)
    text = "\n".join(unique)
    if WINDOW is not None:
        try:
            show_window()
            WINDOW.evaluate_js("openMulti(" + json.dumps(text) + ")")
            return {"ok": True, "count": len(unique), "window": "app"}
        except Exception:
            pass  # window not ready: retain the links for a browser review
    token = secrets.token_urlsafe(24)
    with BATCH_LOCK:
        now = time.monotonic()
        for key, (created, _) in list(BATCH_IMPORTS.items()):
            if now - created > 300:
                del BATCH_IMPORTS[key]
        while len(BATCH_IMPORTS) >= 20:
            del BATCH_IMPORTS[next(iter(BATCH_IMPORTS))]
        BATCH_IMPORTS[token] = (now, unique)
    webbrowser.open(app_url(f"?batch={token}"))
    return {"ok": True, "count": len(unique), "window": "browser"}


PROGRESS = {}  # download id -> its own progress window (like IDM's)


def progress_title(d):
    pct = f"{100 * d.done / d.size:.0f}% " if d.size and d.status != "done" else ""
    name = d.name or os.path.basename(urllib.parse.unquote(urllib.parse.urlparse(d.url).path)) or d.url  # name not known yet
    return (pct if d.status != "done" else "Complete · ") + name


def progress_titles():
    """'79% ubuntu.iso' in each progress window's title bar, like IDM. Own thread: works without the tray icon.
    Options > close finished windows: a finished download's window closes 10 s later; each window is
    a whole browser engine (WebView2, ~50-100 MB), so a pile of finished ones adds up."""
    done_at = {}
    while True:
        if not PROGRESS:
            time.sleep(1)
            continue
        close = options()["close_done"]
        for did, w in list(PROGRESS.items()):
            d = M.get(did)
            if not d:
                continue
            try:
                w.title = progress_title(d)
            except Exception:  # the window was just closed (WinForms: "disposed object"): forget it, keep going
                PROGRESS.pop(did, None)
                continue
            if d.status == "done" and close:
                if time.time() - done_at.setdefault(did, time.time()) >= 10:
                    close_progress(did)
                    done_at.pop(did, None)
            else:
                done_at.pop(did, None)
        time.sleep(1)


def open_progress(did):
    """IDM's per-download window: a separate Windows window showing ui.html in progress mode.
    Already open: bring it forward. No app window (browser fallback): False, the page shows it inline."""
    d = M.get(did)
    if WINDOW is None or not d:
        return False
    w = PROGRESS.get(did)
    if w:
        w.show()
        w.restore()
        return True
    import webview
    w = webview.create_window(progress_title(d), app_url(f"?progress={did}"),
                              width=700, height=610, min_size=(540, 460))
    w.events.closed += lambda: PROGRESS.pop(did, None)
    PROGRESS[did] = w
    return True


DIALOGS = {}  # dialog id -> what the browser asked to download, waiting in a Download File Info window


def open_dialog(spec):
    """IDM's "Download File Info": its own window, on top of the browser, before anything downloads.
    Returns its id, or None without an app window (the extension then shows its in-page dialog)."""
    if WINDOW is None:
        return None
    import webview
    did = uuid.uuid4().hex[:8]
    DIALOGS[did] = spec
    w = webview.create_window("Download File Info", app_url(f"?dialog={did}"),
                              width=800, height=360, resizable=False, on_top=True)
    spec["window"] = w
    w.events.closed += lambda: DIALOGS.pop(did, None)
    return did


def source_link(body):
    """The address the browser was redirected from, as the extension sends it ("" = there was no redirect)."""
    u = str(body.get("source") or "")
    return u if u.startswith(("http://", "https://")) else ""


def dialog_spec(body, headers, streams):
    """Name, size, type and category for the dialog, from the browser's request."""
    url, item, kind = str(body.get("url")), body.get("item") or {}, body.get("kind")
    spec = {"headers": headers, "streams": streams, "kind": kind, "format": None, "size": None, "page": url, "source": "",
            "size_approx": bool(item.get("size_approx"))}
    if str(item.get("sub_url", "")).startswith(("http://", "https://")):  # subtitles: a plain little file
        spec.update(url=item["sub_url"], kind="file", ext=str(item.get("ext") or "vtt"))
        name = f"{clean(body.get('title') or 'subtitles')}.{spec['ext']}"
    elif str(item.get("url", "")).startswith(("http://", "https://")):
        target = item["url"]
        # A detected source is the selected download, not the broken page extractor.
        stream_headers = dict(headers)
        if urllib.parse.urlsplit(target).hostname != urllib.parse.urlsplit(url).hostname:
            stream_headers = {k: v for k, v in stream_headers.items() if k.lower() not in ("cookie", "authorization")}
        if str(item.get("referer", "")).startswith(("http://", "https://")):
            stream_headers["Referer"] = str(item["referer"])
        if str(item.get("origin", "")).startswith(("http://", "https://")):
            stream_headers["Origin"] = str(item["origin"])
        spec.update(url=target, kind="video" if item.get("manifest") else "file", streams=(), headers=stream_headers,
                    format=item.get("format"), size=item.get("size"), ext=str(item.get("ext") or "mp4"))
        name = f"{clean(body.get('title') or 'video')}.{spec['ext']}"
    elif kind == "page":  # a video picked in the quality menu
        spec.update(url=url, format=item.get("format"), size=item.get("size"), ext=str(item.get("ext") or "mp4"))
        name = f"{clean(body.get('title') or 'video')}.{spec['ext']}"
    else:  # a file the browser was about to download: ask its server for name and size, like IDM does
        spec.update(url=url, kind="file", source=source_link(body))
        try:
            _, name, spec["size"], _ = probe(url, {**UA, **headers})
        except Exception:
            name = clean(os.path.basename(urllib.parse.urlparse(url).path)) or "download"
        spec["ext"] = os.path.splitext(name)[1].lstrip(".") or "file"
    spec["filename"] = name
    spec["category"] = "Music" if "audio only" in str(item.get("label", "")) else category_of(name)
    return spec


def close_progress(did):
    w = PROGRESS.pop(did, None)
    if w:
        try:
            w.destroy()
        except Exception:
            pass


DEFENDER = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Windows Defender", "MpCmdRun.exe")


def defender_scan(path):
    """Options > scan finished downloads: Windows Defender's command-line scan of the file (or a torrent's folder).
    False only when Defender reports a threat (exit code 2; it quarantines the file itself). No Defender (another
    antivirus took over), a failed or slow scan: True, the download stays as it was."""
    if os.name != "nt" or not path or not os.path.exists(path) or not os.path.isfile(DEFENDER):
        return True
    try:
        r = subprocess.run([DEFENDER, "-Scan", "-ScanType", "3", "-File", os.path.abspath(path)],
                           capture_output=True, timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return True
    return r.returncode != 2


def notify(title, text):
    """Windows notification from the tray icon, only while the window is hidden (else the window shows it)."""
    if TRAY and HIDDEN:
        try:
            TRAY.notify(text[:200], title)
        except Exception:
            pass  # notifications off in Windows settings: nothing to do


def on_close():
    """X on the window: hide to the tray, like IDM. Downloads keep going; Exit in the tray menu really quits."""
    global HIDDEN
    if TRAY is None:
        return True  # no tray icon (pystray missing): closing exits as before
    HIDDEN = True
    WINDOW.hide()
    if not settings().get("told_tray"):
        settings(told_tray=True)
        notify("FastDL is still running", "Downloads continue in the background. Open or exit FastDL from this icon.")
    return False  # cancel the close


def start_tray():
    """Tray icon: Open (double-click), Start with Windows, Exit; tooltip shows live speed."""
    global TRAY
    try:
        import pystray
    except ImportError:
        return

    def toggle_autostart(icon, item):
        on = not settings().get("autostart", True)
        settings(autostart=on)
        set_autostart(on)

    TRAY = pystray.Icon("FastDL", app_icon(64), "FastDL", pystray.Menu(
        pystray.MenuItem("Open FastDL", lambda: show_window(splash=True), default=True),
        pystray.MenuItem("Start with Windows", toggle_autostart, checked=lambda item: settings().get("autostart", True)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Exit", lambda: quit_app())))
    threading.Thread(target=TRAY.run, daemon=True).start()

    def tooltip():
        last_title = "FastDL"
        while True:
            busy = [d for d in M.all() if d.status == "downloading"]
            speed = sum(d.info()["speed"] for d in busy) if busy else 0
            title = f"FastDL - {len(busy)} downloading · {human(speed)}/s" if busy else "FastDL"
            if title != last_title:
                TRAY.title = title
                last_title = title
            time.sleep(2 if busy else 5)
    threading.Thread(target=tooltip, daemon=True).start()


def quit_app():
    """Exit (tray menu): save the list (running downloads resume next start) and stop; aria2 follows us out."""
    M.save()
    if TRAY:
        TRAY.visible = False  # don't leave a ghost icon in the tray
    # If an account check-in is mid-refresh, wait briefly so a rotated refresh token finishes saving to account.json.
    if ACCOUNT is not None:
        ACCOUNT.lock.acquire(timeout=3)
    os._exit(0)


_UI_BYTES, _UI_BYTES_GZ, _LOGO_BYTES = None, None, None


import fastdl_tools  # Playlist inspector, ffmpeg media converter/trimmer, safe archive extractor


def inspect_playlist(url):
    yt_opts = {**ytdlp_js_runtimes(), **ytdlp_auth()}
    o = options()
    if o.get("proxy") and o["proxy"].lower() != "none":
        yt_opts["proxy"] = o["proxy"]
    try:
        return fastdl_tools.inspect_playlist(url, ytdl_opts=yt_opts)
    except Exception as e:
        if yt_opts.get("cookiesfrombrowser") and _cookie_db_error(e):
            return fastdl_tools.inspect_playlist(url, ytdl_opts={k: v for k, v in yt_opts.items() if k != "cookiesfrombrowser"})
        raise


def queue_playlist(title, entries, folder="", preset="1080p", numbered=True, create_subfolder=True, later=False):
    if not isinstance(entries, list) or not entries:
        raise ValueError("Select at least one video from the playlist.")
    spec = fastdl_tools.PLAYLIST_PRESETS.get(str(preset or "1080p").lower()) or fastdl_tools.PLAYLIST_PRESETS["1080p"]
    base_folder = str(folder or "").strip() or cat_folder("Music" if spec.get("audio") else "Video")
    if folder_error(base_folder):
        raise ValueError(folder_error(base_folder))
    target_folder = os.path.join(base_folder, fastdl_tools.sanitize_filename(title, fallback="Playlist", maxlen=80)) if create_subfolder else base_folder
    os.makedirs(target_folder, exist_ok=True)
    total = len(entries)
    added = []
    for pos, item in enumerate(entries[:500], 1):
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u.lower().startswith(("http://", "https://")):
            continue
        idx = int(item.get("index") or pos)
        fname = fastdl_tools.playlist_item_filename(idx, max(total, idx), item.get("title") or f"Video {idx}", numbered=bool(numbered))
        d = M.add(u, target_folder, {}, "video", None, fname, bool(later), CONNS, spec["format"], "", fname)
        d.category = "Music" if spec.get("audio") else "Video"
        if spec.get("convert"):
            d.post_convert = spec["convert"]
        added.append(d.info())
    if not added:
        raise ValueError("No valid video URLs in selection.")
    return {"added": len(added), "folder": target_folder, "items": added}


def probe_download_media(did):
    d = M.get(did)
    if not d or d.status != "done" or not d.dest or not os.path.isfile(d.dest):
        raise ValueError("Finished file not found on disk.")
    ff = find_tool("ffmpeg")
    if not ff:
        raise ValueError("ffmpeg is not installed yet.")
    return {**fastdl_tools.probe_media(d.dest, ff), "id": d.id}


def convert_download_media(did, preset="mp3", start=None, end=None, bitrate="320k", fast_copy=True):
    d = M.get(did)
    if not d or d.status != "done" or not d.dest or not os.path.isfile(d.dest):
        raise ValueError("Finished file not found on disk.")
    ff = find_tool("ffmpeg")
    if not ff:
        raise ValueError("ffmpeg is not installed yet.")
    return fastdl_tools.convert_media(d.dest, ff, preset=preset, start=start, end=end, bitrate=bitrate, fast_copy=bool(fast_copy))


def extract_download_archive(did, password=None, delete_after=False):
    d = M.get(did)
    if not d or d.status != "done" or not d.dest or not os.path.isfile(d.dest):
        raise ValueError("Finished archive file not found on disk.")
    res = fastdl_tools.extract_archive(d.dest, password=password, delete_after=bool(delete_after))
    mark_from_internet(res["folder"], d.url)
    d.extracted_to = res["folder"]
    d.extract_error = None
    d.phase = f"Extracted {res['files']} file{'s' if res['files'] != 1 else ''}"
    M.dirty = True
    return res


import fastdl_account  # Google sign-in (Supabase): required once fastdl_account.SUPABASE_URL is set
ACCOUNT = fastdl_account.Account(HOME, PORT, APP_VERSION)
import fastdl_sync  # Cloud sync for portable settings + download history per Google account
SYNC = fastdl_sync.Sync(
    HOME, ACCOUNT,
    lambda: [d.info() for d in M.all()],
    options,
    settings,
    lambda updates: (settings(**updates), apply_options()),
)
import fastdl_remote  # Cross-device Remote Control & Queue (Send to PC/Phone + live status & pause/resume/cancel)


def _remote_add(url, _from_name):
    kind = "torrent" if url.lower().startswith("magnet:") else None
    d = M.add(url, DEFAULT_FOLDER, {}, kind, None, None, False, CONNS)
    if not HIDDEN:
        open_progress(d.id)
    return d


def _remote_pause(did):
    d = M.get(did)
    if not d:
        return False
    M.pause(d)
    return True


def _remote_resume(did):
    d = M.get(did)
    if not d:
        return False
    M.resume(d)
    return True


def _remote_cancel(did):
    d = M.get(did)
    if not d:
        return False
    M.remove(d, files=False)
    close_progress(did)
    return True


def _remote_pause_all():
    for d in list(M.all()):
        if d.status in ("downloading", "queued"):
            M.pause(d)


REMOTE = fastdl_remote.Remote(
    ACCOUNT,
    lambda: [d.info() for d in M.all()],
    _remote_add,
    _remote_pause,
    _remote_resume,
    _remote_cancel,
    _remote_pause_all,
    notify,
)
import fastdl_api  # the localhost HTTP API; it reads this module's state as F.<name>
fastdl_api.F = sys.modules[__name__]
API, Server = fastdl_api.API, fastdl_api.Server


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def cli(url, folder):
    d = make(url, folder)
    t = threading.Thread(target=d.run, daemon=True)
    t.start()
    while t.is_alive():
        i = d.info()
        total = human(i["size"]) if i["size"] else "?"
        print(f"\r{human(i['done'])} / {total}   {human(i['speed'])}/s   {i['active']} conns   ", end="", flush=True)
        t.join(0.5)
    print(f"\n{d.status}: {d.error or d.dest}")


def windows_setup():
    """Browser launcher, start with Windows, shortcuts. Rewritten each start, so a moved FastDL.exe keeps working."""
    if os.name != "nt" or os.environ.get("FASTDL_HOME"):  # a test copy must not take over the real registration
        return
    try:
        register_launcher()
        s = settings()
        set_autostart(s.get("autostart", True))
        installed = os.path.exists(os.path.join(os.path.dirname(sys.executable), "unins000.exe"))
        if FROZEN and not installed and not s.get("shortcuts_made"):  # the installer makes its own shortcuts
            make_shortcuts()
            settings(shortcuts_made=True)
    except (OSError, subprocess.SubprocessError) as e:
        print("Windows setup:", e)  # FastDL itself still works


if __name__ == "__main__":
    tray_start = "--tray" in sys.argv[1:]  # started with Windows: straight to the tray, no window
    args = [a for a in sys.argv[1:] if a != "--tray"]
    if args == ["--install-tools"]:
        install_tools()
    elif args == ["--install-webview2"]:  # the installer runs this first when the PC lacks it (it's quick: the app needs it)
        install_webview2()
    elif args:
        cli(args[0], args[1] if len(args) > 1 else ".")
    else:
        os.makedirs(HOME, exist_ok=True)
        os.chdir(HOME)  # Windows looks for programs in the current folder too: never one that downloads land in
        url = f"http://127.0.0.1:{PORT}"
        try:  # take the port: it's ours, or FastDL is already running. Never a 2nd copy.
            # (it used to *ask* the port first; on Windows a refused connection takes ~2 s, every single start)
            srv = Server(("127.0.0.1", PORT), API)
        except OSError:  # already running: show its window (starting with Windows: just leave it be)
            if not fastdl_answers():  # some other program, perhaps another Windows user's: it must not get the key
                print(f"port {PORT} is used by another program")
                if os.name == "nt":
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(None, f"FastDL can't start: another program is using its port ({PORT}).\n\n"
                                                     "If someone else is signed in to this PC, their FastDL may be running: "
                                                     "they need to quit it first. Or restart the PC.", "FastDL", 0x30)
            elif not tray_start:
                if os.name == "nt":  # we were just launched by the user: let the running copy take the foreground
                    import ctypes
                    ctypes.windll.user32.AllowSetForegroundWindow(-1)
                try:
                    DIRECT.open(urllib.request.Request(url + "/api/show", b"{}", {"X-FastDL": TOKEN}), timeout=5)
                except OSError:
                    pass
            sys.exit()
        if FROZEN:
            install_staged_pylib()  # a yt-dlp downloaded last time becomes the one used, before anything imports it
        threading.Thread(target=windows_setup, daemon=True).start()  # shortcuts take a few seconds: don't wait
        M.path = STATE_FILE
        apply_options()  # saved Options first, so resumed downloads already follow them
        M.load()
        threading.Thread(target=M.autosave, daemon=True).start()
        threading.Thread(target=scheduler, daemon=True).start()
        threading.Thread(target=update_checker, daemon=True).start()
        threading.Thread(target=ACCOUNT.loop, daemon=True).start()  # sign-in check at start, then daily
        threading.Thread(target=SYNC.loop, daemon=True).start()  # cloud sync for settings + history
        threading.Thread(target=REMOTE.loop, daemon=True).start()  # cross-device remote queue & live status
        if not tray_start:
            threading.Thread(target=warm_video_engine, daemon=True).start()
        # Without the WebView2 runtime pywebview quietly falls back to Windows' ancient built-in engine, which can't
        # draw this UI at all (a blank, unstyled window). So: no window then; the UI opens in the browser instead,
        # and the runtime is installed in the background so the next start gets the real window.
        window_ok = webview2_installed()
        if not window_ok:
            threading.Thread(target=install_webview2, daemon=True).start()
        try:
            import webview  # the app's own window (WebView2, built into Windows), not a browser tab
        except ImportError:
            webview = None
        if webview and window_ok:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            start_tray()
            threading.Thread(target=progress_titles, daemon=True).start()
            HIDDEN = tray_start
            WINDOW = webview.create_window("FastDL", app_url(), width=1280, height=820, min_size=(760, 520), hidden=tray_start)
            WINDOW.events.closing += on_close  # X hides to the tray instead of quitting
            webview.start()  # returns only if the window really closed (no tray icon available)
            quit_app()
        else:  # no window engine (pywebview or WebView2 missing): the UI in the browser; tray icon as usual
            print(f"FastDL running at {url}  (Ctrl+C to quit)")
            start_tray()
            if not tray_start:
                webbrowser.open(app_url())
            try:
                srv.serve_forever()
            finally:
                M.save()
