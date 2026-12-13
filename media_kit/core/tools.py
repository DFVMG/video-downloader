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


def hw_decode_args(ffmpeg: str | None) -> list[str]:
    """Read (decode) the original video on the Mac's graphics chip when it can.
    ffmpeg quietly falls back to the processor for formats the chip can't decode."""
    if ffmpeg and sys.platform == "darwin" and "videotoolbox" in _ff_text(ffmpeg, "-hwaccels"):
        return ["-hwaccel", "videotoolbox"]
    return []


def vt_speed_args(ffmpeg: str | None, encoder: str) -> list[str]:
    """Ask Apple's hardware encoder to favour speed (newer ffmpeg builds only)."""
    if ffmpeg and "videotoolbox" in encoder and "prio_speed" in _ff_text(ffmpeg, "-h", f"encoder={encoder}"):
        return ["-prio_speed", "1"]
    return []
