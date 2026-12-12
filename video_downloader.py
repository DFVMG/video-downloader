"""
#1 Video App (formerly Video Downloader) - a simple desktop app built on yt-dlp.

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


def reload_engine() -> bool:
    """Switch to a freshly downloaded engine without reopening the app.
    Only call this when no other download is running."""
    global yt_dlp, ENGINE_SOURCE
    while ENGINE_PATH in sys.path:
        sys.path.remove(ENGINE_PATH)
    _drop_yt_dlp_modules()
    engine, source = _load_engine()
    if engine is None:
        return False
    yt_dlp, ENGINE_SOURCE = engine, source
    return True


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


SETTINGS_PATH = os.path.join(APP_SUPPORT, "settings.json")


def load_setting(key: str, default):
    try:
        with open(SETTINGS_PATH) as f:
            return json.load(f).get(key, default)
    except (OSError, ValueError):
        return default


_SETTINGS_LOCK = threading.Lock()


def save_setting(key: str, value):
    with _SETTINGS_LOCK:          # downloads running side by side may save at the same time
        try:
            try:
                with open(SETTINGS_PATH) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            data[key] = value
            os.makedirs(APP_SUPPORT, exist_ok=True)
            tmp = SETTINGS_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, SETTINGS_PATH)       # never leaves a half-written file
        except OSError:
            pass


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

APP_TITLE = "#1 Video App"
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


# How many stream / player candidates to try when digging a video out of a page.
# More than the old hard-coded 6: the real stream isn't always near the top
# of a page (playlists rarely called "master", several previews, etc.).
MAX_STREAM_TRIES = 24
MAX_IFRAME_TRIES = 12

FROZEN = getattr(sys, "frozen", False)   # True when running as the packaged .app
BROWSER_APPS = (   # (cookie name, app bundles that mean it's installed) - Firefox first: no Keychain prompt
    ("firefox", ("Firefox.app",)),
    ("chrome", ("Google Chrome.app",)),
    ("brave", ("Brave Browser.app",)),
    ("edge", ("Microsoft Edge.app",)),
    ("opera", ("Opera.app",)),
)
BROWSER_NAMES = {"firefox": "Firefox", "chrome": "Chrome", "brave": "Brave", "edge": "Edge",
                 "opera": "Opera", "safari": "Safari"}


def installed_browsers() -> list[str]:
    """Browsers on this Mac whose sign-in the app can borrow, best first."""
    roots = ("/Applications", os.path.expanduser("~/Applications"))
    found = [name for name, apps in BROWSER_APPS
             if any(os.path.isdir(os.path.join(r, a)) for r in roots for a in apps)]
    safari = os.path.expanduser(
        "~/Library/Containers/com.apple.Safari/Data/Library/Cookies/Cookies.binarycookies")
    if os.access(safari, os.R_OK):      # readable only if the app has Full Disk Access
        found.append("safari")
    return found


UPDATE_HINT = ("click 'Update engine'" if FROZEN
               else 'update yt-dlp: pip install -U "yt-dlp[default]"')


def find_deno() -> str | None:
    """Deno - the JavaScript helper the download engine needs to solve YouTube's puzzles.
    Bundled inside the app; also found if it's installed on the Mac."""
    candidates = []
    if FROZEN and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "deno", "deno"))  # type: ignore[attr-defined]
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "deno", "deno"))
    found = shutil.which("deno")
    if found:
        candidates.append(found)
    candidates += [os.path.expanduser("~/.deno/bin/deno"), "/opt/homebrew/bin/deno", "/usr/local/bin/deno"]
    for c in candidates:
        if c and os.path.isfile(c):
            if not os.access(c, os.X_OK):
                try:
                    os.chmod(c, 0o755)
                except OSError:
                    continue
            return c
    return None


DENO = find_deno()
if DENO:   # the engine looks for 'deno' on the PATH
    os.environ["PATH"] = os.path.dirname(DENO) + os.pathsep + os.environ.get("PATH", "")


class EngineLog:
    """Passes the download engine's warnings into the app's log (once each per download),
    instead of hiding them - they often explain a slow or failing download."""
    SKIP = ("falling back on generic", "extracting url", "the url you provided")

    def __init__(self, app):
        self.app = app
        self._seen = threading.local()

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        text = re.sub(r"^WARNING:\s*", "", str(msg)).strip()
        if not text or any(s in text.lower() for s in self.SKIP):
            return
        seen = getattr(self._seen, "set", None)
        key = (getattr(getattr(self.app, "_tl", None), "iid", None), text[:120])
        if seen is None:
            seen = self._seen.set = set()
        if key in seen:
            return
        seen.add(key)
        self.app.msg_queue.put(("log", "   ⚠ " + text[:300]))

    def error(self, msg):
        pass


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


class _ItemQueue(queue.Queue):
    """Message queue that tags anything posted from a download thread with that
    download's queue row, so several downloads can run at the same time."""

    def __init__(self, tl):
        super().__init__()
        self._tl = tl

    def put(self, item, block=True, timeout=None):
        iid = getattr(self._tl, "iid", None)
        if iid:
            item = ("item", iid, item)
        super().put(item, block, timeout)


# --- "Always MP4": make every video play in QuickTime / iPhone / TV ----------
MP4_VIDEO_OK = {"h264", "hevc"}            # codecs Apple players handle in MP4
MP4_AUDIO_OK = {"aac", "mp3", "alac", "ac3", "eac3"}
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}


def probe_media(ffprobe: str, path: str) -> dict:
    import subprocess
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,height,color_transfer:format=duration",
         "-of", "json", path],
        capture_output=True, text=True, timeout=60)
    data = json.loads(out.stdout or "{}")
    info = {"vcodec": None, "acodec": None, "height": 0, "hdr": False,
            "duration": float((data.get("format") or {}).get("duration") or 0)}
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and info["vcodec"] is None:
            info["vcodec"] = s.get("codec_name")
            info["height"] = int(s.get("height") or 0)
            info["hdr"] = s.get("color_transfer") in HDR_TRANSFERS
        elif s.get("codec_type") == "audio" and info["acodec"] is None:
            info["acodec"] = s.get("codec_name")
    return info


def _video_bitrate(height: int, hevc: bool) -> str:
    table = [(480, 2.5), (720, 5), (1080, 8), (1440, 16), (2160, 35), (99999, 60)]
    mbps = next(m for h, m in table if height <= h)
    return f"{mbps * (0.7 if hevc else 1):.1f}M"


def convert_to_mp4(ffmpeg: str, path: str, on_progress=None, is_cancelled=None) -> str:
    """Return the path of a QuickTime-friendly MP4 for `path`.
    Copies streams when they're already compatible (instant, lossless);
    otherwise re-encodes with the Mac's hardware encoder."""
    import subprocess
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
    if not os.path.exists(ffprobe):
        ffprobe = shutil.which("ffprobe") or ffprobe
    m = probe_media(ffprobe, path)
    if m["vcodec"] is None:                      # audio-only or unreadable: leave it
        return path

    v_ok = m["vcodec"] in MP4_VIDEO_OK
    a_ok = m["acodec"] is None or m["acodec"] in MP4_AUDIO_OK
    if path.lower().endswith(".mp4") and v_ok and a_ok and m["vcodec"] != "hevc":
        return path                              # already perfect

    base = os.path.splitext(path)[0]
    out = base + (".converted.mp4" if path.lower().endswith(".mp4") else ".mp4")
    use_hevc = m["height"] > 1080 or m["hdr"]

    def build(encoder: str) -> list[str]:
        cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
               "-progress", "pipe:1", "-i", path, "-map", "0:v:0", "-map", "0:a:0?"]
        if v_ok:
            cmd += ["-c:v", "copy"]
            if m["vcodec"] == "hevc":
                cmd += ["-tag:v", "hvc1"]        # needed for QuickTime to play HEVC
        elif encoder == "hw":
            if use_hevc:
                cmd += ["-c:v", "hevc_videotoolbox", "-tag:v", "hvc1",
                        "-b:v", _video_bitrate(m["height"], True)]
                if m["hdr"]:
                    cmd += ["-pix_fmt", "p010le", "-profile:v", "main10"]
            else:
                cmd += ["-c:v", "h264_videotoolbox", "-b:v", _video_bitrate(m["height"], False)]
        else:                                    # software fallback
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
        cmd += ["-c:a", "copy"] if a_ok else ["-c:a", "aac", "-b:a", "192k"]
        cmd += ["-movflags", "+faststart", out]
        return cmd

    attempts = ["hw", "sw"] if not v_ok else ["copy"]
    last_err = ""
    for enc in attempts:
        proc = subprocess.Popen(build(enc), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)
        for line in proc.stdout:  # type: ignore[union-attr]
            if is_cancelled and is_cancelled():
                proc.kill()
                break
            if line.startswith("out_time_us=") and m["duration"] and on_progress:
                try:
                    secs = int(line.split("=", 1)[1]) / 1e6
                    on_progress(min(100.0, secs / m["duration"] * 100), enc != "copy" and not v_ok)
                except ValueError:
                    pass
        proc.wait()
        if is_cancelled and is_cancelled():
            if os.path.exists(out):
                os.remove(out)
            raise yt_dlp.utils.DownloadCancelled("Cancelled by user")
        if proc.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 0:
            if out.endswith(".converted.mp4"):
                os.replace(out, path)
                return path
            return out
        last_err = (proc.stderr.read() if proc.stderr else "")[-300:]
        if os.path.exists(out):
            os.remove(out)
    raise RuntimeError(f"Couldn't convert to MP4: {last_err.strip() or 'ffmpeg failed'}")


def make_mp4_postprocessor(app):
    """A yt-dlp post-processor that runs convert_to_mp4 on each finished video."""
    class AlwaysMP4(yt_dlp.postprocessor.PostProcessor):
        def run(self, info):
            path = info.get("filepath")
            if not path or not os.path.exists(path):
                return [], info

            def progress(pct, encoding):
                verb = "Converting to MP4" if encoding else "Packaging as MP4"
                app.msg_queue.put(("progress", pct, f"{verb}… {pct:5.1f}%", ""))

            new = convert_to_mp4(app.ffmpeg_path, path, progress, lambda: app.cancel_requested)
            if new != path:
                info["filepath"], info["ext"] = new, "mp4"
                app.msg_queue.put(("log", f"   saved as MP4: {os.path.basename(new)}"))
                return [path], info               # yt-dlp deletes the original
            return [], info
    return AlwaysMP4(None)


class DownloaderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1100x760")
        self.root.minsize(860, 560)

        self._tl = threading.local()                 # which download a thread belongs to
        self.msg_queue: "queue.Queue[tuple]" = _ItemQueue(self._tl)
        self.worker: threading.Thread | None = None  # unused; kept for older code paths
        self.qitems: dict[str, dict] = {}      # queue row id -> {"url", "opts", "state"}
        self._qseq = 0
        self.ffmpeg_path = find_ffmpeg()
        self.has_ffmpeg = self.ffmpeg_path is not None

        self._build_ui()
        self.root.after(100, self._poll_queue)
        self.root.after(5000, self._q_watch)
        self.root.after(8000, lambda: self._sweep_leftovers(auto=True))

        if yt_dlp is None:
            self._log('yt-dlp is not installed. Run:  pip install -U "yt-dlp[default]"')
            self.download_btn.config(state="disabled")
        else:
            self._log(f"Download engine: yt-dlp {engine_version()} ({ENGINE_SOURCE})")
            self._log("YouTube helper (Deno): " + ("ready" if DENO else
                      "not found - YouTube downloads may be slow or fail. Update the app to get it."))
            if FROZEN and should_auto_check():
                # Quietly keep the engine current - sites change often.
                threading.Thread(target=self._auto_update, daemon=True).start()
        if FROZEN:
            try:
                import app_update
                self._log(f"App version: build {app_update.build_info().get('build', '?')}")
                if app_update.should_check():
                    threading.Thread(target=self._check_app_update, args=(False,), daemon=True).start()
            except Exception:  # noqa: BLE001
                pass
        if not self.has_ffmpeg:
            self._log("Note: ffmpeg not found. Streamed videos, MP3 conversion and quality "
                      "above ~720p need it. Install it in Terminal:  brew install ffmpeg")

    # ---------- per-download state (each download thread sees its own) ----------
    def _my_item(self) -> dict | None:
        iid = getattr(getattr(self, "_tl", None), "iid", None)
        return getattr(self, "qitems", {}).get(iid) if iid else None

    @property
    def cancel_requested(self) -> bool:
        it = self._my_item()
        return bool(it and (it.get("cancel") or it.get("state") == "removed"))

    @cancel_requested.setter
    def cancel_requested(self, value: bool):
        it = self._my_item()
        if it is not None:
            it["cancel"] = value

    @property
    def _title_sent(self) -> bool:
        it = self._my_item()
        return bool(it.get("title_sent")) if it else True

    @_title_sent.setter
    def _title_sent(self, value: bool):
        it = self._my_item()
        if it is not None:
            it["title_sent"] = value

    BAR_COLORS = {"downloading": (10, 132, 255), "converting": (255, 149, 0),
                  "done": (48, 176, 80), "failed": (230, 60, 60), "idle": (160, 160, 165)}

    def _bar_image(self, pct: float, kind: str):
        """A small rounded progress bar picture (cached per colour and percent)."""
        p = int(max(0, min(100, pct)))
        key = (kind, p)
        if key in self._bar_cache:
            return self._bar_cache[key]
        try:
            from PIL import Image, ImageDraw, ImageTk
        except Exception:  # noqa: BLE001 - no Pillow: text-only progress
            self._bar_cache[key] = ""
            return ""
        W, H, S = 132, 12, 3                       # draw 3x, scale down = smooth edges
        img = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, W * S - 1, H * S - 1], radius=H * S // 2, fill=(225, 225, 230, 255))
        fill_w = int(W * S * p / 100)
        if fill_w > 0:
            d.rounded_rectangle([0, 0, max(fill_w, H * S) - 1, H * S - 1], radius=H * S // 2,
                                fill=self.BAR_COLORS.get(kind, self.BAR_COLORS["idle"]) + (255,))
        img = img.resize((W, H), Image.LANCZOS)
        canvas = Image.new("RGBA", (W + 6, 20), (0, 0, 0, 0))
        canvas.paste(img, (4, 4), img)
        photo = ImageTk.PhotoImage(canvas)
        self._bar_cache[key] = photo
        return photo

    def _set_bar(self, iid: str, pct: float, kind: str, label: str | None = None):
        """Update one queue row's progress bar and the percent next to it."""
        if not self.qtree.exists(iid):
            return
        it = self.qitems.get(iid)
        if it is not None:
            it["bar"] = (pct, kind)
        text = label if label is not None else f"  {pct:4.0f}%"
        self.qtree.item(iid, image=self._bar_image(pct, kind), text=text)

    def _active_ids(self) -> list[str]:
        return [i for i, it in self.qitems.items() if it["state"] == "active"]

    def _max_parallel(self) -> int:
        try:
            return max(1, min(8, int(self.parallel_var.get())))
        except (tk.TclError, ValueError, AttributeError):
            return 3

    def _stream_speed(self) -> int:
        """How many chunks of a streamed (HLS/DASH) video download at once.
        More = faster, but a few servers rate-limit aggressive fetching."""
        try:
            return max(1, min(16, int(self.stream_speed_var.get())))
        except (tk.TclError, ValueError, AttributeError):
            return 8

    # ---------- UI ----------
    def _build_ui(self):
        pad = {"padx": 10, "pady": 6}
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=8)

        frm = ttk.Frame(self.notebook)
        self.notebook.add(frm, text="  Videos  ")
        frm.columnconfigure(1, weight=1)

        tor = ttk.Frame(self.notebook)
        self.notebook.add(tor, text="  Torrents  ")
        try:
            from torrent_tab import TorrentTab
            self.torrents = TorrentTab(tor, load_setting, save_setting)
        except Exception as e:  # noqa: BLE001 - never let the torrent tab break the video tab
            ttk.Label(tor, text=f"The Torrents tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")
        conv = ttk.Frame(self.notebook)
        self.notebook.add(conv, text="  Convert  ")
        try:
            from convert_tab import ConvertTab
            self.converter = ConvertTab(conv, self.ffmpeg_path, load_setting, save_setting)
        except Exception as e:  # noqa: BLE001 - never let the converter break the other tabs
            ttk.Label(conv, text=f"The Convert tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")
        clips = ttk.Frame(self.notebook)
        self.notebook.add(clips, text="  Clips  ")
        try:
            from clips_tab import ClipsTab

            def send_to_convert(paths):
                if getattr(self, "converter", None):
                    self.converter.add_paths(paths)
                    self.notebook.select(conv)

            def send_to_upscale(paths):
                if getattr(self, "upscaler", None):
                    self.upscaler.add_paths(paths)
                    self.notebook.select(up)

            self.clips = ClipsTab(clips, self.ffmpeg_path, load_setting, save_setting, send_to_convert,
                                  send_to_upscale)
        except Exception as e:  # noqa: BLE001 - never let the viewer break the other tabs
            ttk.Label(clips, text=f"The Clips tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")
        up = ttk.Frame(self.notebook)
        self.notebook.add(up, text="  Upscale  ")
        try:
            from upscale_tab import UpscaleTab
            self.upscaler = UpscaleTab(up, self.ffmpeg_path, load_setting, save_setting)

            def upscaled(path):
                if getattr(self, "clips", None):
                    self.clips.refresh(os.path.dirname(path))
            self.upscaler.on_finished = upscaled
        except Exception as e:  # noqa: BLE001 - never let the upscaler break the other tabs
            ttk.Label(up, text=f"The Upscale tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")
        srt = ttk.Frame(self.notebook)
        self.notebook.add(srt, text="  Sort  ")
        try:
            from sort_tab import SortTab

            def open_in_clips(path):
                if getattr(self, "clips", None):
                    self.notebook.select(clips)
                    if os.path.isdir(path):
                        self.clips.show_folder(path)
                    else:
                        self.clips.show_path(path)

            def clips_folder():
                c = getattr(self, "clips", None)
                return c.folder_var.get() if c else self.folder_var.get()

            def sorted_done():
                if getattr(self, "clips", None):
                    self.clips.refresh()
            self.sorter = SortTab(srt, self.ffmpeg_path, load_setting, save_setting, open_in_clips,
                                  clips_folder, sorted_done)
        except Exception as e:  # noqa: BLE001 - never let the sorter break the other tabs
            ttk.Label(srt, text=f"The Sort tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")
        try:
            self.notebook.select(int(load_setting("last_tab", 0) or 0))
        except tk.TclError:
            pass
        self.notebook.bind("<<NotebookTabChanged>>", lambda e: save_setting(
            "last_tab", self.notebook.index(self.notebook.select())))

        ttk.Label(frm, text="Page link or search:").grid(row=0, column=0, sticky="w", **pad)
        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(frm, textvariable=self.url_var)
        self.url_entry.grid(row=0, column=1, sticky="ew", **pad)
        self.url_entry.focus()
        ttk.Button(frm, text="Clear", command=self._clear_url).grid(row=0, column=2, **pad)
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

        ttk.Label(frm, text="Video file:").grid(row=3, column=0, sticky="w", **pad)
        cont_frame = ttk.Frame(frm)
        cont_frame.grid(row=3, column=1, columnspan=3, sticky="w", **pad)
        self.container_var = tk.StringVar(value=load_setting("container", "mp4"))
        self.container_radios = [
            ttk.Radiobutton(cont_frame, text="MP4 - plays on Mac, iPhone & TV", value="mp4",
                            variable=self.container_var, command=self._save_container),
            ttk.Radiobutton(cont_frame, text="MKV - original quality, play in VLC/IINA",
                            value="mkv", variable=self.container_var, command=self._save_container),
        ]
        self.container_radios[0].pack(side="left")
        self.container_radios[1].pack(side="left", padx=16)

        ttk.Label(frm, text="Use sign-in from:").grid(row=4, column=0, sticky="w", **pad)
        signin = ttk.Frame(frm)
        signin.grid(row=4, column=1, columnspan=3, sticky="w", **pad)
        self.browser_var = tk.StringVar(value="Don't use")
        ttk.Combobox(signin, textvariable=self.browser_var, state="readonly",
                     values=list(BROWSERS.keys()), width=14).pack(side="left")
        ttk.Label(signin, text="  for sites you're logged into (courses, members-only pages)",
                  foreground="#666").pack(side="left")

        opts_frame = ttk.Frame(frm)
        opts_frame.grid(row=5, column=1, columnspan=3, sticky="w", **pad)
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

        ttk.Label(frm, text="Save to:").grid(row=6, column=0, sticky="w", **pad)
        self.folder_var = tk.StringVar(value=DEFAULT_FOLDER)
        ttk.Entry(frm, textvariable=self.folder_var).grid(row=6, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Button(frm, text="Browse…", command=self._browse).grid(row=6, column=3, **pad)

        btns = ttk.Frame(frm)
        btns.grid(row=7, column=0, columnspan=4, sticky="ew", **pad)
        self.download_btn = ttk.Button(btns, text="Add to queue", command=self._start)
        self.download_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Button(btns, text="Open folder", command=self._open_folder).pack(side="right")
        self.update_btn = ttk.Button(btns, text="Update engine", command=self._manual_update)
        self.update_btn.pack(side="right", padx=8)
        self.app_update_btn = ttk.Button(btns, text="Check for app update",
                                         command=lambda: threading.Thread(
                                             target=self._check_app_update, args=(True,),
                                             daemon=True).start())
        self.app_update_btn.pack(side="right")

        # ---- download queue ----
        qf = ttk.Frame(frm)
        qf.grid(row=8, column=0, columnspan=4, sticky="nsew", **pad)
        frm.rowconfigure(8, weight=2)
        ttk.Style().configure("Queue.Treeview", rowheight=26)
        self.qtree = ttk.Treeview(qf, columns=("item", "status"), show="tree headings", height=6,
                                  selectmode="extended", style="Queue.Treeview")
        self.qtree.heading("#0", text="Progress")
        self.qtree.column("#0", width=200, stretch=False, anchor="w")
        self.qtree.heading("item", text="Queue - paste links one after another")
        self.qtree.heading("status", text="Status")
        self.qtree.column("item", width=430, stretch=True, anchor="w")
        self.qtree.column("status", width=240, stretch=False, anchor="w")
        self._bar_cache: dict = {}
        qsb = ttk.Scrollbar(qf, command=self.qtree.yview)
        self.qtree.configure(yscrollcommand=qsb.set)
        self.qtree.pack(side="left", fill="both", expand=True)
        qsb.pack(side="right", fill="y")
        qb = ttk.Frame(frm)
        qb.grid(row=9, column=0, columnspan=4, sticky="ew", padx=10)
        ttk.Button(qb, text="Remove", command=self._q_remove).pack(side="left")
        ttk.Button(qb, text="Clear finished", command=self._q_clear_finished).pack(side="left", padx=8)
        ttk.Button(qb, text="Retry failed", command=self._q_retry).pack(side="left")
        ttk.Button(qb, text="↻ Refresh", command=self._q_refresh).pack(side="left", padx=(8, 0))
        ttk.Button(qb, text="Clean up leftovers",
                   command=lambda: self._sweep_leftovers(auto=False)).pack(side="left", padx=(8, 0))
        ttk.Label(qb, text="Download at once:").pack(side="left", padx=(18, 4))
        self.parallel_var = tk.IntVar(value=int(load_setting("video_parallel", 3) or 3))
        ttk.Spinbox(qb, from_=1, to=8, width=3, textvariable=self.parallel_var,
                    command=self._on_parallel).pack(side="left")
        ttk.Label(qb, text="Chunks at once:").pack(side="left", padx=(18, 4))
        self.stream_speed_var = tk.IntVar(value=int(load_setting("stream_speed", 8) or 8))
        ttk.Spinbox(qb, from_=1, to=16, width=3, textvariable=self.stream_speed_var,
                    command=self._on_stream_speed).pack(side="left")
        self.q_count_var = tk.StringVar(value="")
        ttk.Label(qb, textvariable=self.q_count_var, foreground="#666").pack(side="right")

        self.progress = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.progress.grid(row=10, column=0, columnspan=4, sticky="ew", **pad)
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(frm, textvariable=self.status_var).grid(row=11, column=0, columnspan=4, sticky="w", padx=10)

        log_frame = ttk.Frame(frm)
        log_frame.grid(row=12, column=0, columnspan=4, sticky="nsew", **pad)
        frm.rowconfigure(12, weight=1)
        self.log = tk.Text(log_frame, height=5, wrap="word", state="disabled")
        sb = ttk.Scrollbar(log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        lb = ttk.Frame(frm)
        lb.grid(row=13, column=0, columnspan=4, sticky="ew", padx=10, pady=(0, 8))
        ttk.Button(lb, text="Export log as PDF…", command=self._export_log_pdf).pack(side="left")
        ttk.Button(lb, text="Clear log", command=self._clear_log).pack(side="left", padx=8)

        self.url_entry.bind("<Return>", lambda e: self._start())   # only in the link box

    def _on_mode(self):
        audio = self.mode_var.get() == "audio"
        self.quality_box.config(state="disabled" if audio else "readonly")
        for rb in self.container_radios:
            rb.config(state="disabled" if audio else "normal")

    def _save_container(self):
        save_setting("container", self.container_var.get())

    def _ydl(self, opts: dict):
        """YoutubeDL for a download, with the 'Always MP4' step added when chosen."""
        ydl = yt_dlp.YoutubeDL(opts)
        if opts.get("_want_mp4"):
            ydl.add_post_processor(make_mp4_postprocessor(self), when="post_process")
        return ydl

    def _clear_url(self):
        self.url_var.set("")
        self.url_entry.focus()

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

    def _clear_log(self):
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.config(state="disabled")
        self.status_var.set("Log cleared.")

    def _export_log_pdf(self):
        text = self.log.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo(APP_TITLE, "The log is empty - nothing to export.")
            return
        stamp = time.strftime("%Y-%m-%d %H-%M")
        path = filedialog.asksaveasfilename(
            title="Export log as PDF", defaultextension=".pdf",
            initialdir=os.path.join(os.path.expanduser("~"), "Downloads"),
            initialfile=f"1 Video App log {stamp}.pdf",
            filetypes=[("PDF document", "*.pdf")])
        if not path:
            return
        try:
            from pdf_export import text_to_pdf
            pages = text_to_pdf(text, path, "#1 Video App log")
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(APP_TITLE, f"Couldn't save the PDF:\n{e}")
            return
        self.status_var.set(f"Saved {os.path.basename(path)} ({pages} page{'s' if pages != 1 else ''}).")
        import subprocess
        subprocess.Popen(["open", "-R", path])      # show it in Finder

    def _log(self, text: str):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    # ---------- Options ----------
    def _base_opts(self) -> dict:
        opts = {"quiet": True, "no_warnings": False}
        if not hasattr(self, "_engine_log"):
            self._engine_log = EngineLog(self)
        opts["logger"] = self._engine_log
        if DENO:
            opts["js_runtimes"] = {"deno": {"path": DENO}}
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
            "concurrent_fragment_downloads": self._stream_speed(),   # streamed (chunked) video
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
        else:
            container = self.container_var.get()
            if height == MAX:
                sort = ["res", "fps", "hdr:12"]
                if container == "mp4":
                    # Same resolution: prefer streams that need no conversion
                    sort += ["vcodec:h264", "acodec:aac"]
                opts["format_sort"] = sort + ["br"]
                opts["format"] = "bv*+ba/b" if self.has_ffmpeg else "b"
            else:
                h = f"[height<={height}]" if height else ""
                if self.has_ffmpeg:
                    opts["format"] = f"bv*{h}[ext=mp4]+ba[ext=m4a]/bv*{h}+ba/b{h}/b"
                else:
                    opts["format"] = f"b{h}[ext=mp4]/b{h}/b"

            if self.has_ffmpeg:
                if container == "mkv":
                    opts["merge_output_format"] = "mkv"
                    opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer",
                                               "preferedformat": "mkv"}]
                else:
                    opts["merge_output_format"] = "mp4/mkv"
                    opts["_want_mp4"] = True     # convert anything that isn't Apple-friendly
        return opts

    # ---------- Start / run ----------
    def _start(self):
        """Add the link (with the current settings) to the queue, then keep going."""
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
        if any(it["url"] == url and it["state"] in ("waiting", "active") for it in self.qitems.values()):
            self.status_var.set("That link is already in the queue.")
            self.url_var.set("")
            return
        if any(it["url"] == url and it["state"] == "done" for it in self.qitems.values()) \
                and getattr(self, "_dup_warned", None) != url:
            self._dup_warned = url
            self.status_var.set("You already downloaded that one - it's in your folder. "
                                "Press Add again to download it a second time.")
            return
        self._dup_warned = None

        self._qseq += 1
        iid = f"q{self._qseq}"
        mode = "MP3" if self.mode_var.get() == "audio" else self.container_var.get().upper()
        self.qitems[iid] = {"url": url, "opts": self._build_options(), "state": "waiting",
                            "label": url, "mode": mode}
        self.qtree.insert("", "end", iid=iid, values=(url, f"Waiting  ({mode})"))
        self._set_bar(iid, 0, "idle", "  waiting")
        self.qtree.see(iid)
        self.url_var.set("")            # ready for the next link
        self.url_entry.focus()
        self._q_update_count()
        self._kick()

    def _on_parallel(self):
        save_setting("video_parallel", self._max_parallel())
        self._kick()                       # raising the limit starts more right away

    def _on_stream_speed(self):
        save_setting("stream_speed", self._stream_speed())

    def _kick(self):
        """Start waiting links until 'Download at once' downloads are running."""
        while len(self._active_ids()) < self._max_parallel():
            nxt = next((iid for iid in self.qtree.get_children()
                        if self.qitems.get(iid, {}).get("state") == "waiting"), None)
            if not nxt:
                break
            it = self.qitems[nxt]
            it.update(state="active", cancel=False, title_sent=False, pct=0.0,
                      seen=time.time(), stalled=False)
            self.qtree.set(nxt, "status", "Starting…")
            self._set_bar(nxt, 0, "downloading")
            self._log(f"[{nxt[1:]}] → {it['url']}")
            t = threading.Thread(target=self._worker, args=(nxt, it["url"], it["opts"]), daemon=True)
            it["thread"] = t
            t.start()
        self.cancel_btn.config(state="normal" if self._active_ids() else "disabled")
        self._q_update_count()
        self._update_overall()

    def _worker(self, iid: str, url: str, opts: dict):
        self._tl.iid = iid                 # tags this thread's messages with its row
        try:
            self._run(url, opts)
        finally:
            self._tl.iid = None

    def _update_overall(self, text: str | None = None):
        active = self._active_ids()
        if not active:
            return
        pcts = [self.qitems[i].get("pct", 0.0) for i in active]
        self.progress["value"] = sum(pcts) / len(pcts)
        if len(active) > 1:
            self.status_var.set(f"{len(active)} downloading at once  •  "
                                f"{sum(pcts) / len(pcts):.0f}% overall")
        elif text:
            self.status_var.set(text)

    def _q_update_count(self):
        states = [it["state"] for it in self.qitems.values()]
        waiting, active = states.count("waiting"), states.count("active")
        done, failed = states.count("done"), states.count("failed")
        parts = []
        if active:
            parts.append(f"{active} downloading")
        if waiting:
            parts.append(f"{waiting} waiting")
        done += getattr(self, "q_done_total", 0)
        if done:
            parts.append(f"{done} done")
        if failed:
            parts.append(f"{failed} failed")
        cancelled = states.count("cancelled")
        if cancelled:
            parts.append(f"{cancelled} cancelled")
        self.q_count_var.set("  •  ".join(parts))

    def _q_remove(self):
        for iid in self.qtree.selection():
            if self.qitems.get(iid, {}).get("state") == "active":
                self.qitems[iid]["cancel"] = True     # removing an active one cancels it
                self.qitems[iid]["state"] = "removed"
            else:
                self.qitems.pop(iid, None)
            self.qtree.delete(iid)
        self._q_update_count()

    def _q_drop_finished(self, iid: str):
        """A finished download leaves the queue on its own (failed ones stay for Retry)."""
        if self.qitems.get(iid, {}).get("state") != "done":
            return
        self.qitems.pop(iid, None)
        if self.qtree.exists(iid):
            self.qtree.delete(iid)
        self.q_done_total = getattr(self, "q_done_total", 0) + 1
        self._q_update_count()

    def _q_clear_finished(self):
        for iid in list(self.qtree.get_children()):
            if self.qitems.get(iid, {}).get("state") in ("done", "failed", "cancelled"):
                self.qitems.pop(iid, None)
                self.qtree.delete(iid)
        self._q_update_count()

    # ---------- Leftover pieces of unfinished downloads ----------
    def _busy_files(self) -> set[str]:
        busy = set()
        for it in self.qitems.values():
            if it["state"] in ("active", "waiting"):
                busy |= set(it.get("files", ()))
        return busy

    def _clean_item(self, iid: str, it: dict):
        """A download failed or was cancelled: remove the pieces it left behind
        (unless a restarted copy of it is still using them)."""
        files = set(it.get("files", ()))
        if not files:
            return
        busy = self._busy_files()
        import cleanup

        def work():
            pieces = set()
            for f in files:
                pieces.update(cleanup.pieces_for(f))
            pieces = {p for p in pieces
                      if not any(p.startswith(b.split(".part")[0]) for b in busy)}
            if not pieces:
                return
            trash = [p for p in pieces if p.endswith(".part") and "-Frag" not in p]
            n, freed = cleanup.remove(sorted(pieces - set(trash)), trash)
            if n:
                self.msg_queue.put(("log", f"[{iid[1:]}] Cleaned up {n} leftover piece{'s' if n != 1 else ''} "
                                           f"({cleanup.human(freed)})."))
        threading.Thread(target=work, daemon=True).start()

    def _sweep_leftovers(self, auto: bool):
        """Find leftovers of unfinished downloads in the download folder and remove them.
        auto: quietly, only ones untouched for 15 minutes. Button: asks first."""
        import cleanup
        folder = self.folder_var.get()
        busy = self._busy_files()
        if auto:
            if getattr(self, "_sweeping", False):
                return
            self._sweeping = True

            def work():
                try:
                    groups = cleanup.find_leftovers(folder, 900, busy)
                    if not groups:
                        return
                    n, freed = cleanup.remove(sum((g["delete"] for g in groups), []),
                                              sum((g["trash"] for g in groups), []))
                    if n:
                        names = ", ".join(g["name"] for g in groups[:3]) + ("…" if len(groups) > 3 else "")
                        self.msg_queue.put(("log", f"Cleaned up leftovers of {len(groups)} unfinished "
                                                   f"download{'s' if len(groups) != 1 else ''} ({n} files, "
                                                   f"{cleanup.human(freed)}): {names}. Any .part file went "
                                                   "to the Trash."))
                finally:
                    self._sweeping = False
            threading.Thread(target=work, daemon=True).start()
            return
        groups = cleanup.find_leftovers(folder, 60, busy)
        if not groups:
            self.status_var.set("No leftovers to clean up - your download folder is tidy.")
            return
        total = sum(g["bytes"] for g in groups)
        count = sum(len(g["delete"]) + len(g["trash"]) for g in groups)
        names = "\n".join("•  " + g["name"] for g in groups[:8]) + ("\n…" if len(groups) > 8 else "")
        if not messagebox.askyesno(
                APP_TITLE,
                f"Found leftovers of {len(groups)} unfinished download{'s' if len(groups) != 1 else ''} "
                f"({count} files, {cleanup.human(total)}):\n\n{names}\n\nRemove them? Stream chunks are "
                "deleted; any .part file goes to the Trash. Finished videos aren't touched."):
            return
        n, freed = cleanup.remove(sum((g["delete"] for g in groups), []),
                                  sum((g["trash"] for g in groups), []))
        self.status_var.set(f"Cleaned up {n} leftover files ({cleanup.human(freed)}).")
        self._log(f"Cleaned up {n} leftover files ({cleanup.human(freed)}).")

    STALL_SECONDS = 90

    @staticmethod
    def _disk_bytes(it: dict) -> int:
        """How much this download has written so far (the file plus its stream chunks)."""
        import cleanup
        total, seen = 0, set()
        for f in it.get("files", ()):
            for p in [f] + cleanup.pieces_for(f):
                if p in seen:
                    continue
                seen.add(p)
                try:
                    total += os.path.getsize(p)
                except OSError:
                    pass
        return total

    def _q_watch(self):
        """Mark downloads that haven't moved for a while as stalled."""
        now = time.time()
        for iid, it in self.qitems.items():
            if it["state"] != "active":
                continue
            size = self._disk_bytes(it)
            if size != it.get("disk", -1):          # still writing - slow, but not stuck
                if it.get("disk", -1) >= 0 and it.get("stalled") and self.qtree.exists(iid):
                    self.qtree.set(iid, "status", "Downloading (slow)")
                    self._set_bar(iid, it.get("pct", 0), "downloading")
                it["disk"] = size
                it["seen"] = max(it.get("seen", now), now) if size else it.get("seen", now)
                it["stalled"] = False
                continue
            if it.get("stalled"):
                continue
            bar_pct, bar_kind = it.get("bar", (0, "downloading"))
            if bar_kind == "converting" or bar_pct >= 99.5:
                continue                        # joining/converting can be quiet for a while
            if now - it.get("seen", now) > self.STALL_SECONDS and self.qtree.exists(iid):
                it["stalled"] = True
                self.qtree.set(iid, "status", "Stalled - click ↻ Refresh")
                self._set_bar(iid, it.get("pct", 0), "failed", f"  {it.get('pct', 0):4.0f}%")
        self.root.after(5000, self._q_watch)

    def _q_refresh(self):
        """Restart stuck downloads: the selected ones, or every stalled/failed one."""
        rows = list(self.qtree.get_children())
        sel = [i for i in self.qtree.selection() if i in self.qitems]
        targets = [i for i in sel if self.qitems[i]["state"] != "waiting"] if sel else \
            [i for i in rows if self.qitems.get(i, {}).get("stalled")
             or self.qitems.get(i, {}).get("state") in ("failed", "cancelled")]
        if not targets:
            self.status_var.set("Nothing looks stuck. To restart one anyway, click it in the list, "
                                "then click ↻ Refresh.")
            return
        for old in targets:
            it = self.qitems[old]
            if it["state"] == "active":
                it["cancel"] = True             # the old attempt stops at its next step
                it["state"] = "removed"
            else:
                self.qitems.pop(old, None)
            self._qseq += 1
            new = f"q{self._qseq}"
            self.qitems[new] = {"url": it["url"], "opts": dict(it["opts"]), "state": "waiting",
                                "label": it.get("label", it["url"]), "mode": it["mode"],
                                "files": set(it.get("files", ()))}   # keep pieces: it resumes
            pos = rows.index(old) if old in rows else "end"
            self.qtree.insert("", pos, iid=new, values=(it.get("label", it["url"]), f"Waiting  ({it['mode']})"))
            if self.qtree.exists(old):
                self.qtree.delete(old)
            self._set_bar(new, 0, "idle", "  waiting")
            self._log(f"[{old[1:]}] ↻ Restarting as [{new[1:]}] - it picks up where it left off "
                      "when the site allows.")
        self.status_var.set(f"Restarted {len(targets)} download{'s' if len(targets) != 1 else ''}.")
        self._q_update_count()
        self._kick()

    def _q_retry(self):
        for iid in self.qtree.get_children():
            it = self.qitems.get(iid)
            if it and it["state"] in ("failed", "cancelled"):
                it["state"] = "waiting"
                self.qtree.set(iid, "status", f"Waiting  ({it['mode']})")
                self._set_bar(iid, 0, "idle", "  waiting")
        self._q_update_count()
        self._kick()

    @staticmethod
    def _is_link(text: str) -> bool:
        t = text.lower().strip()
        return t.startswith(("http://", "https://", "www.")) or bool(
            re.match(r"^[\w-]+(\.[\w-]+)+/", t))

    @staticmethod
    def _normalize_link(text: str) -> str:
        t = text.strip()
        return t if t.lower().startswith(("http://", "https://")) else "https://" + t

    # Video servers whose links only work when the request says which site it came from
    CDN_SITES = {
        "xhcdn.com": "https://xhamster.com/",
        "xhpingcdn.com": "https://xhamster.com/",
        "xvideos-cdn.com": "https://www.xvideos.com/",
        "xnxx-cdn.com": "https://www.xnxx.com/",   # XNXX video CDN (hls-cdn*.xnxx-cdn.com)
        "phncdn.com": "https://www.pornhub.com/",   # PornHub video CDN (di./cv./ev./video-hw.)
        "rdtcdn.com": "https://www.redtube.com/",   # RedTube video CDN (ev-*.rdtcdn.com)
        "ypncdn.com": "https://www.youporn.com/",   # YouPorn video CDN (ev-*.ypncdn.com)
        "vimeocdn.com": "https://vimeo.com/",
        "dmcdn.net": "https://www.dailymotion.com/",
        "ttvnw.net": "https://www.twitch.tv/",
        "sb-cd.com": "https://spankbang.com/",   # SpankBang video CDN (hls-*.sb-cd.com)
    }
    DIRECT_MEDIA_RE = re.compile(r"\.(m3u8|mpd|mp4|m4v|webm|mov|ts|m4s)(\?|$|/)", re.I)

    @classmethod
    def _direct_stream_headers(cls, url: str) -> dict | None:
        """Referer/Origin for a pasted stream or file link (None for normal page links)."""
        u = urlparse(url)
        if not cls.DIRECT_MEDIA_RE.search(u.path):
            return None
        host = (u.hostname or "").lower()
        site = next((v for k, v in cls.CDN_SITES.items() if host == k or host.endswith("." + k)), None)
        if not site:
            parts = host.split(".")
            base = ".".join(parts[-3:]) if len(parts) > 2 and len(parts[-2]) <= 3 else ".".join(parts[-2:])
            site = f"https://{base}/"
        return {"Referer": site, "Origin": site.rstrip("/")}

    SEGMENT_RE = re.compile(r"(/init[-_][^/]*\.(mp4|m4s)$|\.m4s$|/seg[-_]\d+[^/]*$|/chunk[-_]?\d+[^/]*$)", re.I)

    @classmethod
    def _is_stream_piece(cls, url: str) -> bool:
        """A single segment / init piece of a stream, not the whole video."""
        return bool(cls.SEGMENT_RE.search(urlparse(url).path))

    @staticmethod
    def _stream_file_base(url: str, folder: str) -> str:
        """A readable name that never collides, e.g. 'Video 029-752-875 720p'.
        Stream links all end in things like 720p.h265.mp4.m3u8, so without this every
        720p video got the same name and later ones were skipped as 'already downloaded'."""
        path = urlparse(url).path
        ids = re.findall(r"/(\d{2,6})(?=/)", path)
        # Quality from the file the link points to (e.g. .../720p.h265.mp4.m3u8), not
        # from the list of available qualities earlier in the link
        quality = re.search(r"(\d{3,4}p)", path.rsplit("/", 1)[-1]) or \
            (re.findall(r"(\d{3,4}p)", path) or [None])[-1]
        quality = quality if isinstance(quality, re.Match) or quality is None else \
            re.match(r"(\d{3,4}p)", quality)
        base = "Video " + "-".join(ids[-3:]) if ids else "Stream"
        if quality:
            base += " " + quality.group(1)
        if base == "Stream":
            base += " " + time.strftime("%Y-%m-%d %H-%M-%S")
        try:
            existing = os.listdir(folder)
        except OSError:
            existing = []
        if any(f.startswith(base + ".") for f in existing):
            n = 2
            while any(f.startswith(f"{base} {n}.") for f in existing):
                n += 1
            base = f"{base} {n}"
        return base

    def _direct_expiry_note(self, url: str):
        """Many stream links carry an expiry time; warn if this one is expired or close."""
        now = time.time()
        for m in re.finditer(r"(?<!\d)(1[6-9]\d{8})(?!\d)", url):
            t = int(m.group(1))
            if now - 7 * 86400 < t < now + 30 * 86400:
                when = time.strftime("%-I:%M %p on %b %-d", time.localtime(t))
                if t < now:
                    return when                      # expired at `when`
                if t - now < 3600:
                    self.msg_queue.put(("log", f"   Heads-up: this link expires soon ({when})."))
                return None
        return None

    @staticmethod
    def _friendly(err: Exception) -> str | None:
        """Turn common yt-dlp errors into plain-English messages."""
        m = str(err).lower()
        if "drm" in m:
            return ("This video is DRM-protected (copy-protected), so it can't be downloaded. "
                    "Use the service's own app if it offers offline viewing.")
        if "safari" in m and ("operation not permitted" in m or "permission" in m):
            return ("macOS blocked access to Safari's sign-in. Open System Settings → Privacy & "
                    "Security → Full Disk Access and turn on #1 Video App - or pick Firefox/Chrome.")
        if "cookie" in m and ("chrome" in m or "edge" in m or "brave" in m
                              or "decrypt" in m or "copy" in m or "keychain" in m):
            return ("Couldn't read your browser sign-in. Quit that browser (⌘Q) and try again. "
                    "If macOS asks for Keychain access, click 'Always Allow'.")
        if "sign in" in m or "login" in m or "log in" in m or "401" in m or "members" in m:
            return ("This site wants you signed in. Log in to it in your browser, then choose "
                    "that browser under 'Use sign-in from'.")
        if "410" in m or " gone" in m:
            return ("That link has expired (the server says it's gone). Copy a fresh link from the "
                    "browser, or paste the video's page link instead.")
        if ("403" in m or "forbidden" in m) and (".m3u8" in m or ".mpd" in m or "hls" in m):
            return ("The video server refused that stream link (403). Stream links usually only work "
                    "for a short time, from the same computer and network they were copied on. Copy a "
                    "fresh .m3u8 link from the browser on this Mac and paste it in right away - or paste "
                    "the video's page link instead.")
        if "403" in m or "forbidden" in m:
            return ("The site refused the download (403), even when the app retried as a regular "
                    "Chrome browser. Try 'Use sign-in from' with the browser you watch it in, "
                    f"{UPDATE_HINT}, or use the m3u8 link method (Developer Tools > Network).")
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
                headers = self._direct_stream_headers(url)
                if headers:
                    # A stream link pasted on its own: send the site's address the way a
                    # browser would, or many video servers refuse it (HTTP 403).
                    opts = {**opts, "http_headers": {**opts.get("http_headers", {}), **headers}}
                    self.msg_queue.put(("log", f"   Direct stream link - sending Referer {headers['Referer']}"))
                    if self._is_stream_piece(url):
                        raise FriendlyError(
                            "That link is only one small piece of the video, not the whole thing. "
                            "In DevTools > Network, copy the link that ends in .m3u8 instead.")
                    expired = self._direct_expiry_note(url)
                    if expired:
                        raise FriendlyError(
                            f"This link expired at {expired}. Copy a fresh one from the browser "
                            "(DevTools > Network > filter m3u8) and paste it in right away - "
                            "or paste the video's page link instead.")
                    folder = os.path.dirname(opts.get("outtmpl", "")) or self.folder_var.get()
                    base = self._stream_file_base(url, folder)
                    opts["outtmpl"] = os.path.join(folder, base + ".%(ext)s")
                    self.msg_queue.put(("title", base))
                    self.msg_queue.put(("log", f"   Saving as: {base}.mp4"))

            if self._try_remembered_fix(url, opts):
                self.msg_queue.put(("done", "Cancelled." if self.cancel_requested else "Finished!"))
                return
            e, opts = self._download_with_retry(url, opts)
            if e is not None and not self.cancel_requested and self._is_blocked(e):
                e, opts = self._auto_unblock(url, opts, e)
                if e is None:
                    self.msg_queue.put(("done", "Cancelled." if self.cancel_requested else "Finished!"))
                    return
            if e is not None:
                if self.cancel_requested:
                    raise e
                friendly = self._friendly(e)
                if friendly and not self._is_unsupported(e):
                    raise FriendlyError(friendly) from e
                if not self._is_unsupported(e):
                    raise e
                # yt-dlp couldn't handle it - dig into the page for the video stream.
                if "unsupported url" in str(e).lower():
                    self.msg_queue.put(("log", "   Site not recognized - looking for the video stream on the page…"))
                else:
                    reason = re.sub(r"^ERROR:\s*", "", str(e)).split(";")[0][:160]
                    self.msg_queue.put(("log", f"   This site's built-in support failed ({reason})."))
                    self.msg_queue.put(("log", "   Tip: click 'Update engine', then quit and reopen the app. "
                                               "Meanwhile, looking for the stream on the page…"))
                self.sniff_broken_extractor = "unsupported url" not in str(e).lower()
                try:
                    self._sniff_and_download(url, opts)
                    self._remember_fix(url, {"impersonate": bool(opts.get("impersonate")), "sniff": True})
                except FriendlyError as fe:
                    if not getattr(fe, "blocked", False) or self.cancel_requested:
                        raise
                    self.msg_queue.put(("log", "   The page itself refused the app (403) - trying the automatic fixes…"))
                    e2, _ = self._auto_unblock(url, opts, fe)
                    if e2 is not None:
                        raise (e2 if isinstance(e2, FriendlyError)
                               else FriendlyError(self._friendly(e2) or str(e2))) from None

            self.msg_queue.put(("done", "Cancelled." if self.cancel_requested else "Finished!"))
        except FriendlyError as e:
            self.msg_queue.put(("done", str(e)))
        except Exception as e:  # noqa: BLE001
            if self.cancel_requested:
                self.msg_queue.put(("done", "Cancelled."))
            else:
                self.msg_queue.put(("done", self._friendly(e) or f"Error: {e}"))

    # ---------- Stream finder (for sites yt-dlp doesn't know) ----------
    # ---------- Getting past "bot protection" (HTTP 403) ----------
    @staticmethod
    def _is_blocked(err: Exception) -> bool:
        m = str(err).lower()
        return ("403" in m or "forbidden" in m or "cloudflare" in m
                or "captcha" in m or "challenge" in m)

    @staticmethod
    def _with_browser_disguise(opts: dict) -> dict | None:
        """Same options, but requests look like they come from Chrome (needs curl_cffi)."""
        try:
            import curl_cffi  # noqa: F401
            from yt_dlp.networking.impersonate import ImpersonateTarget
            return {**opts, "impersonate": ImpersonateTarget.from_str("chrome")}
        except Exception:  # noqa: BLE001
            return None

    def _download_with_retry(self, url: str, opts: dict):
        """Download; if the site blocks it (403), retry once looking like Chrome.
        Returns (error or None, the options that were used last)."""
        try:
            with self._ydl(opts) as ydl:
                ydl.download([url])
            return None, opts
        except yt_dlp.utils.DownloadError as e:
            if self.cancel_requested or opts.get("impersonate") or not self._is_blocked(e):
                return e, opts
            disguised = self._with_browser_disguise(opts)
            if not disguised:
                self.msg_queue.put(("log", "   (This build can't retry as a browser - rebuild with the "
                                           "latest build_mac.sh to add that.)"))
                return e, opts
            self.msg_queue.put(("log", "   The site blocked the download (403) - retrying as a "
                                       "regular Chrome browser…"))
            try:
                with self._ydl(disguised) as ydl:
                    ydl.download([url])
                self.msg_queue.put(("log", "   Retry as Chrome worked."))
                self._remember_fix(url, {"impersonate": True})
                return None, disguised
            except yt_dlp.utils.DownloadError as e2:
                return e2, disguised

    # ---------- Remember what worked on each site ----------
    FIX_DAYS = 30

    @staticmethod
    def _site_of(url: str) -> str:
        host = (urlparse(url).netloc or "").lower().split("@")[-1].split(":")[0]
        return host[4:] if host.startswith("www.") else host

    def _remember_fix(self, url: str, fix: dict):
        site = self._site_of(url)
        if not site:
            return
        fix = {k: v for k, v in fix.items() if v}
        if not fix:
            return
        if fix.get("sniff"):
            fix["engine"] = engine_version()   # forget page digging once the engine updates
        fix["when"] = time.time()
        fixes = load_setting("site_fixes", {}) or {}
        if {k: v for k, v in (fixes.get(site) or {}).items() if k != "when"} != \
                {k: v for k, v in fix.items() if k != "when"}:
            self.msg_queue.put(("log", f"   Remembered for {site}: {self._describe_fix(fix)}."))
        fixes[site] = fix
        save_setting("site_fixes", fixes)

    def _forget_fix(self, url: str):
        site = self._site_of(url)
        fixes = load_setting("site_fixes", {}) or {}
        if fixes.pop(site, None) is not None:
            save_setting("site_fixes", fixes)

    @staticmethod
    def _describe_fix(fix: dict) -> str:
        parts = []
        if fix.get("impersonate"):
            parts.append("look like Chrome")
        if fix.get("browser"):
            parts.append(f"use your {BROWSER_NAMES.get(fix['browser'], fix['browser'])} sign-in")
        if fix.get("sniff"):
            parts.append("dig the video out of the page")
        return ", ".join(parts) or "nothing special"

    def _try_remembered_fix(self, url: str, opts: dict) -> bool:
        """If something special worked on this site before, go straight to it.
        True when the download is done (or cancelled)."""
        site = self._site_of(url)
        fix = dict((load_setting("site_fixes", {}) or {}).get(site) or {})
        if not fix:
            return False
        if time.time() - fix.get("when", 0) > self.FIX_DAYS * 86400:
            self._forget_fix(url)
            return False
        if fix.get("sniff") and fix.get("engine") != engine_version():
            fix.pop("sniff", None)           # newer engine: try the normal way again
        o = dict(opts)
        if fix.get("impersonate"):
            o = self._with_browser_disguise(o) or o
        if fix.get("browser") and not o.get("cookiesfrombrowser"):
            o["cookiesfrombrowser"] = (fix["browser"],)
        if o == opts and not fix.get("sniff"):
            return False
        self.msg_queue.put(("log", f"   Using what worked last time on {site}: {self._describe_fix(fix)}."))
        if fix.get("sniff"):
            self.sniff_broken_extractor = False
            try:
                self._sniff_and_download(url, o)
                return True
            except FriendlyError as fe:
                if self.cancel_requested or "drm" in str(fe).lower():
                    raise
        else:
            e = self._try_download(url, o)
            if e is None or self.cancel_requested:
                return True
            if not (self._is_blocked(e) or self._is_unsupported(e)):
                raise e
        self._forget_fix(url)
        self.msg_queue.put(("log", "   That stopped working - trying everything again."))
        return False

    # ---------- Automatic 403 fixes (what the user would otherwise do by hand) ----------
    def _try_download(self, url: str, opts: dict):
        try:
            with self._ydl(opts) as ydl:
                ydl.download([url])
            return None
        except yt_dlp.utils.DownloadError as e:
            return e

    @staticmethod
    def _cookie_problem(err: Exception) -> bool:
        m = str(err).lower()
        return any(w in m for w in ("cookie", "keychain", "decrypt", "operation not permitted",
                                    "could not find", "permission denied", "database is locked"))

    def _engine_refresh(self) -> bool:
        """Step 1: get the newest download engine and switch to it right away (if nothing
        else is downloading). True when a newer engine is now in use."""
        now = time.time()
        if now - getattr(DownloaderApp, "_last_engine_try", 0) < 3600:
            return False
        DownloaderApp._last_engine_try = now
        self.msg_queue.put(("log", "   Auto-fix 1: checking for a newer download engine…"))
        try:
            before = engine_version()
            updated, msg = update_engine()
        except Exception:  # noqa: BLE001 - offline etc.
            self.msg_queue.put(("log", "      couldn't check (offline?) - skipping."))
            return False
        pending = ""
        if os.path.isfile(ENGINE_PATH + ".version"):
            with open(ENGINE_PATH + ".version") as f:
                pending = f.read().strip()
        if not updated and not (pending and _ver_tuple(pending) > _ver_tuple(before)):
            self.msg_queue.put(("log", f"      engine is already the newest ({before})."))
            return False
        if len(self._active_ids()) > 1:
            self.msg_queue.put(("log", "      newer engine downloaded - it switches on when the other "
                                       "downloads finish or the app reopens."))
            return False
        if reload_engine() and engine_version() != before:
            self.msg_queue.put(("log", f"      switched to engine {engine_version()}."))
            return True
        return False

    def _auto_unblock(self, url: str, opts: dict, err: Exception):
        """The site refused (403) even as Chrome. Do the manual fixes automatically:
        newer engine, the sign-in from each browser on this Mac, then dig the video link
        out of the page (like DevTools > Network) and download it with the page as Referer.
        Returns (error or None, options used)."""
        def disguise(o):
            return self._with_browser_disguise(o) or o

        # 1) newer engine
        if self._engine_refresh() and not self.cancel_requested:
            for o in (opts, disguise(opts)):
                e = self._try_download(url, o)
                if e is None:
                    self.msg_queue.put(("log", "   The newer engine worked."))
                    return None, o
                if self._is_unsupported(e):
                    break                     # page isn't a known site - go dig in the page
                if not self._is_blocked(e):
                    return e, o
                err = e

        # 2) sign-in from each browser, looking like Chrome
        chosen = (opts.get("cookiesfrombrowser") or (None,))[0]
        browsers = [b for b in installed_browsers() if b != chosen]
        cookie_opts = []          # options whose cookies loaded fine - reused for step 3
        if chosen:
            cookie_opts.append(disguise(opts))
        if browsers:
            self.msg_queue.put(("log", "   Auto-fix 2: trying the sign-in from your browsers ("
                                       + ", ".join(BROWSER_NAMES[b] for b in browsers) + ")…"))
            if any(b in ("chrome", "brave", "edge", "opera") for b in browsers):
                self.msg_queue.put(("log", "      if your Mac asks for Keychain access, click 'Always Allow'."))
        for b in browsers:
            if self.cancel_requested:
                return err, opts
            o = disguise({**opts, "cookiesfrombrowser": (b,)})
            e = self._try_download(url, o)
            if e is None:
                self.msg_queue.put(("log", f"   Worked with your {BROWSER_NAMES[b]} sign-in - the app will "
                                           "use it right away for this site next time."))
                self._remember_fix(url, {"impersonate": bool(o.get("impersonate")), "browser": b})
                return None, o
            if self._cookie_problem(e) and not self._is_blocked(e):
                self.msg_queue.put(("log", f"      couldn't read {BROWSER_NAMES[b]}'s sign-in - skipping."))
                continue
            cookie_opts.append(o)
            if self._is_unsupported(e):
                break                         # cookies load, site just isn't known - step 3
            if not self._is_blocked(e):
                return e, o
            self.msg_queue.put(("log", f"      {BROWSER_NAMES[b]}: still refused."))
            err = e

        # 3) find the video link inside the page and download that directly
        if self.cancel_requested:
            return err, opts
        self.msg_queue.put(("log", "   Auto-fix 3: looking inside the page for the video link…"))
        for o in [disguise(opts)] + cookie_opts:
            if self.cancel_requested:
                break
            try:
                self._sniff_and_download(url, o)
                self._remember_fix(url, {"impersonate": bool(o.get("impersonate")), "sniff": True,
                                         "browser": (o.get("cookiesfrombrowser") or (None,))[0]})
                return None, o
            except FriendlyError as fe:
                last = str(fe)
                if "drm" in last.lower():
                    return FriendlyError(last), o
                continue
            except Exception as e:  # noqa: BLE001
                err = e
                continue
        tried = ["a newer engine check", "the Chrome disguise"]
        if browsers or chosen:
            tried.append("your browser sign-ins")
        tried.append("pulling the video link out of the page")
        return FriendlyError(
            "The site still refused the download after the app tried " + ", ".join(tried[:-1]) +
            " and " + tried[-1] + ". Open the video in your browser and play it for a few seconds "
            "(some sites only allow it after that), then try again. If it still fails, the site is "
            "blocking downloads outright."), opts

    def _fetch_page(self, url: str, impersonate=None, cookies=None) -> str:
        page_opts = self._base_opts()
        if impersonate is not None:
            page_opts["impersonate"] = impersonate
        if cookies:
            page_opts["cookiesfrombrowser"] = cookies
        with yt_dlp.YoutubeDL(page_opts) as ydl:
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

    PREVIEW_WORDS = ("thumb", "preview", "sprite", "poster", "trailer", "teaser", "/sfw/",
                     "/ads/", "ad.", "promo", "hover", "storyboard")

    @staticmethod
    def _looks_like_preview(u: str) -> bool:
        """Thumbnail hover-clips, trailers and ads that pages embed next to the real video."""
        lu = u.lower()
        if any(w in lu for w in DownloaderApp.PREVIEW_WORDS):
            return True
        m = re.search(r"/(\d{2,4})x(\d{2,4})\.(?:webm|mp4|m4v)\b", lu)   # e.g. /526x298.webm
        return bool(m and int(m.group(2)) < 480)

    def _media_seconds(self, path: str) -> float:
        if not self.ffmpeg_path or not os.path.exists(path):
            return -1
        ffprobe = os.path.join(os.path.dirname(self.ffmpeg_path), "ffprobe")
        if not os.path.exists(ffprobe):
            ffprobe = shutil.which("ffprobe") or ffprobe
        try:
            return probe_media(ffprobe, path)["duration"]
        except Exception:  # noqa: BLE001
            return -1

    @staticmethod
    def _decode_obfuscated(page: str) -> str:
        """Some players hide the stream URL behind JavaScript's atob() (base64).
        Decode those so the normal stream regexes can see them. Returns the decoded
        text (may be empty), which is added to the page before scanning."""
        import base64
        decoded: list[str] = []
        for m in re.finditer(r"atob\(\s*['\"]([A-Za-z0-9+/=_\-]+)['\"]\s*\)", page):
            tok = m.group(1).strip("=")
            if not tok:
                continue
            for variant in (tok, tok.replace("-", "+").replace("_", "/")):
                for decoder in (base64.b64decode, base64.urlsafe_b64decode):
                    try:
                        blob = decoder(variant + "=" * (-len(variant) % 4)).decode("utf-8", "replace")
                    except Exception:  # noqa: BLE001 - bad/tampered base64: skip it
                        continue
                    if re.search(r"\.(?:m3u8|mpd|mp4|webm|m4v)\b", blob, re.I):
                        decoded.append(blob)
                        break
                else:
                    continue
                break
        return "\n".join(decoded)

    @staticmethod
    def _find_streams(page: str, base: str) -> tuple[list[str], list[str]]:
        text = page.replace("\\/", "/").replace("\\u0026", "&").replace("\\u002F", "/")
        text += "\n" + DownloaderApp._decode_obfuscated(page)
        found: list[str] = []
        for m in ABS_MEDIA_RE.finditer(text):
            found.append(html.unescape(m.group(0)))
        for m in REL_MEDIA_RE.finditer(text):
            cand = html.unescape(m.group(1))
            if cand.startswith(("http", "//", "/", "./", "../")) or "/" in cand:
                found.append(urljoin(base, cand))

        # The absolute-URL regex matches "..._TPL_.av1.mp4" and, in a second pass,
        # its real "..._TPL_.av1.mp4.m3u8" tail. Drop the truncated head so we don't
        # waste a download attempt on a non-existent ".mp4" file.
        found_set = set(found)
        found = [u for u in found if not (u + ".m3u8" in found_set or u + ".mpd" in found_set)]

        def rank(u: str) -> tuple:
            lu = u.lower()
            if ".m3u8" in lu:
                kind = 0 if ("master" in lu or "playlist" in lu or "index" in lu) else 1
            elif ".mpd" in lu:
                kind = 2
            else:
                kind = 3
            m = re.search(r"(\d{3,4})p", lu)
            res = int(m.group(1)) if m else 0
            return (kind, -res)   # full-video manifests first, then highest resolution

        seen, media = set(), []
        for u in sorted(found, key=rank):
            if u not in seen and not DownloaderApp._looks_like_preview(u):
                seen.add(u)
                media.append(u)

        iframes = []
        for m in IFRAME_RE.finditer(page):
            src = urljoin(base, html.unescape(m.group(1)))
            if src.startswith("http") and not any(s in src.lower() for s in IFRAME_SKIP):
                if src not in iframes:
                    iframes.append(src)
        return media, iframes

    # ---------- Hidden player links (KVS "kt_player", used by many video sites) ----------
    @staticmethod
    def _kvs_license_token(license_code: str) -> list[int]:
        lic = license_code.replace("$", "")
        values = [int(c) for c in lic]
        mod = lic.replace("0", "1")
        center = len(mod) // 2
        front, back = int(mod[:center + 1]), int(mod[center:])
        mod = str(4 * abs(front - back))[:center + 1]
        return [(values[i + off] + cur) % 10
                for i, cur in enumerate(map(int, mod)) for off in range(4)]

    @staticmethod
    def _kvs_real_url(video_url: str, license_code: str) -> str:
        """Undo the player's scrambling of the link ('function/0/https://…')."""
        if not video_url.startswith("function/0/"):
            return video_url
        parsed = urlparse(video_url[len("function/0/"):])
        if not license_code:
            return parsed.geturl()
        token = DownloaderApp._kvs_license_token(license_code)
        parts = parsed.path.split("/")
        if len(parts) < 4 or len(parts[3]) < 32:
            return parsed.geturl()
        hash_ = parts[3][:32]
        idx = list(range(32))
        accum = 0
        for src in reversed(range(32)):
            accum += token[src]
            dest = (src + accum) % 32
            idx[src], idx[dest] = idx[dest], idx[src]
        parts[3] = "".join(hash_[i] for i in idx) + parts[3][32:]
        return parsed._replace(path="/".join(parts)).geturl()

    @staticmethod
    def _kvs_streams(page: str, base: str) -> list[str]:
        """Video links from a kt_player setup on the page, best quality first."""
        text = page.replace("\\/", "/")
        lic = re.search(r"license_code\s*[:=]\s*['\"](\$?\d+)['\"]", text)
        lic = lic.group(1) if lic else ""
        found = []
        for m in re.finditer(r"(video_(?:alt_)?url\d*)\s*[:=]\s*['\"]([^'\"]+)['\"]", text):
            key, raw = m.group(1), html.unescape(m.group(2))
            if "/get_file/" not in raw and not raw.startswith("function/"):
                continue
            label = re.search(re.escape(key) + r"_text\s*[:=]\s*['\"]([^'\"]*)['\"]", text)
            label = label.group(1) if label else ""
            h = re.search(r"(\d{3,4})p", label + " " + raw)
            height = int(h.group(1)) if h else (1 if key == "video_url" else 2)
            try:
                url = DownloaderApp._kvs_real_url(raw, lic)
            except (ValueError, IndexError):
                continue
            if url.startswith("http") or url.startswith("/"):
                found.append((height, urljoin(base, url)))
        out = []
        for _, u in sorted(found, key=lambda t: -t[0]):
            if u not in out:
                out.append(u)
        return out

    def _sniff_and_download(self, page_url: str, opts: dict):
        try:
            page = self._fetch_page(page_url, opts.get("impersonate"), opts.get("cookiesfrombrowser"))
        except Exception as e:  # noqa: BLE001
            fe = FriendlyError(self._friendly(e) or f"Couldn't open the page: {e}")
            fe.blocked = self._is_blocked(e)
            raise fe from e

        title = self._page_title(page, page_url)
        media, iframes = self._find_streams(page, page_url)
        hidden = self._kvs_streams(page, page_url)
        if hidden:
            self.msg_queue.put(("log", f"   Found the player's hidden video link ({len(hidden)} quality option(s))."))
            media = hidden + [m for m in media if "/get_file/" not in m]
        folder = self.folder_var.get()
        origin = "{0.scheme}://{0.netloc}/".format(urlparse(page_url))

        found_preview = False
        # 1) Direct stream/video URLs found in the page
        for stream in media[:MAX_STREAM_TRIES]:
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
                with self._ydl(s_opts) as ydl:
                    info = ydl.extract_info(stream, download=True)
            except yt_dlp.utils.DownloadError as e:
                friendly = self._friendly(e)
                if friendly and "drm" in str(e).lower():
                    raise FriendlyError(friendly) from e
                continue
            path = ((info or {}).get("requested_downloads") or [{}])[0].get("filepath") \
                or (info or {}).get("filepath") or ""
            secs = self._media_seconds(path)
            if 0 <= secs < 30:
                self.msg_queue.put(("log", f"   Skipped a {secs:.0f}-second preview clip - not the full video."))
                try:
                    os.remove(path)
                except OSError:
                    pass
                found_preview = True
                continue
            return

        # 2) Embedded players (Vimeo, JW Player, Brightcove, etc.)
        for frame in iframes[:MAX_IFRAME_TRIES]:
            if self.cancel_requested:
                return
            self.msg_queue.put(("log", f"   Trying embedded player: {frame[:90]}"))
            f_opts = {**opts, "http_headers": {"Referer": page_url}, "noplaylist": True}
            try:
                with self._ydl(f_opts) as ydl:
                    ydl.download([frame])
                return
            except yt_dlp.utils.DownloadError as e:
                friendly = self._friendly(e)
                if friendly and "drm" in str(e).lower():
                    raise FriendlyError(friendly) from e
                continue

        if getattr(self, "sniff_broken_extractor", False):
            raise FriendlyError(
                "Couldn't get the full video. This site's built-in support looks out of date: click "
                "'Update engine', quit and reopen the app (⌘Q), and try again. If that doesn't help, "
                "use your browser's Developer Tools → Network tab, filter by 'm3u8', play the "
                "video, copy that link and paste it here.")
        raise FriendlyError(
            ("Only found short preview clips on that page, not the full video. " if found_preview else "") +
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
        it = self._my_item()
        if it is not None:
            it.setdefault("files", set()).update(
                f for f in (d.get("tmpfilename"), d.get("filename")) if f)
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
            if not getattr(self, "_title_sent", True):
                title = (d.get("info_dict") or {}).get("title")
                if title:
                    self._title_sent = True
                    self.msg_queue.put(("title", title))
        elif status == "finished":
            if d.get("downloaded_bytes") is None and d.get("total_bytes") and not d.get("elapsed"):
                self.msg_queue.put(("log", f"   already in your folder (skipped): "
                                           f"{os.path.basename(d.get('filename', ''))}"))
            else:
                self.msg_queue.put(("log", f"   downloaded: {os.path.basename(d.get('filename', ''))}"))

    def _pp_hook(self, d: dict):
        if d.get("status") == "started":
            self.msg_queue.put(("status", f"Processing ({d.get('postprocessor', '')})…"))
        elif d.get("status") == "finished" and d.get("postprocessor") == "MoveFiles":
            # remember where this file came from, for the Sort tab
            try:
                import sort_tab
                it = self._my_item()
                sort_tab.record_download(d.get("info_dict") or {}, (it or {}).get("url", ""))
            except Exception:  # noqa: BLE001 - never let this break a download
                pass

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

    # ---------- App updates (no browser download = no security prompt) ----------
    def _check_app_update(self, manual: bool):
        try:
            import app_update
            if not FROZEN:
                if manual:
                    self.msg_queue.put(("status", "App updates only work in the packaged app."))
                return
            rel = app_update.check()
        except Exception as e:  # noqa: BLE001
            if manual:
                self.msg_queue.put(("status", f"Couldn't check for app updates: {e}"))
            return
        if rel:
            self.msg_queue.put(("app_update_available", rel))
        elif manual:
            self.msg_queue.put(("status", "You have the newest version of the app."))

    def _install_app_update(self, rel: dict):
        import app_update

        def work():
            try:
                new_app = app_update.download_and_verify(
                    rel, lambda p: self.msg_queue.put(
                        ("progress", p, f"Downloading app update… {p:5.1f}%", "")))
                app_update.install_and_relaunch(new_app)
                self.msg_queue.put(("app_update_ready", None))
            except Exception as e:  # noqa: BLE001
                self.msg_queue.put(("status", f"App update failed: {e}"))
                self.msg_queue.put(("log", f"App update failed: {e}"))

        self.status_var.set("Downloading app update…")
        threading.Thread(target=work, daemon=True).start()

    def _cancel(self):
        """Cancel the selected downloads, or all running ones if none are selected."""
        sel = [i for i in self.qtree.selection() if self.qitems.get(i, {}).get("state") == "active"]
        targets = sel or self._active_ids()
        for i in targets:
            self.qitems[i]["cancel"] = True
            if self.qtree.exists(i):
                self.qtree.set(i, "status", "Cancelling…")
                pct, _ = self.qitems[i].get("bar", (0, "idle"))
                self._set_bar(i, pct, "idle")
        self.status_var.set(f"Cancelling {len(targets)} download{'s' if len(targets) != 1 else ''}…")

    def _handle_item_msg(self, iid: str, msg: tuple):
        """A message from one particular download."""
        it = self.qitems.get(iid)
        n = iid[1:]
        kind = msg[0]
        if it is not None and kind in ("progress", "title", "log", "status"):
            it["seen"] = time.time()              # still moving - not stuck
            it["stalled"] = False
        if kind == "progress":
            _, pct, text, _name = msg
            if it is not None:
                it["pct"] = pct
            if self.qtree.exists(iid) and not (it and it.get("cancel")):
                status = text.split("  •")[0].replace("…", "").strip()
                kind = "converting" if status.startswith(("Converting", "Packaging", "Processing")) \
                    else "downloading"
                # show the speed/time-left part in the status column, the % next to the bar
                rest = text.split("  •", 1)[1].strip() if "  •" in text else ""
                verb = re.sub(r"\s*\d+(\.\d+)?%\s*$", "", status).strip()
                self.qtree.set(iid, "status", f"{verb}  {rest}".strip() if rest else verb)
                self._set_bar(iid, pct, kind)
            self._update_overall(text)
        elif kind == "title":
            if it is not None:
                it["label"] = msg[1]
            if self.qtree.exists(iid):
                self.qtree.set(iid, "item", msg[1])
        elif kind == "status":
            if len(self._active_ids()) <= 1:
                self.status_var.set(msg[1])
        elif kind == "log":
            line = msg[1]
            self._log(f"[{n}]{line if line.startswith(' ') else ' ' + line}")
        elif kind == "done":
            text = msg[1]
            self._log(f"[{n}] {text}")
            if it and it["state"] != "removed":
                if text == "Finished!":
                    it["state"], label = "done", "✓ Done"
                    if getattr(self, "clips", None):
                        self.clips.refresh(os.path.dirname(it["opts"].get("outtmpl", "")) or None)
                    self._sweep_leftovers(auto=True)
                elif text == "Cancelled.":
                    it["state"], label = "cancelled", "Cancelled"
                    self._clean_item(iid, it)
                else:
                    it["state"], label = "failed", "✗ Failed - see log"
                    self._clean_item(iid, it)
                if self.qtree.exists(iid):
                    self.qtree.set(iid, "status", label)
                    last = it.get("bar", (0, "idle"))[0]
                    if it["state"] == "done":
                        self._set_bar(iid, 100, "done", "  100%")
                        # show the green bar for a moment, then take it off the list
                        self.root.after(1500, lambda i=iid: self._q_drop_finished(i))
                    elif it["state"] == "failed":
                        self._set_bar(iid, last, "failed")
                    else:
                        self._set_bar(iid, last, "idle")
            elif it:
                self.qitems.pop(iid, None)
            self._q_update_count()
            if not self._active_ids():
                short = text if len(text) < 90 else text[:87] + "…"
                self.status_var.set(short if len(self.qitems) <= 1 else "All downloads finished.")
                self.progress["value"] = 100 if text == "Finished!" else self.progress["value"]
            self.root.after(50, self._kick)          # start the next waiting link
        else:
            self.msg_queue.put(msg)                  # anything else: handle normally

    def _poll_queue(self):
        try:
            while True:
                msg = self.msg_queue.get_nowait()
                if msg[0] == "item":
                    self._handle_item_msg(msg[1], msg[2])
                    continue
                kind = msg[0]
                if kind == "status":
                    self.status_var.set(msg[1])
                elif kind == "log":
                    self._log(msg[1])
                elif kind == "app_update_available":
                    rel = msg[1]
                    busy = bool(self._active_ids()) or \
                        any(i["state"] == "waiting" for i in self.qitems.values()) or \
                        (getattr(getattr(self, "converter", None), "worker", None) is not None
                         and self.converter.worker.is_alive()) or \
                        (getattr(getattr(self, "upscaler", None), "worker", None) is not None
                         and self.upscaler.worker.is_alive())
                    if busy:
                        self._log(f"A new version (build {rel['build']}) is ready - click "
                                  "'Check for app update' when your download finishes.")
                    elif messagebox.askyesno(
                            APP_TITLE,
                            f"A new version of #1 Video App is available (build {rel['build']}).\n\n"
                            "Update now? The app will close, update itself and reopen in a few seconds."):
                        self._install_app_update(rel)
                elif kind == "app_update_ready":
                    # Quit right away so the updater can swap the app - don't wait for the
                    # torrent engine to finish saying goodbye to trackers.
                    def _quit_now():
                        try:
                            if getattr(self, "torrents", None) and self.torrents.engine:
                                self.torrents.engine.save()
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            self.root.destroy()
                        finally:
                            os._exit(0)
                    self.root.after(300, _quit_now)
                elif kind == "update_done":
                    self.status_var.set(msg[1])
                    self._log(msg[1])
                    self.update_btn.config(state="normal")
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)


def main():
    if "--update-now" in sys.argv:          # used by the build's end-to-end update test
        import app_update
        rel = app_update.check()
        if not rel:
            print("update test: no newer version found")
            sys.exit(2)
        print(f"update test: installed build {app_update.build_info().get('build')} -> "
              f"downloading build {rel['build']}")
        new_app = app_update.download_and_verify(rel)
        print("update test: downloaded and verified", new_app)
        app_update.install_and_relaunch(new_app)
        print("update test: handed off to the swap helper; quitting")
        os._exit(0)
    if "--selftest" in sys.argv:            # used by the build to check bundling
        from torrent_tab import selftest
        print(f"video engine: yt-dlp {engine_version()} ({ENGINE_SOURCE}); ffmpeg: {find_ffmpeg()}")
        disguise = DownloaderApp._with_browser_disguise({})
        print(f"browser disguise for 403 retries: {'OK' if disguise else 'NOT AVAILABLE'}")
        deno_ver = ""
        if DENO:
            try:
                import subprocess as _sp
                deno_ver = _sp.run([DENO, "--version"], capture_output=True, text=True,
                                   timeout=60).stdout.splitlines()[0]
            except Exception as _e:  # noqa: BLE001
                deno_ver = f"won't run: {_e}"
        try:
            import yt_dlp_ejs  # noqa: F401
            ejs = "bundled"
        except Exception:  # noqa: BLE001
            ejs = "MISSING"
        print(f"YouTube helper: deno {DENO or 'MISSING'} ({deno_ver}); challenge scripts (yt-dlp-ejs): {ejs}")
        if "--youtube" in sys.argv:
            try:
                with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True,
                                       "js_runtimes": {"deno": {"path": DENO}} if DENO else None}) as ydl:
                    info = ydl.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
                print(f"YouTube test: OK - {len(info.get('formats') or [])} formats, "
                      f"best {max((f.get('height') or 0) for f in info.get('formats') or [{}])}p")
            except Exception as _e:  # noqa: BLE001
                print(f"YouTube test: couldn't check from this machine ({str(_e)[:200]})")
        print(f"auto 403 fixes: browsers found on this Mac = {installed_browsers() or 'none'}; "
              f"engine reload available = {callable(reload_engine)}")
        rc = selftest()
        import convert_tab as ct
        import subprocess as sp
        import tempfile
        ff = find_ffmpeg()
        support = ct.load_support()
        print(f"converter: {len(ct.available_encoders(ff))} encoders; support table "
              f"{'bundled' if support else 'MISSING'}")
        t = tempfile.mkdtemp()
        src = os.path.join(t, "s.mkv")
        sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine", "-t", "1", "-c:v", "ffv1", "-c:a", "pcm_s16le", src], check=True)
        fp = os.path.join(os.path.dirname(ff), "ffprobe")
        info = ct.probe(fp, src)
        for cont, vc, ac in (("mp4", "h264", "aac"), ("mov", "prores", "pcm16"), ("mp3", "copy", "mp3")):
            cmd = ct.build_command(ff, src, os.path.join(t, "o." + cont), cont, vc, ac, 2, 0, 0, True,
                                   ct.available_encoders(ff), info)
            ok, err = ct.run_ffmpeg(cmd, info["duration"])
            print(f"converter {cont}/{vc}/{ac}: {'OK' if ok else 'FAILED ' + err[-200:]}")
            rc |= 0 if ok else 1
        import clips_tab
        ffplay = os.path.join(os.path.dirname(ff), "ffplay")
        print(f"clip player (ffplay): {'OK' if os.path.exists(ffplay) else 'MISSING'}")
        thumb = clips_tab.make_thumbnail(ff, src, os.path.getmtime(src), 1.0)
        found = clips_tab.scan_folder(t)
        okclips = bool(thumb) and any(c["name"] == "s.mkv" for c in found)
        print(f"clips viewer: {'OK' if okclips else 'FAILED'} (thumbnail + folder scan)")
        rc |= 0 if okclips else 1
        from pdf_export import text_to_pdf
        pdf = os.path.join(t, "log.pdf")
        pages = text_to_pdf("→ test line ✓\n" * 200, pdf, "Self-test log")
        with open(pdf, "rb") as fh:
            okpdf = fh.read(5) == b"%PDF-" and pages >= 2
        print(f"log PDF export: {'OK' if okpdf else 'FAILED'} ({pages} pages)")
        rc |= 0 if okpdf else 1
        import upscale_tab
        rc |= 1 if upscale_tab.selftest(ff) else 0
        import sort_tab
        rc |= 1 if sort_tab.selftest(ff) else 0
        sys.exit(rc if support else 1)
    if "--uitest" in sys.argv:              # used by the build: open every tab and use the Sort tab
        root = tk.Tk()
        app = DownloaderApp(root)
        root.update()
        problems = [n for n in ("torrents", "converter", "clips", "upscaler", "sorter")
                    if not getattr(app, n, None)]
        if not problems:
            import sort_tab
            import subprocess as sp
            import tempfile
            ff = find_ffmpeg()
            t = tempfile.mkdtemp()
            src = os.path.join(t, "ui test.mp4")
            sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-t", "3", "-pix_fmt", "yuv420p", src], check=True)
            st = app.sorter
            info = sort_tab.identify(ff, st.ffprobe, st.helper, src)
            st.items = {"x1": info, "x2": dict(info, path=src, name="copy.mp4")}
            sort_tab.group_duplicates(list(st.items.values()))
            st._refresh_filters()
            st._populate()
            st.tree.selection_set(("x1",))
            st._show()
            root.update()
            for _ in range(20):
                root.update()
                time.sleep(0.1)
            text = st.info.get("1.0", "end")
            print("Sort tab list rows:", len(st.tree.get_children()), "| filters:", len(st.show_box["values"]))
            print("Sort tab info starts:", text.splitlines()[0])
            if len(st.tree.get_children()) != 2 or "WHAT'S IN IT" not in text:
                problems.append("sort tab list")
            st.folder_var.set(t)
            st.start()
            for _ in range(600):
                root.update()
                time.sleep(0.05)
                if not st.busy and st.items and not any(c.get("pending") for c in st.items.values()):
                    break
            for _ in range(20):
                root.update()
                time.sleep(0.05)
            print("Thumbnail grid: tiles", len(st.tiles), "| pictures", len(st.gimgs), "| selected",
                  len(st.tree.selection()), "of", len(st.tree.get_children()))
            if not st.tiles or len(st.tree.selection()) != len(st.tree.get_children()) or not st.gimgs:
                problems.append("thumbnail grid")
            app.notebook.select(app.notebook.tabs()[-1])
            root.update()
            app.clips.show_folder(t)
            root.update()
        print("UI test:", "OK" if not problems else f"FAILED {problems}")
        root.destroy()
        sys.exit(1 if problems else 0)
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
