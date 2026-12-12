"""
Leftover clean-up for #1 Video App.

While a stream downloads, the engine (yt-dlp) writes pieces next to the video:
  NAME.mp4.part                 the video so far
  NAME.mp4.part-Frag123[.part]  individual stream chunks
  NAME.mp4.ytdl                 resume notes
  NAME.f137.mp4 / NAME.f140.m4a separate video/audio tracks waiting to be joined
  NAME.temp.mp4                 a file mid-conversion
When a download finishes these disappear on their own; when it fails, is cancelled,
or gets stuck, they stay behind. This module finds and removes them.

Only files that match the engine's own naming are touched. The bulky '.part' file
goes to the Trash (recoverable); chunks and notes are deleted (useless on their own).
"""

import glob
import os
import re
import subprocess
import time

FRAG_RE = re.compile(r"^(?P<target>.+?)\.part-Frag\d+(?:\.part)?$")
YTDL_RE = re.compile(r"^(?P<target>.+)\.ytdl$")
PART_RE = re.compile(r"^(?P<target>.+)\.part$")
TRACK_RE = re.compile(r"^(?P<base>.+)\.f[0-9a-zA-Z_-]+\.(?:mp4|m4a|webm|mkv|mp3|aac|opus|ts)(?:\.part)?$")
TEMP_RE = re.compile(r"^(?P<base>.+)\.temp\.(?:mp4|mkv|webm|m4a|mov)$")


def pieces_for(path: str) -> list[str]:
    """Every leftover piece that belongs to one download file the engine reported."""
    if not path:
        return []
    out = []
    target = path[:-5] if path.endswith(".part") else path
    for p in (target + ".part", target + ".ytdl", path if path.endswith(".part") else None):
        if p and os.path.isfile(p):
            out.append(p)
    out += [p for p in glob.glob(glob.escape(target) + ".part-Frag*") if os.path.isfile(p)]
    if TRACK_RE.match(os.path.basename(target)) and os.path.isfile(target):
        out.append(target)          # a lone audio/video track that never got joined
    return sorted(set(out))


def find_leftovers(folder: str, min_age: float = 900, busy: set[str] | None = None) -> list[dict]:
    """Groups of leftovers in a folder (not subfolders).
    Each group: {"name": the video it was for, "delete": [...], "trash": [...], "bytes": n}.
    A group is skipped if any of its files changed within min_age seconds, or if its
    name is in `busy` (downloads still running or waiting)."""
    busy = {os.path.basename(b) for b in (busy or set())}
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    groups: dict[str, dict] = {}

    def add(target, name, kind):
        g = groups.setdefault(target, {"name": target, "delete": [], "trash": [], "evidence": False})
        g[kind].append(os.path.join(folder, name))

    for n in names:
        if n.startswith("."):
            continue
        m = FRAG_RE.match(n)
        if m:
            add(m["target"], n, "delete")
            groups[m["target"]]["evidence"] = True
            continue
        m = YTDL_RE.match(n)
        if m:
            add(m["target"], n, "delete")
            groups[m["target"]]["evidence"] = True
            continue
        m = TEMP_RE.match(n)
        if m:
            add(n, n, "delete")
            groups[n]["evidence"] = True
            continue
        m = TRACK_RE.match(n)
        if m:                                   # NAME.f137.mp4 next to no finished NAME.*
            finished = any(x != n and x.startswith(m["base"] + ".") and not TRACK_RE.match(x)
                           and not x.endswith((".part", ".ytdl")) for x in names)
            if finished or n.endswith(".part"):
                add(n, n, "delete")
                groups[n]["evidence"] = True
            continue
    for n in names:                             # big .part files: only alongside engine pieces
        m = PART_RE.match(n)
        if m and not FRAG_RE.match(n) and m["target"] in groups:
            add(m["target"], n, "trash")

    now = time.time()
    out = []
    for target, g in groups.items():
        if not g["evidence"]:
            continue
        files = g["delete"] + g["trash"]
        if target in busy or any(target.startswith(b) or b.startswith(target) for b in busy if b):
            continue
        try:
            newest = max(os.path.getmtime(f) for f in files)
            size = sum(os.path.getsize(f) for f in files)
        except OSError:
            continue
        if now - newest < min_age:
            continue
        out.append({"name": target, "delete": sorted(g["delete"]), "trash": sorted(g["trash"]),
                    "bytes": size})
    return sorted(out, key=lambda g: g["name"])


def move_to_trash(paths: list[str]) -> list[str]:
    """Move files to the Trash with Finder (recoverable). Returns the ones that didn't move."""
    left = []
    for p in paths:
        if not os.path.exists(p):
            continue
        esc = p.replace("\\", "\\\\").replace('"', '\\"')
        try:
            subprocess.run(["osascript", "-e", f'tell application "Finder" to delete POSIX file "{esc}"'],
                           capture_output=True, text=True, timeout=60)
        except Exception:  # noqa: BLE001
            pass
        if os.path.exists(p):
            left.append(p)
    return left


def remove(delete: list[str], trash: list[str], trash_fn=move_to_trash) -> tuple[int, int]:
    """Delete chunk files, trash .part files. Returns (files removed, bytes freed)."""
    n = freed = 0
    for p in delete:
        try:
            size = os.path.getsize(p)
            os.remove(p)
            n += 1
            freed += size
        except OSError:
            pass
    sizes = {p: os.path.getsize(p) for p in trash if os.path.exists(p)}
    for p in set(sizes) - set(trash_fn(list(sizes))):
        n += 1
        freed += sizes[p]
    return n, freed


def human(nbytes: int) -> str:
    for unit in ("bytes", "KB", "MB", "GB"):
        if nbytes < 1024 or unit == "GB":
            return f"{nbytes:.0f} {unit}" if unit == "bytes" else f"{nbytes:.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:.1f} GB"
