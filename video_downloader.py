"""
Video Downloader - a simple desktop app built on yt-dlp.

Works with YouTube, Vimeo, Twitch VODs, Dailymotion, news and sports sites,
course platforms you're signed in to, direct .m3u8 / .mpd stream links, and
most pages with an embedded (non-DRM) video player.

The Mac app is built automatically by GitHub Actions (.github/workflows/build.yml)
with ffmpeg bundled inside. The download engine (yt-dlp) updates itself.

DRM-protected services (Netflix, Hulu, Disney+, Max, Prime Video...) are not
supported. Only download videos you own or have permission to save.
"""

import html
import json
import os
import re
import shutil
import sys
import threading
import time
import queue
import zipfile
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from urllib.parse import urljoin, urlparse

# --- Download engine (yt-dlp), with self-update support ---------------------
# A newer engine downloaded by the app lives here and is preferred over the
# copy built into the app. If it ever fails to load, the built-in one is used.
APP_SUPPORT = os.path.expanduser("~/Library/Application Support/Video Downloader")
ENGINE_PATH = os.path.join(APP_SUPPORT, "yt-dlp-engine.zip")
LAST_CHECK_PATH = os.path.join(APP_SUPPORT, "last-engine-check")
ENGINE_RELEASE_API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"


def _drop_yt_dlp_modules():
    for name in [n for n in sys.modules if n == "yt_dlp" or n.startswith("yt_dlp.")]:
        del sys.modules[name]


def _load_engine():
    if os.path.isfile(ENGINE_PATH):
        sys.path.insert(0, ENGINE_PATH)
        try:
            import yt_dlp as engine
            return engine, "updated"
        except Exception:  # noqa: BLE001 - bad/incompatible update: fall back
            sys.path.remove(ENGINE_PATH)
            _drop_yt_dlp_modules()
    try:
        import yt_dlp as engine
        return engine, "built-in"
    except ImportError:
        return None, None


yt_dlp, ENGINE_SOURCE = _load_engine()


def engine_version() -> str:
    try:
        return yt_dlp.version.__version__  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        return "0"


def _ver_tuple(v: str) -> tuple:
    return tuple(int(p) for p in re.findall(r"\d+", v))


def _https_get(url: str, timeout: int = 30) -> bytes:
    import ssl
    import urllib.request
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "VideoDownloader-Mac"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def update_engine(force: bool = False) -> tuple[bool, str]:
    """Download the newest yt-dlp if there is one. Returns (updated, message)."""
    release = json.loads(_https_get(ENGINE_RELEASE_API))
    latest = release.get("tag_name", "")
    current = engine_version()
    pending = None
    if os.path.isfile(ENGINE_PATH + ".version"):
        with open(ENGINE_PATH + ".version") as f:
            pending = f.read().strip()
    if not force and (_ver_tuple(latest) <= _ver_tuple(current) or pending == latest):
        if pending == latest and _ver_tuple(latest) > _ver_tuple(current):
            return False, f"Engine {latest} is ready - reopen the app to use it."
        return False, f"Download engine is up to date ({current})."

    asset = next((a for a in release.get("assets", []) if a.get("name") == "yt-dlp"), None)
    if not asset:
        return False, "Couldn't find the engine download - try again later."
    data = _https_get(asset["browser_download_url"], timeout=180)

    os.makedirs(APP_SUPPORT, exist_ok=True)
    tmp = ENGINE_PATH + ".new"
    with open(tmp, "wb") as f:
        f.write(data)
    try:
        with zipfile.ZipFile(tmp) as z:
            if "yt_dlp/__init__.py" not in z.namelist():
                raise ValueError("unexpected package layout")
    except Exception as e:  # noqa: BLE001
        os.remove(tmp)
        return False, f"Engine download looked wrong ({e}); kept the current one."
    os.replace(tmp, ENGINE_PATH)
    with open(ENGINE_PATH + ".version", "w") as f:
        f.write(latest)
    return True, f"Download engine updated to {latest} - reopen the app to use it."


def should_auto_check() -> bool:
    try:
        return time.time() - os.path.getmtime(LAST_CHECK_PATH) > 20 * 3600
    except OSError:
        return True


def mark_checked():
    try:
        os.makedirs(APP_SUPPORT, exist_ok=True)
        with open(LAST_CHECK_PATH, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass

APP_TITLE = "Video Downloader"
DEFAULT_FOLDER = os.path.join(os.path.expanduser("~"), "Downloads")

MAX = "max"
QUALITY_CHOICES = {
    "Maximum (4K/8K, HDR if available)": MAX,
    "Best MP4 (most compatible)": None,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}

BROWSERS = {
    "Don't use": None,
    "Firefox": "firefox",
    "Chrome": "chrome",
    "Edge": "edge",
    "Brave": "brave",
    "Opera": "opera",
    "Safari (Mac)": "safari",
}

# --- Stream finder patterns -------------------------------------------------
MEDIA_EXT = r"(?:m3u8|mpd|mp4|webm|m4v)"
ABS_MEDIA_RE = re.compile(
    r"https?:(?:\\?/){2}[^\s\"'<>()]+?\." + MEDIA_EXT + r"(?:\?[^\s\"'<>()]*)?", re.I)
REL_MEDIA_RE = re.compile(
    r"[\"']([^\"'\s<>]+?\." + MEDIA_EXT + r"(?:\?[^\"'\s<>]*)?)[\"']", re.I)
IFRAME_RE = re.compile(r"<iframe[^>]+?src=[\"']([^\"']+)[\"']", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
OG_TITLE_RE = re.compile(
    r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)[\"']", re.I)
IFRAME_SKIP = ("doubleclick", "googletag", "googlesyndication", "facebook.com/plugins",
               "twitter.com/widgets", "recaptcha", "about:blank", "disqus", "chat")


FROZEN = getattr(sys, "frozen", False)   # True when running as the packaged .app
UPDATE_HINT = ("click 'Update engine'" if FROZEN
               else 'update yt-dlp: pip install -U "yt-dlp[default]"')


def find_ffmpeg() -> str | None:
    """Locate ffmpeg. Apps opened from Finder don't get the Terminal's PATH,
    so also check where Homebrew and MacPorts put it."""
    candidates = []
    if FROZEN and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "ffmpeg"))  # type: ignore[attr-defined]
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)
    candidates += ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/local/bin/ffmpeg"]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


class FriendlyError(Exception):
    """An error with a message meant for the user."""


class DownloaderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("720x540")
        self.root.minsize(600, 460)

        self.msg_queue: "queue.Queue[tuple]" = queue.Queue()
        self.worker: threading.Thread | None = None
        self.cancel_requested = False
        self.ffmpeg_path = find_ffmpeg()
        self.has_ffmpeg = self.ffmpeg_path is not None

        self._build_ui()
        self.root.after(100, self._poll_queue)

        if yt_dlp is None:
            self._log('yt-dlp is not installed. Run:  pip install -U "yt-dlp[default]"')
            self.download_btn.config(state="disabled")
        else:
            self._log(f"Download engine: yt-dlp {engine_version()} ({ENGINE_SOURCE})")
            if FROZEN and should_auto_check():
                # Quietly keep the engine current - sites change often.
                threading.Thread(target=self._auto_update, daemon=True).start()
        if not self.has_ffmpeg:
            self._log("Note: ffmpeg not found. Streamed videos, MP3 conversion and quality "
                      "above ~720p need it. Install it in Terminal:  brew install ffmpeg")

    # ---------- UI ----------
    def _build_ui(self):
        pad = {"padx": 10, "pady": 6}
        frm = ttk.Frame(self.root)
        frm.pack(fill="both", expand=True, padx=8, pady=8)
        frm.columnconfigure(1, weight=1)

        ttk.Label(frm, text="Page link or search:").grid(row=0, column=0, sticky="w", **pad)
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(frm, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)
        url_entry.focus()
        ttk.Button(frm, text="Paste", command=self._paste).grid(row=0, column=3, **pad)

        ttk.Label(frm, text="Download as:").grid(row=1, column=0, sticky="w", **pad)
        self.mode_var = tk.StringVar(value="video")
        mode_frame = ttk.Frame(frm)
        mode_frame.grid(row=1, column=1, columnspan=3, sticky="w", **pad)
        ttk.Radiobutton(mode_frame, text="Video (MP4)", value="video",
                        variable=self.mode_var, command=self._on_mode).pack(side="left")
        ttk.Radiobutton(mode_frame, text="Audio only (MP3)", value="audio",
                        variable=self.mode_var, command=self._on_mode).pack(side="left", padx=16)

        ttk.Label(frm, text="Quality:").grid(row=2, column=0, sticky="w", **pad)
        self.quality_var = tk.StringVar(value=next(iter(QUALITY_CHOICES)))
        self.quality_box = ttk.Combobox(frm, textvariable=self.quality_var, state="readonly",
                                        values=list(QUALITY_CHOICES.keys()), width=32)
        self.quality_box.grid(row=2, column=1, sticky="w", **pad)

        ttk.Label(frm, text="Use sign-in from:").grid(row=3, column=0, sticky="w", **pad)
        signin = ttk.Frame(frm)
        signin.grid(row=3, column=1, columnspan=3, sticky="w", **pad)
        self.browser_var = tk.StringVar(value="Don't use")
        ttk.Combobox(signin, textvariable=self.browser_var, state="readonly",
                     values=list(BROWSERS.keys()), width=14).pack(side="left")
        ttk.Label(signin, text="  for sites you're logged into (courses, members-only pages)",
                  foreground="#666").pack(side="left")

        opts_frame = ttk.Frame(frm)
        opts_frame.grid(row=4, column=1, columnspan=3, sticky="w", **pad)
        self.playlist_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts_frame, text="Whole playlist",
                        variable=self.playlist_var).pack(side="left")
        self.search_best_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts_frame, text="Search: pick highest-quality of top",
                        variable=self.search_best_var).pack(side="left", padx=(16, 4))
        self.search_count_var = tk.IntVar(value=8)
        ttk.Spinbox(opts_frame, from_=2, to=25, width=4,
                    textvariable=self.search_count_var).pack(side="left")
        ttk.Label(opts_frame, text="results").pack(side="left", padx=4)

        ttk.Label(frm, text="Save to:").grid(row=5, column=0, sticky="w", **pad)
        self.folder_var = tk.StringVar(value=DEFAULT_FOLDER)
        ttk.Entry(frm, textvariable=self.folder_var).grid(row=5, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Button(frm, text="Browse…", command=self._browse).grid(row=5, column=3, **pad)

        btns = ttk.Frame(frm)
        btns.grid(row=6, column=0, columnspan=4, sticky="ew", **pad)
        self.download_btn = ttk.Button(btns, text="Download", command=self._start)
        self.download_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Button(btns, text="Open folder", command=self._open_folder).pack(side="right")
        self.update_btn = ttk.Button(btns, text="Update engine", command=self._manual_update)
        self.update_btn.pack(side="right", padx=8)

        self.progress = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.progress.grid(row=7, column=0, columnspan=4, sticky="ew", **pad)
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(frm, textvariable=self.status_var).grid(row=8, column=0, columnspan=4, sticky="w", padx=10)

        log_frame = ttk.Frame(frm)
        log_frame.grid(row=9, column=0, columnspan=4, sticky="nsew", **pad)
        frm.rowconfigure(9, weight=1)
        self.log = tk.Text(log_frame, height=8, wrap="word", state="disabled")
        sb = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.root.bind("<Return>", lambda e: self._start())

    def _on_mode(self):
        self.quality_box.config(state="disabled" if self.mode_var.get() == "audio" else "readonly")

    def _paste(self):
        try:
            self.url_var.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def _browse(self):
        folder = filedialog.askdirectory(initialdir=self.folder_var.get() or DEFAULT_FOLDER)
        if folder:
            self.folder_var.set(folder)

    def _open_folder(self):
        folder = self.folder_var.get()
        if not os.path.isdir(folder):
            return
        import subprocess
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])

    def _log(self, text: str):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    # ---------- Options ----------
    def _base_opts(self) -> dict:
        opts = {"quiet": True, "no_warnings": True}
        if self.ffmpeg_path:
            opts["ffmpeg_location"] = os.path.dirname(self.ffmpeg_path)
        browser = BROWSERS.get(self.browser_var.get())
        if browser:
            opts["cookiesfrombrowser"] = (browser,)
        return opts

    def _build_options(self) -> dict:
        folder = self.folder_var.get()
        mode = self.mode_var.get()
        height = QUALITY_CHOICES.get(self.quality_var.get())

        opts = {
            **self._base_opts(),
            "outtmpl": os.path.join(folder, "%(title).150B.%(ext)s"),
            "noplaylist": not self.playlist_var.get(),
            "progress_hooks": [self._hook],
            "postprocessor_hooks": [self._pp_hook],
            "windowsfilenames": True,
            "concurrent_fragment_downloads": 4,   # faster for streamed (chunked) video
            "retries": 10,
            "fragment_retries": 10,
        }

        if mode == "audio":
            if self.has_ffmpeg:
                opts["format"] = "bestaudio/best"
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }]
            else:
                opts["format"] = "bestaudio[ext=m4a]/bestaudio/best"
        elif height == MAX:
            opts["format_sort"] = ["res", "fps", "hdr:12", "br"]
            if self.has_ffmpeg:
                opts["format"] = "bv*+ba/b"
                opts["merge_output_format"] = "mp4/mkv"
            else:
                opts["format"] = "b"
        else:
            h = f"[height<={height}]" if height else ""
            if self.has_ffmpeg:
                opts["format"] = f"bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}/b"
                opts["merge_output_format"] = "mp4"
            else:
                opts["format"] = f"b{h}[ext=mp4]/b{h}/b"
        return opts

    # ---------- Start / run ----------
    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning(APP_TITLE, "Paste a video page link or type what to search for.")
            return
        folder = self.folder_var.get()
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_TITLE, f"Can't use that folder:\n{e}")
            return

        self.cancel_requested = False
        self.progress["value"] = 0
        self.status_var.set("Starting…")
        self.download_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self._log(f"→ {url}")

        opts = self._build_options()
        self.worker = threading.Thread(target=self._run, args=(url, opts), daemon=True)
        self.worker.start()

    @staticmethod
    def _is_link(text: str) -> bool:
        t = text.lower().strip()
        return t.startswith(("http://", "https://", "www.")) or bool(
            re.match(r"^[\w-]+(\.[\w-]+)+/", t))

    @staticmethod
    def _normalize_link(text: str) -> str:
        t = text.strip()
        return t if t.lower().startswith(("http://", "https://")) else "https://" + t

    @staticmethod
    def _friendly(err: Exception) -> str | None:
        """Turn common yt-dlp errors into plain-English messages."""
        m = str(err).lower()
        if "drm" in m:
            return ("This video is DRM-protected (copy-protected), so it can't be downloaded. "
                    "Use the service's own app if it offers offline viewing.")
        if "safari" in m and ("operation not permitted" in m or "permission" in m):
            return ("macOS blocked access to Safari's sign-in. Open System Settings → Privacy & "
                    "Security → Full Disk Access and turn on Video Downloader - or pick Firefox/Chrome.")
        if "cookie" in m and ("chrome" in m or "edge" in m or "brave" in m
                              or "decrypt" in m or "copy" in m or "keychain" in m):
            return ("Couldn't read your browser sign-in. Quit that browser (⌘Q) and try again. "
                    "If macOS asks for Keychain access, click 'Always Allow'.")
        if "sign in" in m or "login" in m or "log in" in m or "401" in m or "members" in m:
            return ("This site wants you signed in. Log in to it in your browser, then choose "
                    "that browser under 'Use sign-in from'.")
        if "403" in m or "forbidden" in m:
            return ("The site refused the download (403). Try 'Use sign-in from' with the "
                    f"browser you watch it in, and {UPDATE_HINT}.")
        if "geo" in m and "restrict" in m:
            return "This video isn't available in your region."
        if "private video" in m:
            return "This video is private."
        return None

    @staticmethod
    def _is_unsupported(err: Exception) -> bool:
        m = str(err).lower()
        return any(s in m for s in ("unsupported url", "no video formats", "no media",
                                    "unable to extract", "no suitable", "not a valid url"))

    def _run(self, url: str, opts: dict):
        try:
            if not self._is_link(url):
                found = self._find_best_match(url)
                if not found:
                    raise FriendlyError("Cancelled." if self.cancel_requested
                                        else "No downloadable results found.")
                url = found
                opts["noplaylist"] = True
            else:
                url = self._normalize_link(url)

            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
            except yt_dlp.utils.DownloadError as e:
                if self.cancel_requested:
                    raise
                friendly = self._friendly(e)
                if friendly and not self._is_unsupported(e):
                    raise FriendlyError(friendly) from e
                if not self._is_unsupported(e):
                    raise
                # Site not recognized - dig into the page for the video stream.
                self.msg_queue.put(("log", "   Site not recognized - looking for the video stream on the page…"))
                self._sniff_and_download(url, opts)

            self.msg_queue.put(("done", "Cancelled." if self.cancel_requested else "Finished!"))
        except FriendlyError as e:
            self.msg_queue.put(("done", str(e)))
        except Exception as e:  # noqa: BLE001
            if self.cancel_requested:
                self.msg_queue.put(("done", "Cancelled."))
            else:
                self.msg_queue.put(("done", self._friendly(e) or f"Error: {e}"))

    # ---------- Stream finder (for sites yt-dlp doesn't know) ----------
    def _fetch_page(self, url: str) -> str:
        with yt_dlp.YoutubeDL(self._base_opts()) as ydl:
            resp = ydl.urlopen(url)
            data = resp.read(8_000_000)
        return data.decode("utf-8", "replace")

    @staticmethod
    def _page_title(page: str, fallback: str) -> str:
        m = OG_TITLE_RE.search(page) or TITLE_RE.search(page)
        title = html.unescape(m.group(1)).strip() if m else ""
        title = re.sub(r"\s+", " ", title)
        if not title:
            title = urlparse(fallback).netloc or "video"
        return yt_dlp.utils.sanitize_filename(title, restricted=False)[:150] or "video"

    @staticmethod
    def _find_streams(page: str, base: str) -> tuple[list[str], list[str]]:
        text = page.replace("\\/", "/").replace("\\u0026", "&").replace("\\u002F", "/")
        found: list[str] = []
        for m in ABS_MEDIA_RE.finditer(text):
            found.append(html.unescape(m.group(0)))
        for m in REL_MEDIA_RE.finditer(text):
            cand = html.unescape(m.group(1))
            if cand.startswith(("http", "//", "/", "./", "../")) or "/" in cand:
                found.append(urljoin(base, cand))

        def rank(u: str) -> int:
            lu = u.lower()
            if ".m3u8" in lu:
                return 0 if ("master" in lu or "playlist" in lu or "index" in lu) else 1
            if ".mpd" in lu:
                return 2
            if any(k in lu for k in ("preview", "thumb", "sprite", "trailer", "teaser", "ad.", "/ads/")):
                return 5
            return 3

        seen, media = set(), []
        for u in sorted(found, key=rank):
            if u not in seen:
                seen.add(u)
                media.append(u)

        iframes = []
        for m in IFRAME_RE.finditer(page):
            src = urljoin(base, html.unescape(m.group(1)))
            if src.startswith("http") and not any(s in src.lower() for s in IFRAME_SKIP):
                if src not in iframes:
                    iframes.append(src)
        return media, iframes

    def _sniff_and_download(self, page_url: str, opts: dict):
        try:
            page = self._fetch_page(page_url)
        except Exception as e:  # noqa: BLE001
            raise FriendlyError(self._friendly(e) or f"Couldn't open the page: {e}") from e

        title = self._page_title(page, page_url)
        media, iframes = self._find_streams(page, page_url)
        folder = self.folder_var.get()
        origin = "{0.scheme}://{0.netloc}/".format(urlparse(page_url))

        # 1) Direct stream/video URLs found in the page
        for stream in media[:6]:
            if self.cancel_requested:
                return
            self.msg_queue.put(("log", f"   Trying stream: {stream[:90]}"))
            s_opts = {
                **opts,
                "outtmpl": os.path.join(folder, f"{title}.%(ext)s"),
                "http_headers": {"Referer": page_url, "Origin": origin.rstrip("/")},
                "noplaylist": True,
            }
            try:
                with yt_dlp.YoutubeDL(s_opts) as ydl:
                    ydl.download([stream])
                return
            except yt_dlp.utils.DownloadError as e:
                friendly = self._friendly(e)
                if friendly and "drm" in str(e).lower():
                    raise FriendlyError(friendly) from e
                continue

        # 2) Embedded players (Vimeo, JW Player, Brightcove, etc.)
        for frame in iframes[:6]:
            if self.cancel_requested:
                return
            self.msg_queue.put(("log", f"   Trying embedded player: {frame[:90]}"))
            f_opts = {**opts, "http_headers": {"Referer": page_url}, "noplaylist": True}
            try:
                with yt_dlp.YoutubeDL(f_opts) as ydl:
                    ydl.download([frame])
                return
            except yt_dlp.utils.DownloadError as e:
                friendly = self._friendly(e)
                if friendly and "drm" in str(e).lower():
                    raise FriendlyError(friendly) from e
                continue

        raise FriendlyError(
            "Couldn't find a downloadable video on that page. If the video only appears after "
            "you log in, set 'Use sign-in from' to your browser. Some players load the stream "
            "with scripts - in that case, open the browser's DevTools (F12) → Network tab, "
            "filter by 'm3u8', play the video, and paste that link here.")

    # ---------- Search for the best-quality upload ----------
    @staticmethod
    def _quality_score(info: dict) -> tuple:
        best = (0, 0, 0, 0.0)
        for f in info.get("formats") or []:
            if f.get("vcodec") in (None, "none"):
                continue
            height = f.get("height") or 0
            fps = int(f.get("fps") or 0)
            hdr = 1 if (f.get("dynamic_range") or "SDR") != "SDR" else 0
            br = float(f.get("vbr") or f.get("tbr") or 0)
            best = max(best, (height, fps, hdr, br))
        return best

    def _find_best_match(self, query: str) -> str | None:
        try:
            count = max(2, min(25, int(self.search_count_var.get())))
        except (tk.TclError, ValueError):
            count = 8
        if not self.search_best_var.get():
            count = 1
        self.msg_queue.put(("status", f"Searching YouTube for “{query}”…"))
        quiet = {**self._base_opts(), "skip_download": True}

        with yt_dlp.YoutubeDL({**quiet, "extract_flat": True}) as ydl:
            results = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
        entries = [e for e in (results or {}).get("entries") or [] if e]
        if not entries:
            return None
        if count == 1:
            return entries[0].get("url") or f"https://www.youtube.com/watch?v={entries[0]['id']}"

        scored = []
        with yt_dlp.YoutubeDL(quiet) as ydl:
            for i, e in enumerate(entries, 1):
                if self.cancel_requested:
                    return None
                link = e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}"
                self.msg_queue.put(("progress", i / len(entries) * 100,
                                    f"Checking quality {i}/{len(entries)}…", ""))
                try:
                    info = ydl.extract_info(link, download=False)
                except Exception:  # noqa: BLE001
                    continue
                if not info or info.get("is_live"):
                    continue
                scored.append((self._quality_score(info), info.get("title", "?"),
                               info.get("webpage_url", link)))

        if not scored:
            return None
        scored.sort(key=lambda s: s[0], reverse=True)
        self.msg_queue.put(("log", "   Quality ranking:"))
        for (h, fps, hdr, _br), title, _ in scored:
            tag = f"{h}p{fps if fps > 30 else ''}{' HDR' if hdr else ''}"
            self.msg_queue.put(("log", f"     {tag:>11}  {title[:60]}"))
        self.msg_queue.put(("log", f"   ✓ Picked: {scored[0][1]}"))
        return scored[0][2]

    # ---------- Progress ----------
    def _hook(self, d: dict):
        if self.cancel_requested:
            raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            if total:
                pct = done / total * 100
            elif d.get("fragment_count"):
                pct = (d.get("fragment_index") or 0) / d["fragment_count"] * 100
            else:
                pct = 0
            text = f"Downloading… {pct:5.1f}%"
            if d.get("speed"):
                text += f"  •  {d['speed'] / 1_048_576:.1f} MB/s"
            if d.get("eta") is not None:
                text += f"  •  {int(d['eta'])}s left"
            self.msg_queue.put(("progress", pct, text, ""))
        elif status == "finished":
            self.msg_queue.put(("log", f"   downloaded: {os.path.basename(d.get('filename', ''))}"))

    def _pp_hook(self, d: dict):
        if d.get("status") == "started":
            self.msg_queue.put(("status", f"Processing ({d.get('postprocessor', '')})…"))

    # ---------- Engine updates ----------
    def _auto_update(self):
        try:
            updated, msg = update_engine()
            mark_checked()
            if updated:
                self.msg_queue.put(("log", msg))
        except Exception:  # noqa: BLE001 - offline etc.; try again next launch
            pass

    def _manual_update(self):
        self.update_btn.config(state="disabled")
        self.status_var.set("Checking for a newer download engine…")

        def work():
            try:
                _, msg = update_engine()
                mark_checked()
            except Exception as e:  # noqa: BLE001
                msg = f"Couldn't check for updates: {e}"
            self.msg_queue.put(("update_done", msg))

        threading.Thread(target=work, daemon=True).start()

    def _cancel(self):
        self.cancel_requested = True
        self.status_var.set("Cancelling…")

    def _poll_queue(self):
        try:
            while True:
                msg = self.msg_queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, pct, text, _name = msg
                    self.progress["value"] = pct
                    self.status_var.set(text)
                elif kind == "status":
                    self.status_var.set(msg[1])
                elif kind == "log":
                    self._log(msg[1])
                elif kind == "update_done":
                    self.status_var.set(msg[1])
                    self._log(msg[1])
                    self.update_btn.config(state="normal")
                elif kind == "done":
                    text = msg[1]
                    self.status_var.set(text if len(text) < 90 else text[:87] + "…")
                    self._log(text)
                    if text == "Finished!":
                        self.progress["value"] = 100
                    self.download_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)


def main():
    root = tk.Tk()
    if sys.platform.startswith("linux"):
        try:
            ttk.Style().theme_use("clam")
        except tk.TclError:
            pass
    DownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
