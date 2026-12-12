"""Where things live: the app's support folder and bundled resources."""

import os
import sys

FROZEN = getattr(sys, "frozen", False)          # True inside the packaged .app
APP_NAME = os.environ.get("MEDIA_KIT_APP_NAME") or "Video Downloader"
APP_SUPPORT = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
KIT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # .../media_kit
REPO_ROOT = os.path.dirname(KIT_ROOT)


def set_app_name(name: str):
    global APP_NAME, APP_SUPPORT
    APP_NAME = name
    APP_SUPPORT = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")


def resource_dirs() -> list[str]:
    """Folders that may hold bundled files (ffmpeg, build_info.json, models...)."""
    dirs = []
    if getattr(sys, "_MEIPASS", None):
        dirs.append(sys._MEIPASS)  # type: ignore[attr-defined]
    dirs += [REPO_ROOT, os.getcwd()]
    return dirs


def resource(name: str) -> str:
    """Path of a bundled file - the first place it exists, else where it would be."""
    for d in resource_dirs():
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return os.path.join(resource_dirs()[0], name)
