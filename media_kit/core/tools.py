"""Find the helper programs the plugins use (bundled in the app, or installed)."""

import os
import shutil
import sys

from media_kit.core.paths import FROZEN, REPO_ROOT


def _first_runnable(candidates) -> str | None:
    for c in candidates:
        if c and os.path.isfile(c):
            if not os.access(c, os.X_OK):
                try:
                    os.chmod(c, 0o755)
                except OSError:
                    continue
            return c
    return None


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
    return next((c for c in candidates if c and os.path.isfile(c) and os.access(c, os.X_OK)), None)


def find_ffprobe(ffmpeg: str | None) -> str | None:
    if ffmpeg:
        p = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
        if os.path.exists(p):
            return p
    return shutil.which("ffprobe")


def find_deno() -> str | None:
    """Deno - the JavaScript helper the download engine needs to solve YouTube's puzzles.
    Bundled inside the app; also found if it's installed on the Mac."""
    candidates = []
    if FROZEN and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "deno", "deno"))  # type: ignore[attr-defined]
    candidates.append(os.path.join(REPO_ROOT, "deno", "deno"))
    found = shutil.which("deno")
    if found:
        candidates.append(found)
    candidates += [os.path.expanduser("~/.deno/bin/deno"), "/opt/homebrew/bin/deno", "/usr/local/bin/deno"]
    return _first_runnable(candidates)


# --- Speed-ups on Apple chips ------------------------------------------------
_CAPS: dict = {}


def _ff_text(ffmpeg: str, *args) -> str:
    import subprocess
    key = (ffmpeg,) + args
    if key not in _CAPS:
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", *args], capture_output=True, text=True, timeout=20)
            _CAPS[key] = (r.stdout or "") + (r.stderr or "")
        except Exception:  # noqa: BLE001
            _CAPS[key] = ""
    return _CAPS[key]


def can_hw_decode(ffmpeg: str | None) -> bool:
    return bool(ffmpeg and sys.platform == "darwin" and "videotoolbox" in _ff_text(ffmpeg, "-hwaccels"))


def can_prio_speed(ffmpeg: str | None, encoder: str = "h264_videotoolbox") -> bool:
    return bool(ffmpeg and "videotoolbox" in encoder
                and "prio_speed" in _ff_text(ffmpeg, "-h", f"encoder={encoder}"))


# Whether the two speed-ups actually help depends on the Mac, so the app measures it
# once on this Mac (tune_in_background) and uses only what was faster here.
_TUNE = {"hw_decode": False, "prio_speed": False, "tuned": False}


def hw_decode_args(ffmpeg: str | None) -> list[str]:
    """Read (decode) the original video on the graphics chip - only if that measured
    faster on this Mac. ffmpeg falls back to the processor for formats the chip can't decode."""
    if _TUNE["hw_decode"] and can_hw_decode(ffmpeg):
        return ["-hwaccel", "videotoolbox"]
    return []


def vt_speed_args(ffmpeg: str | None, encoder: str) -> list[str]:
    """Ask Apple's hardware encoder to favour speed - only if that measured faster here."""
    if _TUNE["prio_speed"] and can_prio_speed(ffmpeg, encoder):
        return ["-prio_speed", "1"]
    return []


def benchmark(ffmpeg: str, seconds: int = 3, rounds: int = 2) -> dict:
    """Time the same 1080p VP9 -> H.264 conversion with and without each speed-up.
    Returns {variant: best seconds} (variant: 'plain', 'decode', 'speed', 'both')."""
    import subprocess
    import tempfile
    import time as _t
    d = tempfile.mkdtemp(prefix="speed-")
    src = os.path.join(d, "sample.webm")
    try:
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=1920x1080:rate=30", "-t", str(seconds), "-c:v", "libvpx-vp9",
                        "-deadline", "realtime", "-cpu-used", "8", "-b:v", "4M", src],
                       check=True, timeout=120)
        variants = {"plain": ([], []), "decode": (["-hwaccel", "videotoolbox"], []),
                    "speed": ([], ["-prio_speed", "1"]),
                    "both": (["-hwaccel", "videotoolbox"], ["-prio_speed", "1"])}
        if not can_hw_decode(ffmpeg):
            variants = {k: v for k, v in variants.items() if not v[0]}
        if not can_prio_speed(ffmpeg):
            variants = {k: v for k, v in variants.items() if not v[1]}
        best: dict = {}
        for _ in range(rounds):
            for name, (dec, spd) in variants.items():
                out = os.path.join(d, f"{name}.mp4")
                t0 = _t.time()
                r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", *dec, "-i", src, "-c:v",
                                    "h264_videotoolbox", "-b:v", "8000k", *spd, "-pix_fmt", "yuv420p", out],
                                   capture_output=True, timeout=180)
                took = _t.time() - t0
                if r.returncode == 0 and os.path.getsize(out) > 0:
                    best[name] = min(best.get(name, 1e9), took)
        return best
    finally:
        import shutil as _sh
        _sh.rmtree(d, ignore_errors=True)


def apply_tuning(choice: dict | None):
    if choice:
        _TUNE.update(hw_decode=bool(choice.get("hw_decode")), prio_speed=bool(choice.get("prio_speed")),
                     tuned=True)


def tune_in_background(ffmpeg: str | None, load_setting, save_setting, delay: float = 20):
    """Use this Mac's measured choice; if it hasn't been measured (or ffmpeg changed),
    measure once in the background, quietly, a little after the app opens."""
    import threading
    import time as _t
    if not ffmpeg or sys.platform != "darwin":
        return
    version = (_ff_text(ffmpeg, "-version").splitlines() or [""])[0]
    saved = load_setting("convert_tuning", None)
    if saved and saved.get("ffmpeg") == version:
        apply_tuning(saved)
        return

    def work():
        _t.sleep(delay)
        try:
            times = benchmark(ffmpeg)
        except Exception:  # noqa: BLE001 - keep the proven default
            return
        if "plain" not in times:
            return
        fastest = min(times, key=times.get)
        # only switch when it's clearly (10%+) faster than the plain way
        if times[fastest] > times["plain"] * 0.9:
            fastest = "plain"
        choice = {"hw_decode": fastest in ("decode", "both"), "prio_speed": fastest in ("speed", "both"),
                  "ffmpeg": version, "times": {k: round(v, 2) for k, v in times.items()}}
        apply_tuning(choice)
        save_setting("convert_tuning", choice)
    threading.Thread(target=work, daemon=True).start()


# --- Finding media files in a folder -----------------------------------------
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".mts", ".m2ts", ".mpg", ".mpeg",
             ".m2v", ".vob", ".flv", ".f4v", ".wmv", ".asf", ".ogv", ".3gp", ".3g2", ".gif", ".apng",
             ".webp", ".mxf", ".dv", ".divx", ".rm", ".rmvb", ".mod", ".tod", ".y4m", ".nut"}
AUDIO_EXT = {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".wav", ".aiff", ".aif", ".caf", ".ogg", ".oga",
             ".opus", ".wma", ".ac3", ".eac3", ".dts", ".mp2", ".wv", ".mka", ".spx", ".ape", ".amr",
             ".au", ".tta"}


def list_media(folder: str, recursive: bool = False, audio: bool = True) -> list[str]:
    """Video (and audio) files in a folder, in name order; skips hidden files and the
    pieces of unfinished downloads."""
    exts = VIDEO_EXT | (AUDIO_EXT if audio else set())
    out = []
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")) if recursive else []
        for n in sorted(filenames, key=str.lower):
            if n.startswith(".") or ".part" in n or n.endswith(".ytdl"):
                continue
            if os.path.splitext(n)[1].lower() in exts:
                out.append(os.path.join(dirpath, n))
    return out


def has_media_subfolders(folder: str, audio: bool = True) -> bool:
    try:
        subs = [e.path for e in os.scandir(folder) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return False
    return any(list_media(s, True, audio) for s in subs)
