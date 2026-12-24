<p align="center"><img src="assets/logo.png" width="120" alt="FastDL logo"></p>

<h1 align="center">FastDL</h1>
<p align="center">A fast, free download manager for Windows: files, videos and torrents, with a browser button like IDM.</p>
<p align="center"><a href="https://github.com/Usman-akram-2003/FastDL/releases/latest"><b>⬇ Download the latest version</b></a> &nbsp;·&nbsp; <a href="https://usman-akram-2003.github.io/FastDL/">Website</a></p>

---

## What it does

- **Fast downloads**: up to 32 connections per file; a connection that finishes takes over half of the largest part still left, so no connection sits idle. Pause and resume any time, even after a restart.
- **Modern Dark & Light workbench**: carbon-slate Dark default, daylight Light mode, or System auto-theme, with a quick paste/drop bar, live speed ring, collapsible bottom inspector, 240-cell live segment map, per-connection worker bars, 60-second speed sparkline, redesigned Download File Info & Progress windows, and a 2-pane tabbed Settings dialog.
- **Playlist & Channel Batch Downloader**: paste any YouTube playlist/channel, SoundCloud set, or TikTok profile → fast flat inspection → pick quality once (`4K`, `1080p`, `720p`, `MP3 320 kbps`, `M4A`) → choose videos → queue into a named subfolder with optional `01 - Title` numbering.
- **Built-in Media Converter & Trimmer (`ffmpeg`)**: 1-click **Extract MP3**, **Audio M4A**, **Convert MP4**, or **Trim Clip (`Start → End`)** directly on any finished video or audio download without overwriting the original.
- **Auto-Extract Archives**: automatically (or manually in 1 click) extract `.zip`, `.7z`, `.rar`, and `.tar.*` archives into a subfolder with optional password support and strict Zip-Slip path-traversal protection.
- **Cross-device Remote Control & Queue (`My Devices`)**: send any file, video, or magnet link from Windows to your Android phone — or from Android to your Windows PC (automatically picked up while FastDL runs in the tray, or queued until the target device comes online). Monitor live transfers across your signed-in devices and remotely **Pause**, **Resume**, **Pause All**, or **Cancel**.
- **Cloud Sync (`Cloud History`)**: syncs portable settings (theme, connections, active slots, speed limits, schedule) and your latest 500 downloads across your Windows PCs and Android phones signed in with the same Google account. Local disk paths, cookies, passwords, and proxy credentials are never uploaded.
- **Videos** from YouTube, Bilibili, Dailymotion, OK.ru and about 1,800 other sites: pick the quality, audio only or subtitles, or *Download all*.
- **Sign-in walls**: if a site asks you to sign in to prove you're not a robot, Options → *Use my browser's login* (Firefox works best) lets FastDL use your own account. DRM-protected video is reported as such, not bypassed.
- **Torrents**: magnet links and `.torrent` files; choose which files you want before anything downloads.
- **Browser button**: hover any video for *Download this video*; browser downloads go to FastDL with a *Download File Info* window first (folder, category, name). If FastDL is closed, the browser starts it.
- **Many links at once**: paste a list (one link per line) in *Add URL → Add many links*, or write a pattern like `file[01-14].zip`; FastDL queues them all and runs a few at a time.
- **Browser link batches**: right-click a page for *Download page links with FastDL*, or select links/text and choose *Download selected links with FastDL*. Review the collected links in *Add many links* before starting or scheduling them. Duplicate links are removed; each import supports up to 500 links.
- **Tidier streamed videos**: new streamed downloads keep their temporary pieces in a hidden `.fastdl` folder inside the chosen download folder. Completed videos move into the normal folder; paused or failed downloads keep their pieces for resume. Missing fragments stop with an error instead of producing an incomplete movie.
- **Quality sizes**: the video menu shows exact sizes where available and marks bitrate-based estimates with `≈`.
- **Site grabber**: give it a web page and it lists the files the page links to (pdf, zip, images, videos); filter by type, tick what you want.
- **Checksum check**: paste the MD5 / SHA-1 / SHA-256 / SHA-512 a site lists; FastDL tells you if the finished file doesn't match.
- **Proxy**: Windows' proxy settings by default, or your own in Options (`http://user:pass@host:port`, or `none`).
- **Both internet connections at once**: Wi-Fi + Ethernet + phone tethering, for up to ~2× speed.
- **Mirrors**: download one file from several servers at the same time.
- **Scheduler**: start downloads at night, stop them in the morning.
- **Speed limits** per download and for everything together, live.
- **Form downloads (file hosts)**: when a site's download button sends a form, FastDL sends the same form, like IDM; if the site allows only one try, the browser simply keeps its download.
- **Expired links**: a video link that expires is renewed from its page automatically; for any other site, open the page and download again: FastDL recognises the file and continues where it stopped.
- **Self-tuning**: remembers how many connections each site accepts. Connections stay open between pieces (no new handshake for each one), and a connection that is far slower than the others is reconnected, which often lands on a faster server.
- **DNS fallback**: if Windows' DNS fails or answers slowly, FastDL also asks a public DNS (Cloudflare, then Google) over HTTPS, and remembers answers for two minutes. Options → *If Windows' DNS fails or is slow* turns it off.
- **Tray app**: starts with Windows, keeps downloading in the background, and updates itself from this page.
- **Keeps its helpers current**: the newest yt-dlp (YouTube breaks old ones) once a day from PyPI, checked against PyPI's checksum and used from the next start; ffmpeg, aria2c and deno once a week (through winget, or FastDL's own copies when their official release changed). Never while a download is using them.

## Install

1. Download **FastDL-Setup.exe** from [Releases](https://github.com/Usman-akram-2003/FastDL/releases/latest) and run it. No admin rights needed.
2. Keep *Install ffmpeg, aria2 and Deno* ticked (about 150 MB): they're needed for videos and torrents. FastDL uses winget if you have it, otherwise downloads them from their official release pages and checks their checksums.
3. Windows may say *"Windows protected your PC"* because FastDL isn't code-signed yet: click **More info → Run anyway**.

Prefer a command line? With [Scoop](https://scoop.sh): `scoop bucket add fastdl https://github.com/Usman-akram-2003/FastDL`, then `scoop install fastdl`. (Windows' "protected your PC" screen can still appear: it is about the installer being unsigned, not about how it was downloaded.)

### Browser button (Chrome, Edge, Brave)

1. Open `chrome://extensions` (or `edge://extensions`) and turn on **Developer mode**.
2. Click **Load unpacked** and choose `%LOCALAPPDATA%\Programs\FastDL\extension`.
3. Refresh your open tabs.

### Browser button (Firefox, beta)

Download `FastDL-Firefox.zip` from [Releases](https://github.com/Usman-akram-2003/FastDL/releases/latest), then in Firefox open `about:debugging` → *This Firefox* → *Load Temporary Add-on* and pick the zip. Firefox forgets temporary add-ons when it closes; a permanent one needs Mozilla's signature (see `firefox.py`).

## Good to know

- FastDL runs on your PC: its window and the browser extension talk to it at `127.0.0.1`. From 1.15 you sign in once with Google; FastDL checks in with your account and device info, and optionally syncs portable settings, Cloud History, and live My Devices remote control strictly locked to your own account via Row Level Security (`user_id = auth.uid()`). Passwords, browser cookies, proxy credentials, and local filesystem paths are never uploaded (see the [privacy policy](https://usman-akram-2003.github.io/FastDL/privacy.html)). Every local API request needs a secret key kept in your own profile folder (`%USERPROFILE%\.fastdl\api-token`), so other websites and other Windows users on the PC can't control it. After updating FastDL, reload the browser extension (the app and extension versions must match).
- It can't download DRM-protected streams (Netflix, Prime Video, Spotify, paid courses) and isn't meant to.
- Only download what you have the right to.

## Build from source

Needs Windows, Python 3.12 or newer (developed on 3.14) and [Inno Setup](https://jrsoftware.org/isinfo.php) (`winget install JRSoftware.InnoSetup`).

```
pip install -r requirements.txt
winget install Gyan.FFmpeg aria2.aria2 DenoLand.Deno
python fastdl.py            # run it from source
python test_fastdl.py       # tests (local servers; a few need the internet)
# clean-PC install test: turn on Windows Sandbox, run build.py, double-click sandbox\fresh-pc.wsb, read sandbox-results\report.txt
python build.py             # dist\FastDL\ (app), dist\FastDL-Setup.exe, dist\latest.json
python firefox.py           # dist\FastDL-Firefox.zip (the Firefox extension)
```

**Releasing**: raise `APP_VERSION` in `fastdl.py`, run `python build.py`, then
`gh release create vX.Y dist\FastDL-Setup.exe dist\latest.json dist\FastDL-Firefox.zip --title "FastDL X.Y" --notes-file notes.md`, then `python manifests.py` and commit `bucket/` (Scoop follows it by itself via `checkver`).
Installed copies find the update within a day.

**Code signing**: set `FASTDL_SIGN_THUMBPRINT` (certificate in Windows) or `FASTDL_SIGN_PFX` + `FASTDL_SIGN_PASSWORD` before `build.py`: the app, the installer and the uninstaller get signed.

## Code signing policy

FastDL's installer is **not code-signed yet**, so Windows may show "Windows protected your PC" (click *More info → Run anyway*; installing with winget or Scoop doesn't avoid it). The release build is prepared for free code signing from [SignPath.io](https://signpath.io) (certificate by SignPath Foundation) and will sign the installer automatically once SignPath approves the project; this section will then name the team and the signing steps. How a release is built: [`.github/workflows/release.yml`](.github/workflows/release.yml), from the code in this repository.

- **Team:** one maintainer, [Usman-akram-2003](https://github.com/Usman-akram-2003), who writes, reviews and approves releases.
- **Privacy:** FastDL runs on your PC only. It talks to the sites you download from, and to GitHub to look for updates and, for torrents, to fetch a public tracker list (which, like any web request, shows GitHub your IP address). Torrents connect to trackers and to the other people sharing the file. If Windows' DNS fails or is slow, the site name (only the name) is also sent to Cloudflare or Google's public DNS over HTTPS; Options can turn that off. Nothing else is sent anywhere.
- **Changes FastDL makes to your system:** it starts with Windows (turn off in Options), registers a small launcher so the browser extension can start it, installs Microsoft's WebView2 runtime if your PC lacks it, and downloads ffmpeg, aria2 and Deno into `%USERPROFILE%\.fastdl\tools`. The uninstaller removes the program and its registry entries.

## License

MIT: see [LICENSE](LICENSE). FastDL also uses third-party software (yt-dlp, pywebview, aria2, ffmpeg and others) under their own licenses.

## Name and logo

The MIT license covers the code, not the FastDL name or logo. You are welcome to fork and change the code under its license, but if you publish a modified version, give it a different name and logo, and don't present it as FastDL or as coming from FastDL's developer. Saying it is "based on FastDL" is fine. Builds of a fork also need their own sign-in server: FastDL's accounts, relay and admin page are not part of the license.

## Files

| File | What it is |
|---|---|
| `fastdl.py` | the engine, windows, tray, and lifecycle |
| `fastdl_api.py` | the localhost HTTP API used by `ui.html` and the browser extension |
| `fastdl_account.py` | Google sign-in (PKCE) & authenticated Supabase RPC client |
| `fastdl_sync.py` | cross-device Cloud Sync for portable settings and download history |
| `fastdl_remote.py` | cross-device Remote Control heartbeat, live transfer snapshots, and command queue |
| `fastdl_tools.py` | playlist batch inspector, bundled `ffmpeg` media converter/trimmer, and Zip-Slip safe archive extractor |
| `ui.html` | the interface (dashboard, My Devices, Cloud History, progress windows, dialogs) |
| `supabase/` | Postgres schemas & RPCs (`accounts.sql`, `sync.sql`, `remote.sql`, `security.sql`) and Cloudflare Worker relay (`relay-worker.js`) |
| `extension/` | the browser extension (Chrome, Edge, Brave) |
| `firefox.py` | packs the same extension for Firefox |
| `docs/` | the website & admin dashboard (GitHub Pages) |
| `manifests.py`, `bucket/`, `winget/` | winget and Scoop manifests, made from `dist/latest.json` after each release |
| `build.py`, `installer.iss` | building the app and the installer |
| `update_deps.py` | keeps yt-dlp, ffmpeg, aria2 and Deno up to date |
| `test_*.py`, `test_relay.mjs` | Python & Node test suites (`python -m unittest discover` and `node test_relay.mjs`) |
