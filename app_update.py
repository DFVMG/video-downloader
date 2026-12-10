"""
In-app updates for #1 Video App (formerly Video Downloader).

The build writes build_info.json (build number + repo) into the app. The app
checks the repo's latest GitHub release, and if it's newer, downloads the zip
itself, verifies it, and swaps the app in place via a tiny helper script that
waits for this app to quit, replaces it (restoring the old copy if anything
fails) and reopens it.

Because the app downloads the update itself (not a web browser), macOS doesn't
mark it as "downloaded from the internet", so there is no Gatekeeper prompt.
"""

import json
import os
import plistlib
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request

BUNDLE_ID = "com.dfvmg.videodownloader"
APP_SUPPORT = os.path.expanduser("~/Library/Application Support/Video Downloader")
LAST_CHECK = os.path.join(APP_SUPPORT, "last-app-update-check")


def build_info() -> dict:
    here = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(here, "build_info.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"build": 0, "repo": "DFVMG/video-downloader"}


def current_app_path() -> str | None:
    """Path of the running .app bundle (only when running as the packaged app)."""
    if not getattr(sys, "frozen", False):
        return None
    p = os.path.abspath(sys.executable)
    while p and p != "/":
        if p.endswith(".app"):
            return p
        p = os.path.dirname(p)
    return None


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VideoDownloader-Mac",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return r.read()


def latest_release() -> dict | None:
    """{'build': int, 'url': zip download url, 'notes': str} or None."""
    repo = build_info().get("repo", "DFVMG/video-downloader")
    rel = json.loads(_get(f"https://api.github.com/repos/{repo}/releases/latest"))
    m = re.search(r"(\d+)$", rel.get("tag_name", ""))
    asset = next((a for a in rel.get("assets", []) if a.get("name") == "Video-Downloader-Mac.zip"), None)
    if not m or not asset:
        return None
    return {"build": int(m.group(1)), "url": asset["browser_download_url"],
            "size": asset.get("size", 0), "name": rel.get("name", "")}


def should_check() -> bool:
    try:
        return time.time() - os.path.getmtime(LAST_CHECK) > 12 * 3600
    except OSError:
        return True


def mark_checked():
    try:
        os.makedirs(APP_SUPPORT, exist_ok=True)
        with open(LAST_CHECK, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def check() -> dict | None:
    """Return release info if a newer build is available, else None."""
    rel = latest_release()
    mark_checked()
    if rel and rel["build"] > int(build_info().get("build", 0)):
        return rel
    return None


def download_and_verify(rel: dict, on_progress=None) -> str:
    """Download the release zip, unpack it, and check it's really this app. Returns new .app path."""
    tmp = tempfile.mkdtemp(prefix="vd-update-")
    zpath = os.path.join(tmp, "update.zip")
    req = urllib.request.Request(rel["url"], headers={"User-Agent": "VideoDownloader-Mac"})
    with urllib.request.urlopen(req, timeout=60, context=_ctx()) as r, open(zpath, "wb") as f:
        total = int(r.headers.get("Content-Length") or rel.get("size") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if on_progress and total:
                on_progress(got / total * 100)

    out = os.path.join(tmp, "x")
    subprocess.run(["ditto", "-x", "-k", zpath, out], check=True, capture_output=True)
    apps = [d for d in os.listdir(out) if d.endswith(".app")]
    if len(apps) != 1:
        raise RuntimeError("The update didn't contain the app.")
    new_app = os.path.join(out, apps[0])

    with open(os.path.join(new_app, "Contents", "Info.plist"), "rb") as f:
        bid = plistlib.load(f).get("CFBundleIdentifier")
    if bid != BUNDLE_ID:
        raise RuntimeError(f"The update isn't this app (found {bid}).")
    v = subprocess.run(["codesign", "--verify", "--deep", "--strict", new_app],
                       capture_output=True, text=True)
    if v.returncode != 0:
        raise RuntimeError("The update's code signature is broken: " + v.stderr.strip()[-200:])
    return new_app


HELPER = r"""#!/bin/bash
# Waits for the app to quit, swaps in the new version (under the new version's
# name, so a renamed app gets its new name), and reopens it.
APP="$1"; NEW="$2"; PID="$3"
DEST="$(dirname "$APP")/$(basename "$NEW")"
for i in $(seq 1 120); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
BACKUP="$(mktemp -d)/previous.app"
if ! mv "$APP" "$BACKUP"; then open "$APP"; exit 1; fi
if [ "$DEST" != "$APP" ] && [ -e "$DEST" ]; then rm -rf "$DEST"; fi
if ditto "$NEW" "$DEST"; then
  rm -rf "$BACKUP"
  open "$DEST"
else
  rm -rf "$DEST"; mv "$BACKUP" "$APP"
  open "$APP"
fi
"""


def install_and_relaunch(new_app: str):
    """Hand off to the helper, which takes over once this app quits."""
    app = current_app_path()
    if not app:
        raise RuntimeError("Updates only work in the packaged app.")
    parent = os.path.dirname(app)
    if not os.access(parent, os.W_OK):
        raise RuntimeError(f"Can't write to {parent}. Move the app into your Applications folder.")
    helper = os.path.join(tempfile.mkdtemp(prefix="vd-helper-"), "swap.sh")
    with open(helper, "w") as f:
        f.write(HELPER)
    os.chmod(helper, 0o755)
    subprocess.Popen(["/bin/bash", helper, app, new_app, str(os.getpid())],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
