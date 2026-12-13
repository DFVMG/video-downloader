"""
Sort tab for #1 Video App - identify clips, find duplicates and sort them into folders.

For every clip in a folder it works out:
  * the details: length, resolution class (480p ... 4K), orientation, frame rate,
    codecs, bitrate, container, whether it has sound, and if the sound is silent
  * where it came from: the page it was downloaded from (the app remembers this
    for everything it downloads), the site, the uploader, and any link saved in
    the file's own tags or by the browser
  * what's in it: scene and object tags, people, faces (counted only), animals,
    on-screen text, and what can be heard (music, speech, laughter ...), using the
    Mac's own built-in recognition - nothing is uploaded
  * duplicates: the same video saved more than once, even at another size,
    quality or format, using a picture fingerprint of five frames

Then it sorts them into subfolders by any of those (one or two levels deep),
moving or copying, with a preview first and an Undo afterwards. Results are
cached, so a second look at the same folder is instant.
"""

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from array import array
from urllib.parse import parse_qs, unquote, urlparse

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except Exception:  # noqa: BLE001 - allows headless tests
    tk = ttk = filedialog = messagebox = None

try:
    from PIL import Image, ImageTk
except Exception:  # noqa: BLE001
    Image = ImageTk = None

from media_kit.clips import clips_tab
from media_kit.clips.clips_tab import human_len, human_size

APP_SUPPORT = clips_tab.APP_SUPPORT
CACHE_PATH = os.path.join(APP_SUPPORT, "identify-cache.json")
SOURCES_PATH = os.path.join(APP_SUPPORT, "download-sources.json")
UNDO_PATH = os.path.join(APP_SUPPORT, "last-sort.json")
ENGINE_VERSION = 6                      # bump to make old cached results be redone
FP_POINTS = (0.08, 0.27, 0.5, 0.73, 0.92)
VISION_POINTS = (0.15, 0.5, 0.85)

_lock = threading.Lock()


# ---------------------------------------------------------------- small helpers
def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def safe_folder_name(s: str) -> str:
    s = re.sub(r'[/:\\\x00-\x1f]', "-", str(s)).strip(" .") or "Other"
    return s[:80]


# ---------------------------------------------------------------- where it came from
SITE_NAMES = {
    "youtube.com": "YouTube", "youtu.be": "YouTube", "tiktok.com": "TikTok",
    "instagram.com": "Instagram", "facebook.com": "Facebook", "fb.watch": "Facebook",
    "twitter.com": "X (Twitter)", "x.com": "X (Twitter)", "vimeo.com": "Vimeo",
    "reddit.com": "Reddit", "redd.it": "Reddit", "twitch.tv": "Twitch",
    "dailymotion.com": "Dailymotion", "soundcloud.com": "SoundCloud", "rumble.com": "Rumble",
    "bilibili.com": "Bilibili", "streamable.com": "Streamable", "imgur.com": "Imgur",
    "pinterest.com": "Pinterest", "snapchat.com": "Snapchat", "linkedin.com": "LinkedIn",
    "archive.org": "Internet Archive", "eporner.com": "Eporner", "xhamster.com": "xHamster",
    "xnxx.com": "XNXX", "spankbang.com": "SpankBang", "redtube.com": "RedTube", "pornhub.com": "Pornhub",
    "xvideos.com": "XVideos", "bandcamp.com": "Bandcamp", "kick.com": "Kick",
}


def site_from_url(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""
    if not host:
        return ""
    for h in (host, ".".join(host.split(".")[-2:])):
        if h.startswith("www."):
            h = h[4:]
        if h in SITE_NAMES:
            return SITE_NAMES[h]
    parts = [p for p in host.split(".") if p not in ("www", "m", "mobile")]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def record_download(info: dict, page_url: str = ""):
    """Remember where a finished download came from (called by the Videos tab)."""
    path = info.get("filepath") or info.get("_filename") or ""
    if not path:
        return
    entry = {
        "url": info.get("webpage_url") or info.get("original_url") or page_url or "",
        "site": info.get("extractor_key") or "",
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator") or "",
        "title": info.get("title") or "",
        "uploaded": info.get("upload_date") or "",
        "cast": [str(x) for x in (info.get("cast") or [])][:12],
        "artist": info.get("artist") or "",
        "track": info.get("track") or "",
        "release_year": info.get("release_year") or "",
        "when": time.time(),
    }
    if entry["site"] in ("Generic", "HTML5MediaEmbed", ""):
        entry["site"] = site_from_url(entry["url"])
    elif entry["url"]:
        entry["site"] = site_from_url(entry["url"]) or entry["site"]
    with _lock:
        data = _load_json(SOURCES_PATH, {})
        data[os.path.basename(path)] = entry
        if len(data) > 20000:                       # keep the newest
            data = dict(sorted(data.items(), key=lambda kv: kv[1].get("when", 0))[-15000:])
        try:
            _save_json(SOURCES_PATH, data)
        except OSError:
            pass


def _where_froms(path: str) -> list[str]:
    """The download link the browser saves with a file (macOS 'Where from')."""
    if sys.platform != "darwin":
        return []
    try:
        r = subprocess.run(["mdls", "-raw", "-name", "kMDItemWhereFroms", path],
                           capture_output=True, text=True, timeout=10)
        return re.findall(r'"(https?://[^"]+)"', r.stdout or "")
    except Exception:  # noqa: BLE001
        return []


FILENAME_HINTS = (
    (re.compile(r"\[([A-Za-z0-9_-]{11})\]"), "YouTube"),
    (re.compile(r"(?i)\btiktok\b|^\d{19}\.(mp4|mov)$"), "TikTok"),
    (re.compile(r"(?i)_n\.mp4$|instagram|\bIG\b"), "Instagram"),
    (re.compile(r"(?i)snapchat|^snap-"), "Snapchat"),
    (re.compile(r"(?i)^screen recording|^screen shot|^bildschirmaufnahme"), "Screen recording"),
    (re.compile(r"(?i)^IMG_\d+\.(mov|mp4)$|^MOV_\d+|^VID_\d{8}"), "Phone camera"),
    (re.compile(r"(?i)^GH\d{6}|^GX\d{6}|^GOPR"), "GoPro"),
    (re.compile(r"(?i)^DJI_"), "DJI drone"),
    (re.compile(r"(?i)^PXL_\d{8}"), "Phone camera"),
)


def spotlight_meta(path: str) -> dict:
    """Title, authors, description and keywords macOS keeps for a file (Finder's Get Info)."""
    if sys.platform != "darwin":
        return {}
    out = {}
    try:
        r = subprocess.run(["mdls", "-name", "kMDItemTitle", "-name", "kMDItemAuthors", "-name",
                            "kMDItemDescription", "-name", "kMDItemKeywords", "-name", "kMDItemComment",
                            "-name", "kMDItemFinderComment", "-name", "kMDItemPerformers", path],
                           capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return out
    for key, val in re.findall(r"kMDItem(\w+)\s*=\s*(\([^)]*\)|\"[^\"]*\"|\S+)", r.stdout or ""):
        if val == "(null)":
            continue
        items = re.findall(r'"([^"]*)"', val) or [val.strip("() ")]
        items = [x.strip() for x in items if x.strip()]
        if items:
            out[key.lower()] = items
    return out


PERFORMER_TAGS = ("performer", "performers", "actor", "actors", "cast", "starring", "artist", "album_artist",
                  "author", "authors", "com.apple.quicktime.artist", "com.apple.quicktime.author",
                  "model", "models", "pornstar", "pornstars")
CREDIT_RX = re.compile(r"(?i)\b(?:starring|featuring|feat\.?|cast|pornstars?|models?|performers?|actress(?:es)?)"
                       r"\s*[:\-]\s*([^\n|;]{3,120})")


SOFTWARE = re.compile(r"(?i)\b(?:converter|convert|encoder|encoded|handbrake|videoproc|lavf|ffmpeg|libav|"
                      r"premiere|final cut|imovie|davinci|resolve|camtasia|obs|bandicam|wondershare|filmora|"
                      r"movavi|vlc|quicktime|capcut|adobe|apple|software|downloader|recorder|editor|studio|"
                      r"www\.|https?:|\.(?:com|net|org|to|cc|xxx|tv)\b)")


def meta_performers(c: dict) -> list[str]:
    """Performer names written in the file's own metadata (tags, comments, Get Info)."""
    tags = c.get("tags") or {}
    spot = c.get("spotlight") or {}
    raw = []
    for k in PERFORMER_TAGS:
        if tags.get(k):
            raw.append(tags[k])
    for k in ("authors", "performers"):
        raw += spot.get(k, [])
    for k in ("comment", "description", "synopsis", "keywords", "com.apple.quicktime.description",
              "com.apple.quicktime.comment"):
        for m in CREDIT_RX.finditer(str(tags.get(k, ""))):
            raw.append(m.group(1))
    for k in ("comment", "findercomment", "description"):
        for v in spot.get(k, []):
            for m in CREDIT_RX.finditer(v):
                raw.append(m.group(1))
    out = []
    for r in raw:
        if SOFTWARE.search(str(r)):
            continue                                    # 'VideoProc Converter', 'HandBrake 1.6' ...
        for part in re.split(r"\s*(?:,|;|/|&|\band\b|\+)\s*", str(r)):
            part = part.strip(" .\"'")
            if 3 <= len(part) <= 40 and 1 <= len(part.split()) <= 4 and not re.search(r"\d|https?:", part) \
                    and part.lower() not in NAME_STOP and part not in out:
                out.append(part)
    return out[:8]


DL_NAME = re.compile(r"^(?P<site>[A-Za-z0-9.-]+\.(?:com|net|org|xxx|tv))\s*-\s*\[(?P<id>[A-Za-z0-9_-]{6,20})\]\s*"
                     r"(?P<title>.*?)\s*(?:\((?P<q>\d{3,4})p?\))?$", re.IGNORECASE)


def decode_name(name: str) -> str:
    """Browsers sometimes save names web-encoded ('Some%20Title') - turn that back into text."""
    if re.search(r"%[0-9A-Fa-f]{2}", name or ""):
        try:
            name = unquote(name)
        except Exception:  # noqa: BLE001
            pass
    return re.sub(r"\s{2,}", " ", name or "").strip()


def parse_download_name(name: str) -> dict:
    """'EPORNER.COM - [0qMwh76Nj5p] Some Title (720).mp4' -> site, id, title, quality."""
    m = DL_NAME.match(os.path.splitext(decode_name(name))[0])
    if not m:
        return {}
    site = m.group("site").lower()
    return {"site": SITE_NAMES.get(site.removeprefix("www."), site.split(".")[0].capitalize()),
            "id": m.group("id"), "title": m.group("title").strip(), "quality": m.group("q") or ""}


def find_source(path: str, tags: dict, sources: dict | None = None) -> dict:
    sources = _load_json(SOURCES_PATH, {}) if sources is None else sources
    name = os.path.basename(path)
    hit = sources.get(name)
    if not hit:
        stem = os.path.splitext(name)[0]
        for k, v in sources.items():            # same name, converted to another format
            if os.path.splitext(k)[0] == stem:
                hit = v
                break
    if hit:
        return {"url": hit.get("url", ""), "site": hit.get("site", ""),
                "uploader": hit.get("uploader", ""), "title": hit.get("title", ""),
                "uploaded": hit.get("uploaded", ""), "how": "downloaded with this app",
                "artist": hit.get("artist", ""), "track": hit.get("track", ""), "cast": hit.get("cast", []),
                "release_year": hit.get("release_year", "")}
    for key in ("purl", "comment", "description", "url", "website"):
        m = re.search(r"https?://\S+", str(tags.get(key, "")))
        if m:
            u = m.group(0)
            return {"url": u, "site": site_from_url(u), "uploader": tags.get("artist", ""),
                    "title": tags.get("title", ""), "uploaded": "", "how": "link saved in the file"}
    dn = parse_download_name(name)
    if not dn:
        for u in _where_froms(path):
            try:
                q = parse_qs(urlparse(u).query)
            except Exception:  # noqa: BLE001
                q = {}
            for v in q.get("dload", []) + q.get("filename", []):
                dn = parse_download_name(v)
                if dn:
                    break
            if dn:
                break
    if dn:
        return {"url": "", "site": dn["site"], "uploader": "", "title": dn["title"], "uploaded": "",
                "how": "from the site's download name", "video_id": dn["id"]}
    for u in _where_froms(path):
        return {"url": u, "site": site_from_url(u), "uploader": "", "title": "",
                "uploaded": "", "how": "saved by the browser"}
    for rx, site in FILENAME_HINTS:
        if rx.search(name):
            return {"url": "", "site": site, "uploader": tags.get("artist", ""), "title": "",
                    "uploaded": "", "how": "guessed from the file name"}
    make = tags.get("com.apple.quicktime.make") or tags.get("make") or ""
    model = tags.get("com.apple.quicktime.model") or tags.get("model") or ""
    if make or model:
        return {"url": "", "site": f"{make} {model}".strip() or "Camera", "uploader": "",
                "title": "", "uploaded": "", "how": "camera info in the file"}
    return {"url": "", "site": "", "uploader": tags.get("artist", ""), "title": "",
            "uploaded": "", "how": ""}


# ---------------------------------------------------------------- details
def res_class(w: int, h: int) -> str:
    short = min(w, h) if w and h else h
    if not short:
        return ""
    for limit, name in ((4320, "8K"), (2160, "4K"), (1440, "1440p"), (1080, "1080p"),
                        (720, "720p"), (480, "480p"), (360, "360p")):
        if short >= limit * 0.92:
            return name
    return "Low (under 360p)"


def length_bucket(secs: float) -> str:
    if not secs:
        return "Unknown length"
    for limit, name in ((15, "Under 15 sec"), (60, "15 sec - 1 min"), (300, "1 - 5 min"),
                        (1200, "5 - 20 min"), (3600, "20 - 60 min")):
        if secs < limit:
            return name
    return "Over 1 hour"


def details(ffprobe: str, path: str) -> dict:
    d = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "vcodec": "", "acodec": "",
         "bitrate": 0, "channels": 0, "sample_rate": 0, "container": "", "tags": {},
         "created": "", "has_video": False, "has_audio": False, "rotation": 0}
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                           capture_output=True, text=True, timeout=40)
        data = json.loads(r.stdout or "{}")
    except Exception:  # noqa: BLE001
        return d
    fmt = data.get("format") or {}
    d["duration"] = float(fmt.get("duration") or 0)
    d["bitrate"] = int(float(fmt.get("bit_rate") or 0))
    d["container"] = (fmt.get("format_name") or "").split(",")[0]
    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    for s in data.get("streams", []):
        st = {str(k).lower(): str(v) for k, v in (s.get("tags") or {}).items()}
        cover_art = bool((s.get("disposition") or {}).get("attached_pic"))
        if s.get("codec_type") == "video" and not d["has_video"] and not cover_art:
            d["has_video"] = True
            d["vcodec"] = s.get("codec_name") or ""
            d["width"], d["height"] = int(s.get("width") or 0), int(s.get("height") or 0)
            try:
                num, den = (s.get("avg_frame_rate") or s.get("r_frame_rate") or "0/1").split("/")
                d["fps"] = round(float(num) / float(den), 2) if float(den) else 0.0
            except (ValueError, ZeroDivisionError):
                pass
            rot = st.get("rotate") or ""
            for sd in s.get("side_data_list") or []:
                if "rotation" in sd:
                    rot = sd["rotation"]
            try:
                d["rotation"] = int(float(rot)) % 360 if rot != "" else 0
            except ValueError:
                pass
            if d["rotation"] in (90, 270):
                d["width"], d["height"] = d["height"], d["width"]
            for k, v in st.items():
                if v and k not in tags and k not in ("handler_name", "vendor_id", "language", "encoder"):
                    tags[k] = v
        elif s.get("codec_type") == "audio" and not d["has_audio"]:
            d["has_audio"] = True
            d["acodec"] = s.get("codec_name") or ""
            d["channels"] = int(s.get("channels") or 0)
            d["sample_rate"] = int(s.get("sample_rate") or 0)
    d["tags"] = tags
    d["created"] = tags.get("com.apple.quicktime.creationdate") or tags.get("creation_time") \
        or tags.get("date") or ""
    return d


def orientation(w: int, h: int) -> str:
    if not w or not h:
        return ""
    r = w / h
    if r > 1.1:
        return "Landscape"
    if r < 0.9:
        return "Portrait (vertical)"
    return "Square"


# ---------------------------------------------------------------- fingerprint (duplicates)
def _dhash_at(ffmpeg: str, path: str, t: float) -> int | None:
    """128-bit picture fingerprint of one frame (left-right and top-bottom changes).
    -1 for a frame too plain to tell anything (black, one colour, a smooth fade)."""
    try:
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", path,
                            "-frames:v", "1", "-vf", "scale=9:9:flags=area,format=gray",
                            "-f", "rawvideo", "-"], capture_output=True, timeout=30)
    except Exception:  # noqa: BLE001
        return None
    px = r.stdout
    if len(px) < 81:
        return None
    if max(px[:81]) - min(px[:81]) < 6:
        return -1
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (1 if px[y * 9 + x] > px[y * 9 + x + 1] else 0)
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (1 if px[y * 9 + x] > px[(y + 1) * 9 + x] else 0)
    ones = bin(bits).count("1")
    if ones < 10 or ones > 118:
        return -1
    return bits


def fingerprint(ffmpeg: str, path: str, duration: float) -> list[int]:
    if not duration:
        return []
    return [h for h in (_dhash_at(ffmpeg, path, max(0.0, duration * p)) for p in FP_POINTS)
            if h is not None]


def quick_hash(path: str) -> str:
    """Exact-copy check: size + the first and last megabyte."""
    h = hashlib.sha1()
    try:
        size = os.path.getsize(path)
        h.update(str(size).encode())
        with open(path, "rb") as f:
            h.update(f.read(1 << 20))
            if size > 2 << 20:
                f.seek(-(1 << 20), 2)
                h.update(f.read(1 << 20))
    except OSError:
        return ""
    return h.hexdigest()


def _ham(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def same_video(a: dict, b: dict) -> bool:
    if a.get("qhash") and a.get("qhash") == b.get("qhash"):
        return True
    da, db = a.get("duration", 0), b.get("duration", 0)
    if not da or not db or abs(da - db) > max(1.5, 0.02 * max(da, db)):
        return False
    fa, fb = a.get("fp") or [], b.get("fp") or []
    pairs = [(x, y) for x, y in zip(fa, fb) if x >= 0 and y >= 0]
    if len(pairs) < 3:
        return False
    dists = sorted(_ham(x, y) for x, y in pairs)
    # most frames must match closely (allows one odd frame, e.g. a different intro)
    return sum(dists[:-1]) / (len(dists) - 1) <= 14 and dists[len(dists) // 2] <= 18


def quality_score(c: dict) -> tuple:
    """Best copy = highest resolution, then the longest, then the higher bitrate.
    If two copies are equal in every way, either one is kept."""
    return (c.get("height", 0) * c.get("width", 0), round(c.get("duration", 0), 1),
            c.get("bitrate", 0), c.get("has_audio", False), c.get("size", 0))


def group_duplicates(clips: list[dict]) -> int:
    """Sets c['dup'] = group number and c['dup_keep'] = True on the best copy. Returns # groups."""
    for c in clips:
        c.pop("dup", None)
        c.pop("dup_keep", None)
    clips = [c for c in clips if c.get("fp") or c.get("qhash")]
    parent = list(range(len(clips)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    order = sorted(range(len(clips)), key=lambda i: clips[i].get("duration", 0))
    for n, i in enumerate(order):                   # only compare clips of similar length
        di = clips[i].get("duration", 0)
        for j in order[n + 1:]:
            dj = clips[j].get("duration", 0)
            if dj - di > max(1.5, 0.02 * dj):
                break
            if same_video(clips[i], clips[j]):
                parent[find(j)] = find(i)
    # exact copies of zero-length/audio files too
    by_hash = {}
    for i, c in enumerate(clips):
        if c.get("qhash"):
            if c["qhash"] in by_hash:
                parent[find(i)] = find(by_hash[c["qhash"]])
            else:
                by_hash[c["qhash"]] = i
    groups: dict[int, list[int]] = {}
    for i in range(len(clips)):
        groups.setdefault(find(i), []).append(i)
    n = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        n += 1
        best = max(members, key=lambda i: quality_score(clips[i]))
        for i in members:
            clips[i]["dup"] = n
            clips[i]["dup_keep"] = i == best
    return n


# ---------------------------------------------------------------- what's in it
CATEGORY_WORDS = (
    ("Screen & text", ("screenshot", "document", "text", "computer", "monitor", "screen", "diagram",
                       "chart", "illustrations", "cartoon", "website", "menu")),
    ("Sports & fitness", ("sport", "ball", "soccer", "football", "basketball", "baseball", "tennis",
                          "golf", "stadium", "gym", "fitness", "athlete", "boxing", "wrestling",
                          "skateboard", "surfing", "ski", "swimming", "racing", "motorsport")),
    ("Music & concerts", ("concert", "musical_instrument", "guitar", "piano", "drum", "stage",
                          "microphone", "music", "singer", "performance", "dj")),
    ("Vehicles", ("car", "vehicle", "truck", "motorcycle", "bus", "train", "aircraft", "airplane",
                  "boat", "ship", "bicycle", "wheel", "automobile", "road")),
    ("Animals & pets", ("animal", "dog", "cat", "bird", "horse", "pet", "mammal", "fish", "insect",
                        "canine", "feline", "wildlife", "reptile")),
    ("Food & cooking", ("food", "dish", "meal", "kitchen", "cooking", "dessert", "drink", "fruit",
                        "vegetable", "baked_goods", "restaurant")),
    ("Nature & outdoors", ("outdoor", "sky", "mountain", "tree", "forest", "beach", "ocean", "water",
                           "sea", "lake", "river", "sunset", "sunrise", "snow", "landscape", "plant",
                           "flower", "grass", "desert", "garden")),
    ("City & buildings", ("building", "city", "street", "architecture", "skyscraper", "house",
                          "bridge", "structure", "urban", "interior_room", "room", "office")),
    ("People", ("people", "person", "adult", "child", "crowd", "portrait", "selfie", "face",
                "wedding", "party", "celebration")),
    ("Games", ("video_game", "game", "gaming")),
)


def _label_words(label: str) -> set:
    return set(re.split(r"[_\s/-]+", label.lower())) | {label.lower()}


def categorize(labels: dict, people: int, text_lines: int, sounds: dict, has_video: bool) -> str:
    if not has_video:
        if sounds.get("music", 0) >= 0.3:
            return "Music & concerts"
        return "Audio only"
    score: dict[str, float] = {}
    for label, conf in labels.items():
        words = _label_words(label)
        for cat, keys in CATEGORY_WORDS:
            if any(k in words or k == label.lower() for k in keys):
                score[cat] = score.get(cat, 0) + conf
    if people:
        score["People"] = score.get("People", 0) + 0.4 + 0.1 * min(people, 5)
    if text_lines >= 6:
        score["Screen & text"] = score.get("Screen & text", 0) + 0.6
    if sounds.get("music", 0) >= 0.5:
        score["Music & concerts"] = score.get("Music & concerts", 0) + 0.3
    if not score:
        return "Other"
    return max(score.items(), key=lambda kv: kv[1])[0]


def pretty_label(label: str) -> str:
    return label.replace("_", " ").replace("other", "").strip()


def _vision_frames(ffmpeg: str, path: str, duration: float, tmp: str) -> list[str]:
    out = []
    for n, p in enumerate(VISION_POINTS):
        jpg = os.path.join(tmp, f"v{n}.jpg")
        t = max(0.0, duration * p) if duration else 0.0
        try:
            subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", path,
                            "-frames:v", "1", "-vf", "scale='min(768,iw)':-2", "-q:v", "3", jpg],
                           capture_output=True, timeout=40)
        except Exception:  # noqa: BLE001
            continue
        if os.path.exists(jpg) and os.path.getsize(jpg) > 0:
            out.append(jpg)
    return out


def _audio_sample(ffmpeg: str, path: str, duration: float, tmp: str) -> str | None:
    wav = os.path.join(tmp, "a.wav")
    start = duration * 0.1 if duration > 90 else 0.0
    try:
        subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", path,
                        "-t", "60", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav],
                       capture_output=True, timeout=90)
    except Exception:  # noqa: BLE001
        return None
    return wav if os.path.exists(wav) and os.path.getsize(wav) > 1000 else None


def loudness(wav: str) -> float:
    """Average level of a 16-bit mono wav in dB (-90 = silent)."""
    try:
        with open(wav, "rb") as f:
            raw = f.read()
        i = raw.find(b"data")
        a = array("h")
        a.frombytes(raw[i + 8:len(raw) - (len(raw) - i - 8) % 2] if i >= 0 else b"")
        if sys.byteorder != "little":
            a.byteswap()
        if not a:
            return -90.0
        step = max(1, len(a) // 200000)
        vals = a[::step]
        ms = sum(v * v for v in vals) / len(vals)
        import math
        return round(20 * math.log10(max(ms ** 0.5, 1) / 32768), 1)
    except Exception:  # noqa: BLE001
        return -90.0


def run_vision(helper: str | None, args: list[str], timeout=120):
    if not helper:
        return None
    try:
        r = subprocess.run([helper] + args, capture_output=True, text=True, timeout=timeout)
        return json.loads((r.stdout or "").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return None


def identify(ffmpeg: str, ffprobe: str, helper: str | None, path: str, sources: dict | None = None,
             look_inside: bool = True) -> dict:
    """Everything the Sort tab knows about one clip."""
    st = os.stat(path)
    c = {"path": path, "name": os.path.basename(path), "size": st.st_size, "mtime": st.st_mtime,
         "v": ENGINE_VERSION}
    c.update(details(ffprobe, path))
    c["res"] = res_class(c["width"], c["height"]) if c["has_video"] else "Audio only"
    c["orient"] = orientation(c["width"], c["height"]) if c["has_video"] else ""
    c["length"] = length_bucket(c["duration"])
    c["spotlight"] = spotlight_meta(path)
    st_title = (c["spotlight"].get("title") or [""])[0]
    if st_title.strip().lower() in (c["name"].lower(), os.path.splitext(c["name"])[0].lower()):
        st_title = ""                     # Spotlight just repeats the file name
    if st_title and not c["tags"].get("title"):
        c["tags"]["title"] = st_title
    c["source"] = find_source(path, c["tags"], sources)
    c["qhash"] = quick_hash(path)
    c["fp"] = fingerprint(ffmpeg, path, c["duration"]) if c["has_video"] else []
    c["labels"], c["text"], c["faces"], c["people"], c["animals"], c["sounds"] = {}, [], 0, 0, {}, {}
    c["loud"] = None
    c["looked"] = False
    with tempfile.TemporaryDirectory() as tmp:
        if c["has_audio"]:
            wav = _audio_sample(ffmpeg, path, c["duration"], tmp)
            if wav:
                c["loud"] = loudness(wav)
                if look_inside:
                    res = run_vision(helper, ["sound", wav])
                    if isinstance(res, dict):
                        c["sounds"] = {k: round(v, 2) for k, v in (res.get("sounds") or {}).items()
                                       if v >= 0.1}
        if c["has_video"] and look_inside:
            frames = _vision_frames(ffmpeg, path, c["duration"], tmp)
            res = run_vision(helper, ["image"] + frames) if frames else None
            if isinstance(res, list):
                c["looked"] = True
                text_seen = []
                for fr in res:
                    if not isinstance(fr, dict):
                        continue
                    for k, v in (fr.get("labels") or {}).items():
                        c["labels"][k] = max(c["labels"].get(k, 0), round(v, 2))
                    for k, v in (fr.get("animals") or {}).items():
                        c["animals"][k] = max(c["animals"].get(k, 0), round(v, 2))
                    c["faces"] = max(c["faces"], int(fr.get("faces") or 0))
                    c["people"] = max(c["people"], int(fr.get("people") or 0))
                    for line in fr.get("text") or []:
                        if line not in text_seen and len(line.strip()) > 1:
                            text_seen.append(line.strip())
                c["text"] = text_seen[:40]
                c["labels"] = dict(sorted(c["labels"].items(), key=lambda kv: -kv[1])[:25])
    c["category"] = categorize(c["labels"], max(c["people"], c["faces"]), len(c["text"]),
                               c["sounds"], c["has_video"]) if (c["looked"] or not c["has_video"]) \
        else "Not looked at"
    c["silent"] = c["has_audio"] and c["loud"] is not None and c["loud"] < -55
    return c


def tag_list(c: dict, n: int = 6) -> list[str]:
    tags = []
    for k, v in sorted(c.get("labels", {}).items(), key=lambda kv: -kv[1]):
        if v >= 0.35 and pretty_label(k):
            tags.append(pretty_label(k))
    for k in c.get("animals", {}):
        if k.lower() not in tags:
            tags.insert(0, k.lower())
    for k, v in sorted(c.get("sounds", {}).items(), key=lambda kv: -kv[1]):
        if v >= 0.25:
            tags.append("♪ " + pretty_label(k))
    return tags[:n]


def sound_kind(c: dict) -> str:
    if not c.get("has_audio"):
        return "No sound"
    if c.get("silent"):
        return "Silent"
    s = c.get("sounds") or {}
    if s.get("music", 0) >= 0.4:
        return "Music"
    if s.get("speech", 0) >= 0.3:
        return "Speech"
    return "Has sound"


# ---------------------------------------------------------------- sorting
SORT_KEYS = {
    "What's in it": lambda c: c.get("category") or "Other",
    "Source site": lambda c: (c.get("source") or {}).get("site") or "Unknown source",
    "Uploader / channel": lambda c: (c.get("source") or {}).get("uploader") or "Unknown uploader",
    "Resolution": lambda c: c.get("res") or "Unknown",
    "Orientation": lambda c: c.get("orient") or "Audio only",
    "Length": lambda c: c.get("length") or "Unknown length",
    "Month": lambda c: time.strftime("%Y-%m %B", time.localtime(c.get("mtime", 0))),
    "Year": lambda c: time.strftime("%Y", time.localtime(c.get("mtime", 0))),
    "Sound": sound_kind,
    "File type": lambda c: os.path.splitext(c["name"])[1].lstrip(".").upper() or "Other",
    "People in it": lambda c: ("No people" if not max(c.get("people", 0), c.get("faces", 0)) else
                               "1 person" if max(c.get("people", 0), c.get("faces", 0)) == 1 else
                               "Group (2+)") if c.get("has_video") else "Audio only",
    "Duplicates": lambda c: ("Duplicates - best copy" if c.get("dup_keep") else
                             "Duplicates - extra copies") if c.get("dup") else "No duplicates",
}
SORT_CHOICES = list(SORT_KEYS)
NONE = "(nothing)"


def plan_sort(clips: list[dict], dest: str, first: str, second: str = NONE) -> list[tuple[str, str]]:
    """[(from, to)] - the moves a sort would make. Never overwrites: adds (2), (3) ..."""
    plan, taken = [], set()
    for c in clips:
        parts = [safe_folder_name(SORT_KEYS[first](c))]
        if second and second != NONE and second != first:
            parts.append(safe_folder_name(SORT_KEYS[second](c)))
        folder = os.path.join(dest, *parts)
        base, ext = os.path.splitext(c["name"])
        to = os.path.join(folder, c["name"])
        n = 2
        while (to in taken or os.path.exists(to)) and os.path.abspath(to) != os.path.abspath(c["path"]):
            to = os.path.join(folder, f"{base} ({n}){ext}")
            n += 1
        if os.path.abspath(to) == os.path.abspath(c["path"]):
            continue
        taken.add(to)
        plan.append((c["path"], to))
    return plan


def _carry_source(src: str, dst: str, copy: bool):
    """A renamed clip keeps its 'where it came from' info."""
    a, b = os.path.basename(src), os.path.basename(dst)
    if a == b:
        return
    with _lock:
        data = _load_json(SOURCES_PATH, {})
        if a in data:
            data[b] = data[a] if copy else data.pop(a)
            try:
                _save_json(SOURCES_PATH, data)
            except OSError:
                pass


def do_sort(plan, copy: bool, progress=None, root: str | None = None) -> tuple[list, list]:
    done, failed = [], []
    root = root or (os.path.commonpath([os.path.dirname(d) for _, d in plan]) if plan else "")
    made_root = bool(root) and not os.path.exists(root)
    for i, (src, dst) in enumerate(plan):
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                raise FileExistsError(dst)
            if copy:
                shutil.copy2(src, dst)
            else:
                shutil.move(src, dst)
            done.append((src, dst))
            _carry_source(src, dst, copy)
        except Exception as e:  # noqa: BLE001
            failed.append((src, str(e)))
        if progress:
            progress(i + 1, len(plan))
    try:
        _save_json(UNDO_PATH, {"copy": copy, "moves": done, "when": time.time(), "root": root,
                               "made_root": made_root})
    except OSError:
        pass
    return done, failed


def undo_last_sort() -> tuple[int, list]:
    data = _load_json(UNDO_PATH, None)
    if not data or not data.get("moves"):
        return 0, []
    n, failed = 0, []
    for src, dst in reversed(data["moves"]):
        try:
            if data.get("copy"):
                if os.path.exists(dst):
                    os.remove(dst)
            else:
                if os.path.exists(src):
                    raise FileExistsError(f"something is already at {src}")
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
                _carry_source(dst, src, False)
            n += 1
            # tidy away folders the sort made that are now empty
            root = data.get("root") or ""
            d = os.path.dirname(dst)
            while root and d.startswith(root) and (d != root or data.get("made_root")):
                try:
                    os.rmdir(d)
                except OSError:
                    break
                if d == root:
                    break
                d = os.path.dirname(d)
        except Exception as e:  # noqa: BLE001
            failed.append(f"{os.path.basename(dst)}: {e}")
    os.replace(UNDO_PATH, UNDO_PATH + ".undone")
    return n, failed


def _next_number(folder: str, name: str) -> int:
    """1 + the highest Name_NN already in the folder."""
    rx = re.compile(r"^" + re.escape(name) + r"_(\d+)(?:_[\d-]+)?(?: \(\d+\))*\.[^.]+$", re.IGNORECASE)
    hi = 0
    try:
        for f in os.listdir(folder):
            m = rx.match(f)
            if m:
                hi = max(hi, int(m.group(1)))
    except OSError:
        pass
    return hi + 1


def _deslug(t: str) -> str:
    """'jane-doe_pool.party-1080p-a8f3c9' -> 'jane doe pool party 1080p'"""
    t = decode_name(t)
    ext = os.path.splitext(t)[1].lower()
    if ext in clips_tab.VIDEO_EXT or ext in clips_tab.AUDIO_EXT:
        t = t[: -len(ext)]
    t = re.sub(r"(?i)\b(?:www\.)?[a-z0-9-]+\.(?:com|net|org|xxx|tv)\b\s*-?", " ", t)      # site.com
    t = re.sub(r"\[[A-Za-z0-9_-]{6,20}\]", " ", t)                                     # [video id]
    t = re.sub(r"\(\s*\d{3,4}p?\s*\)", " ", t)                                         # (720)
    t = t.replace("_", " ")
    if " " not in t.strip() and re.search(r"[-.]", t):
        t = re.sub(r"[-.]+", " ", t)
    t = re.sub(r"(?i)\s[-_]?(?:[0-9a-f]{6,}|\d{5,})\s*$", "", " " + t).strip()   # trailing ids
    return re.sub(r"\s{2,}", " ", t).strip()


SITE_JUNK = re.compile(
    r"\s*[-|–—:]\s*(?:xhamster|spankbang|eporner|pornhub|xvideos|xnxx|redtube|youporn|tube8|"
    r"porntrex|hqporner|txxx|beeg|motherless|youtube|vimeo|free porn.*|porn videos?.*|hd porn.*)\b.*$",
    re.IGNORECASE)
NOT_A_TITLE = re.compile(r"^(?:img|mov|vid|dsc|pxl|clip|video|untitled|download|screen recording|hqcollect|collect|"
                         r"scene|part|movie)[\s_-]*\d*$|"
                         r"^[0-9a-f_\-\s]{6,}$|^\d+$", re.IGNORECASE)


def scene_name(c: dict, model: str, others=()) -> str:
    """The scene's title, from what the site said or the file's tags or name - with the
    model's name, site names and video junk taken off. '' if there's nothing useful."""
    src = c.get("source") or {}
    tags = c.get("tags") or {}
    stem = os.path.splitext(c.get("name", ""))[0]
    for raw in (src.get("title", ""), tags.get("title", ""), stem):
        t = _deslug(raw or "")
        t = re.sub(r"\s*[\(\[](?:\d{3,4}p|hd|4k|uhd|full ?hd|\d+fps)[\)\]]", "", t, flags=re.IGNORECASE)
        t = SITE_JUNK.sub("", t)
        t = re.sub(r"(?i)\b(?:\d{3,4}p|uhd|full ?hd|hd|4k|\d+fps|x264|h264|hevc|web-?dl)\b", " ", t)
        for who in [model, *others]:
            if not who:
                continue
            parts = [re.escape(w) for w in who.split()]
            pat = r"[\s._-]*".join(parts)
            t = re.sub(r"(?i)\b" + pat + r"\b", " ", t)
            t = re.sub(r"(?i)\b" + "".join(parts) + r"\b", " ", t)
        for _ in range(3):
            t = re.sub(r"(?i)^\s*(?:in|with|and|&|feat\.?|ft\.?|starring|-|–|—|:|\||,)(?=\s|$)\s*", "",
                       t.strip())
            t = re.sub(r"(?i)\s+(?:with|and|&|feat\.?|ft\.?|,|-)\s*$", "", t.strip())
        t = re.sub(r"\s{2,}", " ", t).strip(" -–—:|.,_")
        t = re.sub(r"(?i)[\s(]*\b(19|20)\d{2}\)?$", "", t).strip(" -–—:|.,_(")   # year goes at the end anyway
        own = re.escape(safe_folder_name(model)) if model else "^$"
        if re.fullmatch(r"(?i)" + own + r"[ _]\d+(?:[ _](?:\((?:19|20)\d{2}\)|[\d-]{4,10}))?", raw or ""):
            continue                                       # one of our own Name_01 names
        m_own = re.fullmatch(r"(?i)" + own + r"_(.+?)(?:_((?:19|20)\d{2}(?:-\d{2}-\d{2})?))?", raw or "")
        if m_own:
            t = m_own.group(1)                             # Name_Scene_Date -> Scene
        if len(re.sub(r"[^A-Za-z]", "", t)) >= 3 and not NOT_A_TITLE.match(t):
            if t == t.lower():
                t = " ".join(w[:1].upper() + w[1:] for w in t.split())
            return t[:120]
    return ""


def date_made(c: dict) -> str:
    """When the clip was produced: YYYY-MM-DD when known (the file's date tag, else the day
    the site published it), otherwise just the year, otherwise ''."""
    tags = c.get("tags") or {}
    this_year = time.localtime().tm_year
    for v in (tags.get("date"), tags.get("com.apple.quicktime.creationdate"), tags.get("year"),
              (c.get("source") or {}).get("uploaded")):
        v = str(v or "")
        m = re.match(r"((?:19|20)\d{2})-?(\d{2})-?(\d{2})", v)
        if m and int(m.group(1)) <= this_year:
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        m = re.match(r"((?:19|20)\d{2})", v)
        if m and int(m.group(1)) <= this_year:
            return m.group(1)
    for raw in ((c.get("source") or {}).get("title", ""), c.get("name", "")):
        m = re.search(r"[\(\[\s_.-]((?:19|20)\d{2})[\)\]\s_.-]", f" {raw} ")
        if m and 1990 <= int(m.group(1)) <= this_year:
            return m.group(1)
    return ""


def year_made(c: dict) -> str:
    return date_made(c)[:4]


def plan_naming(clips: list[dict], parent: str, name: str, scenes: bool = True,
                others=()) -> list[tuple[str, str]]:
    """Move clips into parent/<name>/ named 'Performer_Scene Title_YYYY-MM-DD.ext'.
    No scene title -> 'Performer_01_YYYY-MM-DD.ext' (numbered on from any already there).
    No date -> the date part is left off. scenes=False -> 'Performer_01', 'Performer_02' ..."""
    name = safe_folder_name(name)
    folder = os.path.join(parent, name)
    n = _next_number(folder, name)
    width = max(2, len(str(n - 1 + len(clips))))
    plan, taken = [], set()
    bad = r'[/:\\\x00-\x1f]'
    for c in sorted(clips, key=lambda c: (c.get("mtime", 0), c["name"])):
        ext = os.path.splitext(c["name"])[1].lower()
        scene = re.sub(bad, "-", scene_name(c, name, others)).replace("_", " ") if scenes else ""
        when = date_made(c) if scenes else ""
        tail = f"_{when}" if when else ""
        if scene:
            stem = f"{name}_{scene}{tail}"
            to, k = os.path.join(folder, stem + ext), 2
            while to in taken or (os.path.exists(to) and os.path.abspath(to) != os.path.abspath(c["path"])):
                to = os.path.join(folder, f"{stem} ({k}){ext}")
                k += 1
        else:
            while True:
                to = os.path.join(folder, f"{name}_{n:0{width}d}{tail}{ext}")
                n += 1
                if to not in taken and not os.path.exists(to):
                    break
        if os.path.abspath(to) == os.path.abspath(c["path"]):
            continue
        taken.add(to)
        plan.append((c["path"], to))
    return plan


def _norm(t: str) -> str:
    return " " + re.sub(r"[^0-9a-z]+", " ", t.lower()).strip() + " "


NAME_STOP = set("""a an the and or of in on at to for with from by is are was be this that my your our
his her their its me you we they she he it new hot sexy best full video videos clip clips scene part
official hd uhd full 4k 1080p 720p 480p free porn xxx amateur teen milf big small little first time
pov hd sex fuck fucks fucked fucking gets got get girl girls guy guys wife husband step mom dad sister
brother friend friends hard rough solo lesbian anal oral blowjob cumshot creampie compilation homemade
real public outdoor shower bed bedroom kitchen hotel room office car pool beach night day morning
episode vol volume season ep trailer preview exclusive premium uncut extended edition version remastered
live music audio lyrics lyric feat ft vs vevo topic channel and dick cock pussy ass tits boobs black white
ebony asian latina blonde brunette redhead busty thick interracial bbc pawg hot horny naughty wet
bounces bouncing rides riding gets takes loves fucks sucks hqcollect collection compilation""".split())


def _words(t: str) -> list[str]:
    return re.findall(r"[A-Za-z][A-Za-z'.]*[A-Za-z]|[A-Za-z]", t)


# Folder names that are never a performer: system, sorting and media-type folders.
NOT_A_PERFORMER = re.compile(
    r"(?i)^(?:clips?|videos?|movies?|films?|tv|tv shows?|shows?|series|music|music videos?|downloads?|"
    r"desktop|documents|untitled folder.*|new folder.*|sorted|unsorted|to sort|done|misc|other|others|temp|tmp|"
    r"backup|back ?up|.*back ?up|my passport.*|volumes|users|sample clips|book covers?|covers?|pictures?|photos?|"
    r"1 person|group \(2\+\)|no people|people|audio only|duplicates.*|not looked at|unknown.*|"
    r"\d{3,4}p|[248]k|\d{4}(?:-\d{2}.*)?|season ?\d+|s\d+|"
    # categories, not people
    r"bbw|pawg|milf|milfs|gilf|teen|teens|amateur|amateurs|asian|asians|ebony|black|white|latina|latinas|"
    r"interracial|ir|gay|lesbian|lesbians|trans|shemale|bi|solo|anal|oral|pov|hentai|jav|cosplay|"
    r"threesome|threesomes|3 ?way|foursome|group|gangbang|orgy|compilation|compilations|best|favorites?|"
    r"favourites?|top|new|old|full|full films?|full movies?|fat|fat guy|dark|vintage|classic|retro|"
    r"public|outdoor|massage|bdsm|fetish|feet|creampie|blowjob|big tits|big ass|busty|petite|mature|"
    r"homemade|webcam|cam|onlyfans|of|leaks?|premium|outdoors?|thick|tranny|midget|muscular|oiled|hot ?wife|"
    r"\d0s|small .+|big .+|huge .+|.+ girls|.+ models?|.+ casting|art .+|blowjobs?|anals?|bbc|cuckold)$")


def folder_hint(c: dict) -> str:
    """The performer from the folder the clip is filed in: the nearest enclosing folder that isn't
    a system or sorting folder (Clips, Downloads, Sorted, 1080p, Season 1 ...)."""
    d = os.path.dirname(c.get("path", ""))
    for _ in range(3):
        f = os.path.basename(d)
        if not f or d in ("/", "") or os.path.dirname(d) in ("/Volumes", "/Users", "/"):
            return ""                                  # reached the drive or home folder
        if not NOT_A_PERFORMER.match(f.strip()) and len(f.strip()) >= 2 and len(f.split()) <= 4 \
                and not re.search(r"[\\/]", f):
            f = " ".join(f.split())
            return " ".join(w[:1].upper() + w[1:] for w in f.split()) if f == f.lower() else f
        d = os.path.dirname(d)
    return ""


def suggest_names(clips: list[dict], limit: int = 60) -> list[tuple[str, int]]:
    """Likely performer names written in the clips' titles, file names and uploaders, with
    how many clips each appears in. Text only - nobody is identified from a picture."""
    counts: dict[str, set] = {}
    shown: dict[str, str] = {}
    strong: set = set()                 # written like a name (capitalised, or the uploader)

    def add(name, idx, sure=False):
        name = re.sub(r"\s+", " ", name).strip(" .'-")
        ws = name.split()
        if not 1 <= len(ws) <= 3 or any(w.lower() in NAME_STOP for w in ws) or len(name) < 4:
            return
        if any(len(w) < 2 for w in ws) or any(ch.isdigit() for ch in name):
            return
        key = name.lower()
        counts.setdefault(key, set()).add(idx)
        if sure:
            strong.add(key)
        if key not in shown or (name[0].isupper() and not shown[key][0].isupper()):
            shown[key] = " ".join(w[:1].upper() + w[1:] for w in ws) if name == name.lower() else name
    for i, c in enumerate(clips):
        src = c.get("source") or {}
        texts = [src.get("title", ""), str((c.get("tags") or {}).get("title", "")),
                 _deslug(os.path.splitext(c.get("name", ""))[0])]
        for who in list(src.get("cast") or []) + meta_performers(c):
            add(str(who), i, sure=True)
        fh = folder_hint(c)
        if fh:
            add(fh, i, sure=True)
        up = (src.get("uploader") or "").strip()
        if up and len(up.split()) <= 3:
            add(up, i, sure=True)
        for t in texts:
            if not t:
                continue
            t = SITE_JUNK.sub("", t)
            # "Jane Doe - Scene", "Jane Doe & Ann Lee", "... with Jane Doe", "... starring Jane Doe"
            for part in re.split(r"\s+(?:-|–|—|\||:|&|and|x|with|feat\.?|ft\.?|starring|vs\.?)\s+|,\s*", t,
                                 flags=re.IGNORECASE):
                ws = _words(part)
                caps = [w for w in ws if w[:1].isupper()]
                # runs of 2-3 capitalised words in a mixed-case title
                run = []
                for w in ws + ["#"]:
                    if w[:1].isupper() and w.lower() not in NAME_STOP and not w.isupper():
                        run.append(w)
                        continue
                    if 2 <= len(run) <= 3:
                        add(" ".join(run), i, sure=True)
                    run = []
                if not caps and 2 <= len(ws) <= 3:        # an all-lowercase "jane doe" chunk
                    add(" ".join(ws), i)
            # all-lowercase file names: every 2-word pair (kept only if it repeats across clips)
            if t == t.lower():
                ws = [w for w in _words(t)]
                for a, b in zip(ws, ws[1:]):
                    add(f"{a} {b}", i)
    out = []
    for key, idxs in counts.items():
        n = len(idxs)
        if n >= 2 or key in strong:
            out.append((shown[key], n))
    # drop a 2-word name that only ever appears inside a longer one
    out.sort(key=lambda kv: (-kv[1], kv[0]))
    keep = []
    for name, n in out:
        if any(name.lower() in other.lower() and other != name and m >= n for other, m in keep):
            continue
        # "Jane Doe Bounces" is just "Jane Doe" plus a word from the title
        if any(other.lower() in name.lower() and other != name and m >= n for other, m in out):
            continue
        keep.append((name, n))
    return keep[:limit]


GENERIC_FOLDERS = re.compile(
    r"(?i)^(?:sorted|other|unknown.*|audio only|no .*|has .*|silent|music|speech|landscape|portrait.*|square|"
    r"\d{4}(?:-\d{2}.*)?|\d+p|4k|8k|low .*|under .*|over .*|\d+ - \d+ .*|duplicates.*|not looked at|"
    r"[a-z0-9]{2,5}|new folder|untitled folder.*|downloads|movies|videos|clips|music & concerts|sample clips|"
    r"desktop|documents|my clips|my videos|to sort|unsorted|misc|temp|tmp|backup|back up|.*back ?up.*|"
    r"people|animals & pets|vehicles|games|screen & text|sports & fitness|food & cooking|"
    r"nature & outdoors|city & buildings|group \(2\+\)|1 person)$")


def learn_known_performers(folders) -> list[str]:
    """Performer names you've already sorted: folder names that hold Name_... files, and
    the Name part of files named Name_Scene_Date or Name_01."""
    seen: dict[str, str] = {}
    for top in folders:
        if not top or not os.path.isdir(top):
            continue
        for root, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if root.count(os.sep) - top.count(os.sep) > 3:
                dirs[:] = []
            folder = os.path.basename(root)
            media = [f for f in files if os.path.splitext(f)[1].lower() in clips_tab.VIDEO_EXT | clips_tab.AUDIO_EXT]
            prefixes = {}
            for f in media:
                m = re.match(r"^([^_]{3,40})_", f)
                if m:
                    prefixes[m.group(1).strip()] = prefixes.get(m.group(1).strip(), 0) + 1
            for name, n in prefixes.items():
                if not GENERIC_FOLDERS.match(name) and len(name.split()) <= 4 and not re.search(r"\d", name):
                    seen.setdefault(name.lower(), name)
            if media and folder.lower() in {k.lower() for k in prefixes}:
                seen.setdefault(folder.lower(), folder)
    return sorted(seen.values(), key=str.lower)


def match_names(clips: list[dict], names: list[str]) -> tuple[dict, list[dict]]:
    """{name: [clips]} for clips whose file name, original title or uploader contains the
    name (as whole words; 'Anna Bell' also matches 'anna_bell' and 'AnnaBell'). A clip that
    matches several names goes with the first one listed. Returns (matches, unmatched)."""
    out = {n: [] for n in names}
    left = []
    for c in clips:
        src = c.get("source") or {}
        text = " ".join([os.path.splitext(c["name"])[0], src.get("title", ""), src.get("uploader", ""),
                         " , ".join(src.get("cast") or []), " , ".join(meta_performers(c)), folder_hint(c),
                         str((c.get("tags") or {}).get("title", "")),
                         str((c.get("tags") or {}).get("artist", ""))])
        spaced = _norm(text)
        squashed = re.sub(r"[^0-9a-z]+", "", text.lower())
        for n in names:
            key = _norm(n)
            if key.strip() and (key in spaced or (len(key.replace(" ", "")) >= 6 and
                                                  key.replace(" ", "") in squashed)):
                out[n].append(c)
                break
        else:
            left.append(c)
    return out, left


def files_to_clips(paths) -> list[dict]:
    out = []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        if st.st_size:
            out.append({"path": p, "name": os.path.basename(p), "size": st.st_size, "mtime": st.st_mtime,
                        "audio_only": os.path.splitext(p)[1].lower() in clips_tab.AUDIO_EXT})
    out.sort(key=lambda c: c["name"].lower())
    return out


def quality_label(w: int, h: int) -> str:
    """720p, 1080p, 2K, 4K (by the picture's short side), or e.g. 480p."""
    short = min(w, h) if w and h else (h or 0)
    if not short:
        return ""
    for limit, name in ((4320, "8K"), (2160, "4K"), (1440, "2K"), (1080, "1080p"), (720, "720p"),
                        (480, "480p"), (360, "360p")):
        if short >= limit * 0.92:
            return name
    return f"{short}p"


def length_label(secs: float) -> str:
    """Whole minutes: 28:24 -> '28m', 1:05:12 -> '65m' (a clip under a minute is '1m')."""
    secs = int(secs or 0)
    if not secs:
        return ""
    return f"{max(1, secs // 60)}m"


DETAIL_SUFFIX = re.compile(r"(?:_(?:\d{3,4}p|2K|4K|8K))?(?:_(?:\d+h)?\d{1,4}m(?:\d{2}s)?)?(?: \(\d+\))?$")


SCENE_RELEASE = re.compile(r"^[A-Za-z0-9]+\.(?:\d{2}\.){3}(.+)$")      # Site.15.12.25.Names.Title.XXX...
TITLE_JUNK_WORD = re.compile(
    r"(?i)^(?:\d{4,}|\d+[_-]?(?:p|m|hd|hq|sd)|\d{3,4}p\d*|hq|hd|sd|lq|h\.?26[45]|x26[45]|hevc|avc|mp4|mkv|"
    r"xxx|internal|web-?dl|webrip|uhd|\d+fps|3d|vr|sbs|ktr|\w+\.(?:com|net|org|to|cc|xxx|tv|me))$")
WATERMARK = re.compile(r"(?i)(?:\b\w+\.(?:to|cc|com|net|org|xxx|tv|me)\b.*\b(?:download|rips?|free|porn)|"
                       r"\bdownloads?\b|\bvisit\b|\bwww\.)")


def strip_title_junk(t: str) -> str:
    """Drop download numbers, quality tags, codecs, site addresses and release-group bits from a title."""
    m = SCENE_RELEASE.match(t.strip())
    if m:                                                  # scene release: keep only the names and title
        rest = m.group(1).split(".")
        for i, w in enumerate(rest):
            if MOVIE_JUNK.match(w) or w.upper() in ("XXX", "MP4-KTR") or re.match(r"(?i)^(?:xxx|mp4)\b", w):
                rest = rest[:i]
                break
        t = " ".join(rest)
    words = re.split(r"[\s_]+", t)
    keep = [w for w in words if w and not TITLE_JUNK_WORD.match(w.strip("()[]-.,"))]
    t = " ".join(keep)
    t = re.sub(r"(?i)\s*[-.]?\b(?:mp4|mkv)\s*-\s*\w+$", "", t)
    return re.sub(r"\s{2,}", " ", t).strip(" -–—:|.,_")


def clip_title(c: dict) -> str:
    """The clip's title: what the site called it, else its own title tag, else a cleaned-up file name."""
    src = c.get("source") or {}
    stem = decode_name(os.path.splitext(c.get("name", ""))[0])
    for raw in (src.get("title", ""), (c.get("tags") or {}).get("title", ""), stem):
        raw = decode_name(raw) if raw is not stem else stem
        if not raw or raw.lower() in (c.get("name", "").lower(), stem.lower()) and raw is not stem:
            continue
        t = DETAIL_SUFFIX.sub("", raw) if raw is stem else raw          # don't stack _720p_28m24s twice
        if raw is not stem and WATERMARK.search(t):
            continue                                        # 'PornRips.to - HEVC x265 Porn Downloads'
        if not SCENE_RELEASE.match(t.strip()):
            t = re.sub(r"(?i)\b[\w-]+\.(?:com|net|org|to|cc|xxx|tv|me)\b", " ", t)   # site addresses
        t = re.sub(r"(?i)(?<=[a-z])\d{3,4}p(?=\b|[._ -])", " ", t)                  # '3way1080p'
        t = _deslug(t) if not SCENE_RELEASE.match(t.strip()) else t
        t = SITE_JUNK.sub("", t)
        t = re.sub(r"(?i)\b(?:\d{3,4}p|uhd|full ?hd|4k|2k)\b", " ", t)
        t = re.sub(r"\s{2,}", " ", t).strip(" -–—:|.,_")
        if raw is not stem and WATERMARK.search(t):
            continue                                        # 'PornRips.to - HEVC x265 Porn Downloads'
        t = strip_title_junk(t)
        t = re.sub(r'[/:\\\x00-\x1f]', "-", t)
        if NOT_A_TITLE.match(t) and raw is not stem:
            continue                                        # a site's filler title like 'Hqcollect'
        if NOT_A_TITLE.match(t) and raw is stem:
            return re.sub(r"\s+", "_", t) if " " in t else t     # IMG_4432 stays IMG_4432
        if len(re.sub(r"[^A-Za-z0-9]", "", t)) >= 2:
            if t == t.lower():
                t = " ".join(w[:1].upper() + w[1:] for w in t.split())
            return t[:150]
    return ""


def clip_performer(c: dict) -> str:
    """The performer for a clip: from its metadata or download info, else its folder's name."""
    for who in list((c.get("source") or {}).get("cast") or []) + meta_performers(c):
        if who:
            return who
    return folder_hint(c)


def titled_with_performer(c: dict) -> str:
    """The clip's title with the performer always first: 'Performer - rest of the title'.
    If the title already names them somewhere else, that mention is moved to the front."""
    title = clip_title(c)
    who = clip_performer(c)
    if not who:
        return title or decode_name(os.path.splitext(c.get("name", ""))[0])
    if NOT_A_TITLE.match(title) or NOT_A_TITLE.match(title.replace("_", " ")):
        title = ""                                      # 'IMG_4432', 'Hqcollect' say nothing - name alone
    def norm(t):
        return re.sub(r"[^0-9a-z]+", "", t.lower())
    if title and norm(title).startswith(norm(who)):
        return title                                    # already first
    parts = [re.escape(w) for w in who.split()]
    rest = re.sub(r"(?i)\b" + r"[\s._-]*".join(parts) + r"\b", " ", title)
    rest = re.sub(r"\s*(?:,\s*){2,}", ", ", rest)
    rest = re.sub(r"\s*[-–—]\s*(?:,|&|and)\s*", " - ", rest)      # 'Title - , Other' -> 'Title - Other'
    rest = re.sub(r"\s*(?:,|&)\s*[-–—]\s*", " - ", rest)
    rest = re.sub(r"\s{2,}", " ", rest).strip(" -–—:,&|")
    rest = re.sub(r"(?i)^(?:with|and|feat\.?|ft\.?|starring|in)\s+", "", rest)
    return f"{who} - {rest}" if rest else who


def details_name(c: dict) -> str:
    """'Performer - Title_720p_28m.mp4' (performer only added when the title doesn't name them)"""
    ext = os.path.splitext(c["name"])[1].lower()
    parts = [titled_with_performer(c), quality_label(c.get("width", 0), c.get("height", 0)) if c.get("has_video") else "",
             length_label(c.get("duration", 0))]
    return "_".join(p for p in parts if p) + ext


def plan_details_rename(clips: list[dict]) -> list[tuple[str, str]]:
    """Rename each file in its own folder: movies Title_Year_Quality, clips
    Performer - Title_Quality_Minutes. Never overwrites."""
    plan, taken = [], set()
    for c in clips:
        if os.path.splitext(c["name"])[1].lower() in (".webp", ".gif", ".apng") and (c.get("duration") or 0) < 1:
            continue                                    # a still picture, not a clip
        folder = os.path.dirname(c["path"])
        new = tv_name(c) if is_tv(c) else movie_name(c) if is_movie(c) else details_name(c)
        stem, ext = os.path.splitext(new)
        to, k = os.path.join(folder, new), 2
        while (to in taken or os.path.exists(to)) and os.path.abspath(to) != os.path.abspath(c["path"]):
            to = os.path.join(folder, f"{stem} ({k}){ext}")
            k += 1
        if os.path.abspath(to) != os.path.abspath(c["path"]):
            taken.add(to)
            plan.append((c["path"], to))
    return plan


MOVIE_JUNK = re.compile(
    r"(?i)^(?:\d{3,4}p|2160|1080|720|480|4k|2k|uhd|hdr|hdr10|dv|dolby|vision|bluray|blu-ray|brrip|bdrip|"
    r"web-?dl|webrip|web|hdtv|dvdrip|dvd|hdrip|remux|x264|x265|h264|h265|hevc|avc|aac\d?(?:\.\d)?|ac3|dts|"
    r"ddp?\d?(?:\.\d)?|atmos|truehd|5\.1|7\.1|2\.0|10bit|8bit|proper|repack|extended|unrated|"
    r"remastered|imax|internal|limited|multi|subs?|yts.*|yify|rarbg|evo|ion10|psa|galaxyrg|tgx)$")
YEAR = re.compile(r"^\(?((?:19|20)\d{2})\)?$")


def parse_movie_name(name: str) -> dict:
    """'Shang-Chi.And.The.Legend.Of.The.Ten.Rings.2021.1080p.BluRay.x264.AAC5.1-[YTS.MX].mkv'
    -> {'title': 'Shang-Chi And The Legend Of The Ten Rings', 'year': '2021', 'quality': '1080'}"""
    stem = decode_name(os.path.splitext(name)[0])
    already = re.fullmatch(r"(.+?)_((?:19|20)\d{2})_(\d{3,4})(?: \(\d+\))?", stem)
    if already:                                          # one of our own names already
        return {"title": already.group(1), "year": already.group(2), "quality": already.group(3)}
    qm = re.search(r"(?i)(?<![0-9])(\d{3,4})p(?![a-z0-9])", stem) or \
        re.search(r"(?<![0-9.])(2160|1080|720|480)(?![0-9])", stem)
    quality = qm.group(1) if qm else ""
    s = re.sub(r"\[[^\]]*\]", " ", stem)                 # [YTS.MX], [1080p], [WEBRip] ...
    s = re.sub(r"(?<!\d)(\d)\.(\d)(?!\d)", lambda m: m.group(1) + "\x00" + m.group(2), s)  # keep 5.1
    s = re.sub(r"[._]", " ", s).replace("\x00", ".")       # every other dot is a space
    s = re.sub(r"-(?=\s*$)", " ", s)
    toks = s.split()
    # the title ends at the first piece of release info
    cut = len(toks)
    for i, t in enumerate(toks):
        if MOVIE_JUNK.match(t.strip("()-[]")) and i > 0:
            cut = i
            break
    head = toks[:cut]
    year = ""
    for i in range(len(head) - 1, 0, -1):               # the last year before the release info
        m = YEAR.match(head[i])
        if m and 1900 <= int(m.group(1)) <= time.localtime().tm_year + 1:
            year = m.group(1)
            head = head[:i]
            break
    title = " ".join(head).strip(" -–—:")
    title = re.sub(r"\s*-\s*$", "", title)
    if title and title == title.lower():
        title = " ".join(w[:1].upper() + w[1:] for w in title.split())
    return {"title": title, "year": year, "quality": quality}


def movie_name(c: dict) -> str:
    """'Title_Year_Quality.ext' - the year comes from the name, else the file's date tag;
    the quality from the name, else the picture size."""
    ext = os.path.splitext(c["name"])[1].lower()
    p = parse_movie_name(c["name"])
    title = re.sub(r'[/:\\\x00-\x1f]', "-", p["title"] or clip_title(c))
    year = p["year"]
    if not year:
        m = re.match(r"((?:19|20)\d{2})", str((c.get("tags") or {}).get("date") or ""))
        year = m.group(1) if m else ""
    q = p["quality"]
    if not q and c.get("has_video"):
        q = {"4K": "2160", "2K": "1440", "8K": "4320"}.get(quality_label(c.get("width", 0), c.get("height", 0)),
                                                           quality_label(c.get("width", 0), c.get("height", 0)).rstrip("p"))
    return "_".join(x for x in (title, year, q) if x) + ext


TV_EP = re.compile(r"(?i)(?<![a-z0-9])(?:s(\d{1,2})[ ._-]?e(\d{1,3})(?:[ ._-]?e?\d{1,3})*|(\d{1,2})x(\d{2,3}))(?![0-9])")
OUR_TV = re.compile(r"(.+?)_S(\d{2,})[._]E(\d{2,})_(\d{3,4}p|\dK)(?: \(\d+\))?")   # S01.E01 (or older S01_E01)


def parse_tv_name(name: str) -> dict | None:
    """'Killing.Eve.S01E01.1080p.BluRay.x264-YELLOWBiRD.mkv'
    -> {'title': 'Killing Eve', 'season': 1, 'episode': 1, 'quality': '1080p'}  (None if not an episode)"""
    stem = decode_name(os.path.splitext(name)[0])
    own = OUR_TV.fullmatch(stem)
    if own:
        return {"title": own.group(1), "season": int(own.group(2)), "episode": int(own.group(3)),
                "quality": own.group(4)}
    m = TV_EP.search(stem)
    if not m:
        return None
    season = int(m.group(1) or m.group(3))
    episode = int(m.group(2) or m.group(4))
    qm = re.search(r"(?i)(?<![0-9])(\d{3,4})p(?![a-z0-9])", stem)
    head = stem[:m.start()]
    head = re.sub(r"\[[^\]]*\]", " ", head)
    head = re.sub(r"[._]", " ", head)
    head = re.sub(r"\s+", " ", head).strip(" -–—:")
    if head and head == head.lower():
        head = " ".join(w[:1].upper() + w[1:] for w in head.split())
    return {"title": head, "season": season, "episode": episode,
            "quality": (qm.group(1) + "p") if qm else ""}


def tv_name(c: dict) -> str:
    """'Title_S01.E01_1080p.ext' - the resolution from the name, else the picture size."""
    ext = os.path.splitext(c["name"])[1].lower()
    p = parse_tv_name(c["name"]) or {}
    title = re.sub(r'[/:\\\x00-\x1f]', "-", p.get("title") or clip_title(c))
    q = p.get("quality") or ""
    if not q and c.get("has_video"):
        lab = quality_label(c.get("width", 0), c.get("height", 0))
        q = {"4K": "2160p", "2K": "1440p", "8K": "4320p"}.get(lab, lab)
    ep = f"S{p.get('season', 0):02d}.E{p.get('episode', 0):02d}"
    return "_".join(x for x in (title, ep, q) if x) + ext


def is_tv(c: dict) -> bool:
    p = parse_tv_name(c.get("name", ""))
    return bool(p and p["title"])


def is_movie(c: dict) -> bool:
    """A movie's file name has a release year plus release info (1080p, BluRay, x264, [YTS] ...),
    or is already one of our Title_Year_Quality names. Everything else is treated as a clip."""
    name = c.get("name", "")
    stem = decode_name(os.path.splitext(name)[0])
    if re.fullmatch(r"(.+?)_((?:19|20)\d{2})_(\d{3,4})(?: \(\d+\))?", stem):
        return True
    p = parse_movie_name(name)
    if not p["year"]:
        return False
    toks = re.split(r"[\s._\[\]()-]+", stem)
    junk = sum(1 for t in toks if t and MOVIE_JUNK.match(t) and not re.fullmatch(r"\d{3,4}", t))
    return junk >= 1 or bool(re.search(r"(?i)\b(?:19|20)\d{2}\b.*\b\d{3,4}p\b", stem))


def plan_movie_rename(clips: list[dict]) -> list[tuple[str, str]]:
    plan, taken = [], set()
    for c in clips:
        folder = os.path.dirname(c["path"])
        new = movie_name(c)
        stem, ext = os.path.splitext(new)
        to, k = os.path.join(folder, new), 2
        while (to in taken or os.path.exists(to)) and os.path.abspath(to) != os.path.abspath(c["path"]):
            to = os.path.join(folder, f"{stem} ({k}){ext}")
            k += 1
        if os.path.abspath(to) != os.path.abspath(c["path"]):
            taken.add(to)
            plan.append((c["path"], to))
    return plan


def find_helper(ffmpeg: str | None) -> str | None:
    here = [os.path.dirname(ffmpeg)] if ffmpeg else []
    if getattr(sys, "_MEIPASS", None):
        here.append(sys._MEIPASS)
    here.append(os.path.dirname(os.path.abspath(__file__)))
    from media_kit.core.paths import REPO_ROOT
    here.append(REPO_ROOT)
    for d in here:
        p = os.path.join(d, "clip_vision")
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def describe(c: dict) -> str:
    """Everything known about a clip, as readable text."""
    L = []
    src = c.get("source") or {}
    L.append(f"WHAT'S IN IT:  {c.get('category', '')}")
    tags = tag_list(c, 14)
    if tags:
        L.append("Tags:  " + ", ".join(tags))
    if c.get("has_video") and c.get("looked"):
        ppl = max(c.get("people", 0), c.get("faces", 0))
        L.append(f"People:  {ppl or 'none seen'}" + (f"   (faces: {c['faces']})" if c.get("faces") else ""))
    if c.get("animals"):
        L.append("Animals:  " + ", ".join(c["animals"]))
    snd = c.get("sounds") or {}
    if snd:
        L.append("Sounds:  " + ", ".join(f"{pretty_label(k)} {int(v * 100)}%"
                                         for k, v in sorted(snd.items(), key=lambda kv: -kv[1])[:6]))
    if c.get("text"):
        L.append("Text on screen:  " + " | ".join(c["text"][:8]))
    if c.get("has_video") and not c.get("looked"):
        L.append("(Not looked inside - tick 'Look inside' and click Update clips to tag what's in it.)")
    mp = meta_performers(c)
    if mp:
        L.append("Performers in the file's info:  " + ", ".join(mp))
    L.append("")
    L.append("WHERE IT CAME FROM")
    if src.get("site"):
        L.append(f"Site:  {src['site']}" + (f"   ({src['how']})" if src.get("how") else ""))
    if src.get("uploader"):
        L.append(f"Uploader:  {src['uploader']}")
    if src.get("title"):
        L.append(f"Original title:  {src['title']}")
    if src.get("uploaded"):
        u = src["uploaded"]
        L.append(f"Uploaded:  {u[:4]}-{u[4:6]}-{u[6:]}" if len(u) == 8 else f"Uploaded:  {u}")
    if src.get("url"):
        L.append(f"Link:  {src['url']}")
    if not any(src.get(k) for k in ("site", "url", "uploader")):
        L.append("Unknown - it wasn't downloaded with this app and the file has no link in it.")
    L.append("")
    L.append("DETAILS")
    if c.get("has_video"):
        L.append(f"Picture:  {c['width']}×{c['height']}  ({c.get('res')}, {c.get('orient', '').lower()})"
                 + (f",  {c['fps']:g} fps" if c.get("fps") else ""))
    L.append(f"Length:  {human_len(c.get('duration', 0)) or 'unknown'}")
    codecs = " / ".join(x.upper() for x in (c.get("vcodec"), c.get("acodec")) if x)
    L.append(f"Format:  {c.get('container', '').upper()}  {codecs}".rstrip())
    if c.get("bitrate"):
        L.append(f"Bitrate:  {c['bitrate'] / 1e6:.1f} Mb/s")
    if c.get("has_audio"):
        ch = {1: "mono", 2: "stereo", 6: "5.1"}.get(c.get("channels", 0), f"{c.get('channels')} ch")
        lv = "" if c.get("loud") is None else f",  level {c['loud']:.0f} dB" + ("  (SILENT)" if c.get("silent") else "")
        L.append(f"Sound:  {ch}, {c.get('sample_rate', 0) // 1000} kHz{lv}")
    else:
        L.append("Sound:  none")
    L.append(f"File size:  {human_size(c.get('size', 0))}")
    L.append(f"File date:  {time.strftime('%b %-d, %Y %-I:%M %p', time.localtime(c.get('mtime', 0)))}")
    if c.get("created"):
        L.append(f"Recorded:  {c['created'][:19].replace('T', ' ')}")
    if c.get("dup"):
        L.append("")
        L.append(f"DUPLICATE  (group {c['dup']}):  "
                 + ("this is the best copy" if c.get("dup_keep") else "another copy is better quality"))
    L.append("")
    L.append(c["path"])
    return "\n".join(L)


# ================================================================ the tab
GRID_BG, TILE_BG, TILE_SEL = "#1c1c1e", "#2c2c2e", "#0a64d8"
TILE = (192, 108)          # starting size; resized so 5 fit across
PER_ROW = 5
DETAIL_W = 290
PREVIEW = (DETAIL_W, int(DETAIL_W * 9 / 16))


class SortTab:
    COLS = (("category", "What's in it", 130), ("tags", "Tags", 200), ("res", "Quality", 70),
            ("length", "Length", 60), ("orient", "Shape", 80), ("source", "Source", 110),
            ("sound", "Sound", 75), ("dup", "Duplicate", 90))

    def __init__(self, parent, ffmpeg, load_setting, save_setting, open_in_clips=None,
                 clips_folder=None, on_sorted=None):
        self.parent = parent
        self.ffmpeg = ffmpeg
        here = os.path.dirname(ffmpeg) if ffmpeg else ""
        fp = os.path.join(here, "ffprobe") if ffmpeg else ""
        self.ffprobe = fp if fp and os.path.exists(fp) else shutil.which("ffprobe")
        self.helper = find_helper(ffmpeg)
        self.load_setting, self.save_setting = load_setting, save_setting
        self.open_in_clips = open_in_clips
        self.clips_folder = clips_folder
        self.on_sorted = on_sorted
        self.items: dict[str, dict] = {}
        self.msgs: "queue.Queue[tuple]" = queue.Queue()
        self.gen = 0
        self.busy = False
        self.images = {}
        self.cache = _load_json(CACHE_PATH, {})
        self._build()
        self.parent.after(150, self._poll)

    # ---------- UI ----------
    def _build(self):
        f = self.parent
        self.tile_w = TILE[0]
        self.gpaths: dict[str, str] = {}
        self._make_placeholders()
        f.columnconfigure(0, weight=1)
        f.rowconfigure(2, weight=1)
        pad = {"padx": 10, "pady": 4}

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", **pad)
        ttk.Label(top, text="Folder:").pack(side="left")
        start = self.load_setting("sort_folder", None) or \
            (self.clips_folder() if self.clips_folder else clips_tab.DEFAULT_FOLDER)
        if not self.open_in_clips:
            start = ""                     # standalone app: every launch starts with a blank viewer
        self.folder_var = tk.StringVar(value=start)
        fe = ttk.Entry(top, textvariable=self.folder_var, width=30)
        fe.pack(side="left", padx=4, fill="x", expand=True)
        fe.bind("<Return>", lambda e: self.start())
        ttk.Button(top, text="Choose clips…", command=self._choose).pack(side="left")
        ttk.Button(top, text="Whole folder…", command=self._choose_folder).pack(side="left", padx=(4, 0))
        self.sub_var = tk.BooleanVar(value=self.load_setting("sort_subfolders", True))
        ttk.Checkbutton(top, text="Include subfolders", variable=self.sub_var,
                        command=lambda: self.save_setting("sort_subfolders", self.sub_var.get())
                        ).pack(side="left", padx=8)
        prog = ttk.Frame(f)
        prog.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 4))
        style = ttk.Style()
        style.configure("Go.TButton", font=("TkDefaultFont", 13, "bold"))
        self.go_btn = ttk.Button(prog, text="▶  Update clips", style="Go.TButton", command=self.update_clips)
        self.go_btn.pack(side="left")
        self.stop_btn = ttk.Button(prog, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(4, 4))
        if not self.open_in_clips:
            self.movie_btn = ttk.Button(prog, text="▶  Update movies", style="Go.TButton", command=self.update_movies)
            self.movie_btn.pack(side="left", padx=(0, 4))
            ttk.Button(prog, text="↶ Undo last rename", command=self._undo).pack(side="left", padx=(0, 8))
        self.look_var = tk.BooleanVar(value=self.load_setting("sort_look_inside", True))
        ttk.Checkbutton(prog, text="Look inside", variable=self.look_var,
                        command=lambda: self.save_setting("sort_look_inside", self.look_var.get())
                        ).pack(side="left", padx=(0, 8))
        self.bar = ttk.Progressbar(prog, mode="determinate", maximum=1)
        self.bar.pack(side="left", fill="x", expand=True)
        ttk.Label(prog, text="  Show:").pack(side="left")
        self.show_var = tk.StringVar(value="Everything")
        self.show_box = ttk.Combobox(prog, textvariable=self.show_var, state="readonly", width=22,
                                     values=["Everything"])
        self.show_box.pack(side="left", padx=4)
        self.show_box.bind("<<ComboboxSelected>>", lambda e: self._populate())
        ttk.Label(prog, text="Search:").pack(side="left", padx=(6, 2))
        self.search_var = tk.StringVar()
        ttk.Entry(prog, textvariable=self.search_var, width=16).pack(side="left")
        self.search_var.trace_add("write", lambda *a: self._populate())

        # thumbnails take all the room; a narrow details column sits on the right
        body = ttk.Frame(f)
        body.grid(row=2, column=0, sticky="nsew", **pad)
        body.columnconfigure(0, weight=1, minsize=400)
        body.columnconfigure(1, weight=0, minsize=DETAIL_W + 10)
        body.rowconfigure(0, weight=1)
        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky="nsew")
        right = ttk.Frame(body, width=DETAIL_W + 10)
        right.grid(row=0, column=1, sticky="ns")

        # toolbar: view switch + select all / none
        tb = ttk.Frame(left)
        tb.pack(fill="x", pady=(0, 4))
        ttk.Label(tb, text="View:").pack(side="left")
        self.view_var = tk.StringVar(value=self.load_setting("sort_view", "grid"))
        ttk.Radiobutton(tb, text="Thumbnails", variable=self.view_var, value="grid",
                        command=self._apply_view).pack(side="left", padx=(4, 0))
        ttk.Radiobutton(tb, text="List", variable=self.view_var, value="list",
                        command=self._apply_view).pack(side="left", padx=(4, 12))
        ttk.Button(tb, text="Select all", command=self._select_all).pack(side="left")
        ttk.Button(tb, text="Select none", command=lambda: self.tree.selection_set(())).pack(side="left", padx=4)
        self.count_var = tk.StringVar(value="")
        ttk.Label(tb, textvariable=self.count_var, foreground="#888").pack(side="left", padx=8)
        lc = ttk.Frame(left)
        lc.pack(fill="both", expand=True)
        self.lc = lc

        cols = tuple(c for c, _, _ in self.COLS)
        self.list_box = ttk.Frame(lc)
        self.tree = ttk.Treeview(self.list_box, columns=cols, show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="Clip", command=lambda: self._sort_by("name"))
        self.tree.column("#0", width=230, minwidth=120, stretch=True)
        for c, t, w in self.COLS:
            self.tree.heading(c, text=t, command=lambda c=c: self._sort_by(c))
            self.tree.column(c, width=w, minwidth=40, stretch=False)
        sb = ttk.Scrollbar(self.list_box, command=self.tree.yview)
        xsb = ttk.Scrollbar(self.list_box, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=xsb.set)
        self.list_box.columnconfigure(0, weight=1)
        self.list_box.rowconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        self.tree.tag_configure("dupx", foreground="#c0392b")
        self.tree.tag_configure("dupk", foreground="#1e8449")
        self.tree.bind("<<TreeviewSelect>>", lambda e: (self._paint_tiles(), self._show()))
        self.tree.bind("<Double-1>", lambda e: self._open_clips())
        self.sort_col, self.sort_rev = "name", False

        # thumbnail grid
        self.grid_box = tk.Frame(lc, background=GRID_BG)
        self.gcanvas = tk.Canvas(self.grid_box, background=GRID_BG, highlightthickness=0, borderwidth=0)
        gsb = ttk.Scrollbar(self.grid_box, command=self.gcanvas.yview)
        self.gcanvas.configure(yscrollcommand=gsb.set)
        gsb.pack(side="right", fill="y")
        self.gcanvas.pack(side="left", fill="both", expand=True)
        self.ginner = tk.Frame(self.gcanvas, background=GRID_BG)
        self.gcanvas.create_window(0, 0, window=self.ginner, anchor="nw")
        self.ginner.bind("<Configure>", lambda e: self.gcanvas.configure(scrollregion=self.gcanvas.bbox("all")))
        self.gcanvas.bind("<Configure>", lambda e: self._relayout_soon())
        for w in (self.gcanvas, self.ginner):
            w.bind("<MouseWheel>", self._grid_wheel)
            w.bind("<Button-1>", lambda e: self.tree.selection_set(()))
        self.tiles: dict[str, dict] = {}
        self.gimgs: dict[str, object] = {}
        self._cols = 0
        self._order: list[str] = []
        self._anchor = None
        self._apply_view()

        self.empty = ttk.Label(lc, text="Click Choose clips… (⌘A picks them all) or Whole folder…\nThey show up here right away.",
                               foreground="#888", justify="center")
        self.empty.place(relx=0.5, rely=0.4, anchor="center")
        self._then = None

        compact = not self.open_in_clips            # standalone app: info panel only, no picture
        self.preview = tk.Label(right, background="#1c1c1e", borderwidth=0)
        if not compact:
            self.preview.pack(anchor="nw", padx=(10, 0))
            if Image:
                self.images["preview"] = ImageTk.PhotoImage(clips_tab.placeholder(PREVIEW, False))
                self.preview.config(image=self.images["preview"])
            bb = ttk.Frame(right)
            bb.pack(fill="x", padx=(10, 0), pady=4)
            btns = (("Watch in Clips", self._open_clips), ("Show in Finder", self._reveal),
                    ("Open link", self._open_link), ("Folder in Clips", self._folder_in_clips))
            for n, (txt, cmd) in enumerate(btns):
                ttk.Button(bb, text=txt, command=cmd).grid(row=n // 2, column=n % 2, sticky="ew", padx=1, pady=1)
            bb.columnconfigure(0, weight=1)
            bb.columnconfigure(1, weight=1)
        if compact:                                  # packed first so the tall panel can't push it away
            ttk.Button(right, text="Show in Finder", command=self._reveal).pack(side="bottom", fill="x",
                                                                                padx=(10, 0), pady=(6, 0))
        tf = ttk.Frame(right)
        tf.pack(fill="both", expand=True, padx=(10, 0))
        self.info = tk.Text(tf, wrap="word", height=40 if compact else 12, width=34, borderwidth=0,
                            highlightthickness=0, font=("TkDefaultFont", 12), padx=8, pady=8)
        isb = ttk.Scrollbar(tf, command=self.info.yview)
        self.info.configure(yscrollcommand=isb.set)
        self.info.pack(side="left", fill="both", expand=True)
        isb.pack(side="right", fill="y")
        self._set_info("Click Choose clips… or Whole folder… to start.\n\nThen click ▶ Update clips: it reads "
                       "each file and shows the new names before anything changes - clips as "
                       "Performer - Title_720p_28m, movies as Title_2021_1080, TV as Title_S01.E01_1080p.\n\n"
                       "Everything happens on this Mac - nothing is uploaded." if not self.open_in_clips else
                       "Choose a folder and click Identify clips.\n\nThe app reads each clip's details, "
                       "works out where it came from, looks at a few frames and listens to the sound to "
                       "tag what's in it, and finds duplicates. Then sort them into folders below.\n\n"
                       "Everything happens on this Mac - nothing is uploaded.")

        # --- sorting controls ---
        srt = ttk.LabelFrame(f, text="Sort into folders")
        srt.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 4))
        ttk.Label(srt, text="Sort by:").grid(row=0, column=0, sticky="w", padx=(8, 2), pady=4)
        self.by1 = tk.StringVar(value=self.load_setting("sort_by1", "What's in it"))
        self.by2 = tk.StringVar(value=self.load_setting("sort_by2", NONE))
        ttk.Combobox(srt, textvariable=self.by1, values=SORT_CHOICES, state="readonly", width=18
                     ).grid(row=0, column=1, sticky="w")
        ttk.Label(srt, text="then by:").grid(row=0, column=2, padx=(8, 2))
        ttk.Combobox(srt, textvariable=self.by2, values=[NONE] + SORT_CHOICES, state="readonly", width=18
                     ).grid(row=0, column=3, sticky="w")
        self.which_var = tk.StringVar(value="all")
        ttk.Radiobutton(srt, text="All shown", variable=self.which_var, value="all").grid(row=0, column=4, padx=(14, 2))
        ttk.Radiobutton(srt, text="Selected only", variable=self.which_var, value="sel").grid(row=0, column=5)
        ttk.Label(srt, text="Put them in:").grid(row=1, column=0, sticky="w", padx=(8, 2), pady=4)
        self.dest_var = tk.StringVar(value=self.load_setting("sort_dest", ""))
        ttk.Entry(srt, textvariable=self.dest_var, width=26).grid(row=1, column=1, columnspan=3, sticky="ew")
        dbf = ttk.Frame(srt)
        dbf.grid(row=1, column=4, padx=(8, 2))
        ttk.Button(dbf, text="Choose…", command=self._choose_dest).pack(side="left")
        ttk.Button(dbf, text="New folder…", command=self._new_dest).pack(side="left", padx=(4, 0))
        self.copy_var = tk.BooleanVar(value=self.load_setting("sort_copy", False))
        ttk.Checkbutton(srt, text="Copy (keep originals)", variable=self.copy_var).grid(row=1, column=5)
        btns = ttk.Frame(srt)
        btns.grid(row=0, column=6, rowspan=2, padx=(16, 8), sticky="e")
        ttk.Button(btns, text="Preview & sort…", command=self._preview_sort).pack(fill="x")
        ttk.Button(btns, text="Undo last sort", command=self._undo).pack(fill="x", pady=(4, 0))
        dupf = ttk.Frame(srt)
        dupf.grid(row=2, column=0, columnspan=7, sticky="w", padx=8, pady=(2, 6))
        ttk.Label(dupf, text="Duplicates:").pack(side="left")
        ttk.Button(dupf, text="Select extra copies", command=self._select_extras).pack(side="left", padx=4)
        ttk.Button(dupf, text="Move extra copies to Trash…", command=self._trash_extras).pack(side="left")
        ttk.Label(dupf, text="  (keeps the best-quality copy of each)", foreground="#888").pack(side="left")
        namef = ttk.Frame(srt)
        namef.grid(row=3, column=0, columnspan=7, sticky="w", padx=8, pady=(0, 6))
        ttk.Label(namef, text="Name:").pack(side="left")
        ttk.Button(namef, text="Name selected clips…", command=self._name_selected).pack(side="left", padx=4)
        ttk.Button(namef, text="Find names in titles…", command=self._names_from_titles).pack(side="left")
        ttk.Button(namef, text="Identify music…", command=self._identify_music).pack(side="left", padx=4)
        ttk.Label(namef, text="  ▶ Update clips renames them  Performer - Title_720p_28m",
                  foreground="#888").pack(side="left")
        srt.columnconfigure(3, weight=1)

        if not self.open_in_clips:
            srt.grid_remove()          # standalone app: no sort/duplicate/naming buttons - Update clips does it
        self.status_var = tk.StringVar(value="" if self.helper else
                                       "Picture recognition helper not found - details, sources and "
                                       "duplicates still work.")
        ttk.Label(f, textvariable=self.status_var, foreground="#666").grid(row=4, column=0, sticky="w",
                                                                          padx=10, pady=(0, 6))

    def _set_info(self, text):
        self.info.config(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("1.0", text)
        self.info.config(state="disabled")

    def _choose(self):
        """Pick clips - every video and audio file is selectable (⌘A picks them all)."""
        exts = sorted(clips_tab.VIDEO_EXT | clips_tab.AUDIO_EXT)
        types = [("Video and audio clips", tuple("*" + e for e in exts)),
                 ("Video", tuple("*" + e for e in sorted(clips_tab.VIDEO_EXT))),
                 ("Audio", tuple("*" + e for e in sorted(clips_tab.AUDIO_EXT))),
                 ("All files", "*")]
        paths = filedialog.askopenfilenames(title="Choose clips (⌘A selects them all)",
                                            initialdir=self.folder_var.get() or clips_tab.DEFAULT_FOLDER,
                                            filetypes=types)
        paths = [p for p in (paths or ()) if os.path.splitext(p)[1].lower() in clips_tab.VIDEO_EXT
                 | clips_tab.AUDIO_EXT]
        if not paths:
            return
        folder = os.path.dirname(paths[0])
        self.folder_var.set(folder)
        self.save_setting("sort_folder", folder)
        self.start(paths=paths)

    def _choose_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get() or clips_tab.DEFAULT_FOLDER,
                                    title="Choose a folder of clips")
        if d:
            self.folder_var.set(d)
            self.save_setting("sort_folder", d)
            self.start()

    def _need_items(self, then) -> bool:
        """True if clips are identified. If not, identifies them and runs `then` afterwards."""
        if self.busy:
            self._then = then
            self.status_var.set("Still identifying - that will open when it finishes.")
            return False
        if self.items:
            return True
        self._then = then
        self.start()
        return False

    def _new_dest(self):
        """Make a new folder to sort into (inside the chosen place, or next to the clips)."""
        from tkinter import simpledialog
        base = self.dest_var.get().strip() or self.folder_var.get().strip() or clips_tab.DEFAULT_FOLDER
        while base and not os.path.isdir(base):
            base = os.path.dirname(base)
        name = simpledialog.askstring("New folder", f"Name for the new folder\n(it goes in {base}):",
                                      initialvalue="Sorted", parent=self.parent)
        if not name or not name.strip():
            return
        path = os.path.join(base, safe_folder_name(name.strip()))
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            messagebox.showerror("New folder", f"Couldn't make that folder:\n{e}")
            return
        self.dest_var.set(path)
        self.save_setting("sort_dest", path)
        self.status_var.set(f"Sorted clips will go in {path}")

    def _choose_dest(self):
        d = filedialog.askdirectory(initialdir=self.dest_var.get() or self.folder_var.get())
        if d:
            self.dest_var.set(d)
            self.save_setting("sort_dest", d)

    # ---------- identifying ----------
    def start(self, then=None, paths=None):
        if self.busy:
            self.stop()
        if then:
            self._then = then
        folder = self.folder_var.get()
        if not os.path.isdir(folder):
            messagebox.showerror("Update clips", "That folder doesn't exist.")
            return
        if not self.ffmpeg or not self.ffprobe:
            messagebox.showerror("Update clips", "ffmpeg is missing, so clips can't be read.")
            return
        self.save_setting("sort_folder", folder)
        self.gen += 1
        self.busy = True
        self.go_btn.config(state="disabled")
        self.stop_btn.config(state="normal")
        self.items = {}
        self._populate()
        self.empty.config(text="Identifying clips…")
        self.empty.place(relx=0.5, rely=0.4, anchor="center")
        self.status_var.set("Looking for clips…")
        threading.Thread(target=self._worker, args=(self.gen, folder, self.sub_var.get(),
                                                    self.look_var.get(), paths), daemon=True).start()

    def stop(self):
        self.gen += 1
        self.busy = False
        self.go_btn.config(state="normal")
        self.stop_btn.config(state="disabled")
        self.status_var.set("Stopped.")
        self._then = None

    @staticmethod
    def _iid(path):
        return "s" + hashlib.sha1(path.encode()).hexdigest()[:16]

    def _cache_key(self, path, st):
        return f"{path}|{st.st_size}|{int(st.st_mtime)}"

    def _worker(self, gen, folder, recursive, look, paths=None):
        found = files_to_clips(paths) if paths else clips_tab.scan_folder(folder, recursive)
        self.msgs.put(("count", gen, len(found)))
        self.msgs.put(("found", gen, found))

        def thumbs():
            for c in found:
                if gen != self.gen:
                    return
                if c.get("audio_only") or not Image:
                    continue
                t = clips_tab.make_thumbnail(self.ffmpeg, c["path"], c["mtime"], 0)
                if t:
                    self.msgs.put(("gthumb", gen, c["path"], t))
        threading.Thread(target=thumbs, daemon=True).start()
        sources = _load_json(SOURCES_PATH, {})
        jobs = queue.Queue()
        for c in found:
            jobs.put(c)
        done = [0]
        dlock = threading.Lock()

        def run():
            while gen == self.gen:
                try:
                    c = jobs.get_nowait()
                except queue.Empty:
                    return
                try:
                    st = os.stat(c["path"])
                    key = self._cache_key(c["path"], st)
                    hit = self.cache.get(key)
                    if hit and hit.get("v") == ENGINE_VERSION and (hit.get("looked") or not look
                                                                   or not hit.get("has_video")
                                                                   or not self.helper):
                        info = dict(hit)
                        info["source"] = find_source(c["path"], info.get("tags", {}), sources)
                    else:
                        info = identify(self.ffmpeg, self.ffprobe, self.helper, c["path"], sources, look)
                        with dlock:
                            self.cache[key] = info
                    if gen == self.gen:
                        self.msgs.put(("item", gen, info))
                except Exception as e:  # noqa: BLE001
                    self.msgs.put(("log", gen, f"Couldn't read {c['name']}: {e}"))
                with dlock:
                    done[0] += 1
                    self.msgs.put(("progress", gen, done[0], len(found)))

        workers = [threading.Thread(target=run, daemon=True) for _ in range(min(3, os.cpu_count() or 2))]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        if gen != self.gen:
            return
        with dlock:
            # forget cache entries for files that are gone, then save
            live = {k: v for k, v in self.cache.items() if os.path.exists(k.split("|")[0])}
            self.cache = live
            try:
                _save_json(CACHE_PATH, live)
            except OSError:
                pass
        self.msgs.put(("finished", gen, len(found)))

    def _poll(self):
        changed = False
        try:
            for _ in range(200):
                m = self.msgs.get_nowait()
                kind = m[0]
                if kind == "thumb":
                    self._show_thumb(m[2], m[3])
                    continue
                if kind == "sortprog":
                    self.bar.config(maximum=m[3], value=m[2])
                    self.status_var.set(f"Sorting… {m[2]} of {m[3]}")
                    continue
                if kind == "sorted":
                    self._after_sort(*m[2:])
                    continue
                if m[1] != self.gen:
                    continue
                if kind == "count":
                    self.bar.config(maximum=max(1, m[2]), value=0)
                    self.status_var.set(f"Identifying {m[2]} clips…" if m[2] else "No clips in that folder.")
                elif kind == "found":
                    for c in m[2]:
                        iid = self._iid(c["path"])
                        self.items[iid] = dict(c, category="Identifying…", has_video=not c["audio_only"],
                                               source={}, pending=True)
                    self._populate()
                    self._select_all()
                    if not m[2]:
                        self.empty.config(text="No video or audio clips in that folder.")
                        self.empty.place(relx=0.5, rely=0.4, anchor="center")
                elif kind == "gthumb":
                    self._set_tile_image(self._iid(m[2]), m[3])
                elif kind == "item":
                    info = m[2]
                    iid = self._iid(info["path"])
                    self.items[iid] = info
                    if self.tree.exists(iid):
                        tag = ("dupk",) if info.get("dup_keep") else ("dupx",) if info.get("dup") else ()
                        self.tree.item(iid, values=self._values(info), tags=tag)
                        if iid in self.tiles:
                            self._tile_text(iid)
                        if iid in self.tree.selection()[:1]:
                            self._show()
                    else:
                        changed = True
                elif kind == "progress":
                    self.bar.config(value=m[2])
                    self.status_var.set(f"Identifying… {m[2]} of {m[3]}")
                elif kind == "log":
                    self.status_var.set(m[2])
                elif kind == "finished":
                    self.busy = False
                    self.go_btn.config(state="normal")
                    self.stop_btn.config(state="disabled")
                    groups = group_duplicates(list(self.items.values()))
                    changed = True
                    self._summary(groups)
                    if not self.items:
                        self.empty.config(text="No video or audio clips in that folder.")
                    then, self._then = self._then, None
                    if then and self.items:
                        self.parent.after(300, then)
        except queue.Empty:
            pass
        if changed:
            self._refresh_filters()
            self._populate()
        self.parent.after(200, self._poll)

    def _summary(self, groups):
        items = list(self.items.values())
        extra = sum(1 for c in items if c.get("dup") and not c.get("dup_keep"))
        waste = sum(c["size"] for c in items if c.get("dup") and not c.get("dup_keep"))
        cats = {}
        for c in items:
            cats[c.get("category")] = cats.get(c.get("category"), 0) + 1
        top = ", ".join(f"{k} {v}" for k, v in sorted(cats.items(), key=lambda kv: -kv[1])[:4])
        msg = f"{len(items)} clips identified  •  {top}"
        if groups:
            msg += f"  •  {groups} duplicate set{'s' if groups != 1 else ''} ({extra} extra, {human_size(waste)})"
        self.status_var.set(msg)

    # ---------- list ----------
    def _refresh_filters(self):
        vals = ["Everything"]
        if any(c.get("dup") for c in self.items.values()):
            vals += ["Duplicates only", "Extra copies only"]
        cats = sorted({c.get("category", "") for c in self.items.values()} - {""})
        vals += [f"What's in it: {x}" for x in cats]
        sites = sorted({(c.get("source") or {}).get("site", "") for c in self.items.values()} - {""})
        vals += [f"Source: {x}" for x in sites]
        res = sorted({c.get("res", "") for c in self.items.values()} - {""})
        vals += [f"Quality: {x}" for x in res]
        vals += ["Silent or no sound", "Has text on screen", "Has people", "Unknown source"]
        self.show_box.config(values=vals)
        if self.show_var.get() not in vals:
            self.show_var.set("Everything")

    def _passes(self, c) -> bool:
        s = self.show_var.get()
        src = c.get("source") or {}
        if s == "Duplicates only" and not c.get("dup"):
            return False
        if s == "Extra copies only" and not (c.get("dup") and not c.get("dup_keep")):
            return False
        if s.startswith("What's in it: ") and c.get("category") != s[14:]:
            return False
        if s.startswith("Source: ") and src.get("site") != s[8:]:
            return False
        if s.startswith("Quality: ") and c.get("res") != s[9:]:
            return False
        if s == "Silent or no sound" and sound_kind(c) not in ("Silent", "No sound"):
            return False
        if s == "Has text on screen" and not c.get("text"):
            return False
        if s == "Has people" and not max(c.get("people", 0), c.get("faces", 0)):
            return False
        if s == "Unknown source" and src.get("site"):
            return False
        q = self.search_var.get().strip().lower()
        if q:
            hay = " ".join([c["name"], c.get("category", ""), " ".join(c.get("labels", {})),
                            " ".join(c.get("animals", {})), " ".join(c.get("sounds", {})),
                            " ".join(c.get("text", [])), src.get("site", ""), src.get("uploader", ""),
                            src.get("title", ""), src.get("url", ""), c.get("res", "")]).lower()
            hay = hay.replace("_", " ")
            if not all(w in hay for w in q.split()):
                return False
        return True

    def _values(self, c):
        if c.get("pending"):
            return ("Identifying…", "", "", "", "", "", "", "")
        dup = ""
        if c.get("dup"):
            dup = f"#{c['dup']} " + ("best" if c.get("dup_keep") else "extra")
        return (c.get("category", ""), ", ".join(tag_list(c)), c.get("res", ""),
                human_len(c.get("duration", 0)), (c.get("orient") or "").replace(" (vertical)", ""),
                (c.get("source") or {}).get("site", ""), sound_kind(c), dup)

    def _sort_by(self, col):
        if col == self.sort_col:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_col, self.sort_rev = col, False
        self._populate()

    def _key(self, iid):
        c = self.items[iid]
        col = self.sort_col
        if col == "name":
            return c["name"].lower()
        if col == "length":
            return c.get("duration", 0)
        if col == "res":
            return c.get("height", 0) * c.get("width", 0)
        if col == "dup":
            return (c.get("dup") or 10 ** 6, not c.get("dup_keep"))
        vals = dict(zip((x for x, _, _ in self.COLS), self._values(c)))
        return str(vals.get(col, "")).lower()

    def _populate(self):
        sel = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        for iid in sorted(self.items, key=self._key, reverse=self.sort_rev):
            c = self.items[iid]
            if not self._passes(c):
                continue
            tag = ("dupk",) if c.get("dup_keep") else ("dupx",) if c.get("dup") else ()
            self.tree.insert("", "end", iid=iid, text=c["name"], values=self._values(c), tags=tag)
        keep = [i for i in sel if self.tree.exists(i)]
        if keep:
            self.tree.selection_set(keep)
        self._sync_grid(list(self.tree.get_children()))
        if self.tree.get_children():
            self.empty.place_forget()

    def _selected(self):
        return [self.items[i] for i in self.tree.selection() if i in self.items]

    def _shown(self):
        return [self.items[i] for i in self.tree.get_children() if i in self.items]

    def _show(self):
        sel = self._selected()
        if not sel:
            if self.items:
                self._set_info("No clips selected.\n\nClick a thumbnail to see everything known about it "
                               "(⌘-click or Shift-click to pick several), or click Select all.")
            return
        c = sel[0]
        n = len(sel)
        head = f"{n} clips selected - showing the first.\n\n" if n > 1 else ""
        self._set_info(head + (f"{c['name']}\n\nIdentifying…" if c.get("pending") else describe(c)))
        if not self.open_in_clips:
            return
        if Image and self.ffmpeg and c.get("has_video"):
            def load():
                t = clips_tab.make_thumbnail(self.ffmpeg, c["path"], c["mtime"], c.get("duration", 0))
                self.msgs.put(("thumb", self.gen, c["path"], t))
            threading.Thread(target=load, daemon=True).start()
        elif Image:
            self.images["preview"] = ImageTk.PhotoImage(clips_tab.placeholder(PREVIEW, True))
            self.preview.config(image=self.images["preview"])

    def _show_thumb(self, path, thumb):
        sel = self._selected()
        if not sel or sel[0]["path"] != path or not thumb:
            return
        try:
            img = Image.open(thumb).convert("RGB").resize(PREVIEW, Image.LANCZOS)
            self.images["preview"] = ImageTk.PhotoImage(img)
            self.preview.config(image=self.images["preview"])
        except Exception:  # noqa: BLE001
            pass

    # ---------- thumbnail grid ----------
    def _tile_size(self):
        return self.tile_w, int(self.tile_w * 9 / 16)

    def _make_placeholders(self):
        if Image:
            self.ph_tile = ImageTk.PhotoImage(clips_tab.placeholder(self._tile_size(), False))
            self.ph_tile_a = ImageTk.PhotoImage(clips_tab.placeholder(self._tile_size(), True))
        else:
            self.ph_tile = self.ph_tile_a = None

    def _apply_view(self):
        v = self.view_var.get()
        self.save_setting("sort_view", v)
        (self.list_box if v == "grid" else self.grid_box).pack_forget()
        (self.grid_box if v == "grid" else self.list_box).pack(fill="both", expand=True)
        if v == "grid":
            self._layout_tiles(force=True)

    def _grid_wheel(self, e):
        d = e.delta
        if abs(d) >= 120:
            d //= 120
        self.gcanvas.yview_scroll(-d, "units")
        return "break"

    def _tile_for(self, iid):
        t = self.tiles.get(iid)
        if t:
            return t
        fr = tk.Frame(self.ginner, background=TILE_BG, padx=4, pady=4)
        img = tk.Label(fr, background=TILE_BG, borderwidth=0)
        img.pack()
        name = tk.Label(fr, background=TILE_BG, foreground="#f2f2f7", font=("TkDefaultFont", 11),
                        wraplength=self.tile_w, justify="left", anchor="w", width=1)
        name.pack(fill="x")
        sub = tk.Label(fr, background=TILE_BG, foreground="#a0a0a8", font=("TkDefaultFont", 10),
                       anchor="w", width=1)
        sub.pack(fill="x")
        t = {"frame": fr, "img": img, "name": name, "sub": sub, "sel": None}
        for w in (fr, img, name, sub):
            w.bind("<Button-1>", lambda e, i=iid: self._tile_click(i, e))
            w.bind("<Double-Button-1>", lambda e, i=iid: (self.tree.selection_set((i,)), self._open_clips()))
            w.bind("<MouseWheel>", self._grid_wheel)
        self.tiles[iid] = t
        if self.ph_tile:
            audio = not self.items[iid].get("has_video", True)
            img.config(image=self.gimgs.get(iid) or (self.ph_tile_a if audio else self.ph_tile))
        return t

    def _tile_click(self, iid, e):
        if not self.tree.exists(iid):
            return "break"
        cmd = bool(e.state & 0x0008) or bool(e.state & 0x0004)       # ⌘ (or Ctrl)
        shift = bool(e.state & 0x0001)
        sel = list(self.tree.selection())
        if shift and self._anchor in self._order:
            a, b = sorted((self._order.index(self._anchor), self._order.index(iid)))
            self.tree.selection_set(self._order[a:b + 1])
        elif cmd:
            if iid in sel:
                self.tree.selection_remove(iid)
            else:
                self.tree.selection_add(iid)
            self._anchor = iid
        else:
            self.tree.selection_set((iid,))
            self._anchor = iid
        return "break"

    def _tile_text(self, iid):
        c = self.items[iid]
        t = self.tiles[iid]
        t["name"].config(text=c["name"] if len(c["name"]) <= 60 else c["name"][:57] + "…")
        bits = [human_len(c.get("duration", 0)), c.get("res", ""), c.get("category", "")]
        if c.get("dup"):
            bits.append("DUP best" if c.get("dup_keep") else "DUP extra")
        t["sub"].config(text="  •  ".join(b for b in bits if b),
                        foreground="#ff6b5e" if c.get("dup") and not c.get("dup_keep") else "#a0a0a8")

    def _paint_tiles(self):
        sel = set(self.tree.selection())
        for iid, t in self.tiles.items():
            on = iid in sel
            if t["sel"] == on:
                continue
            t["sel"] = on
            col = TILE_SEL if on else TILE_BG
            for w in ("frame", "img", "name", "sub"):
                t[w].config(background=col)
        n = len(self._order)
        self.count_var.set(f"{len(sel)} of {n} selected" if n else "")

    def _layout_tiles(self, force=False):
        if self.view_var.get() != "grid":
            return
        w = self.gcanvas.winfo_width()
        if w > 50:
            tw = max(100, (w - PER_ROW * 18) // PER_ROW)
            if abs(tw - self.tile_w) > 3:
                self.tile_w = tw
                self._resize_tiles()
                force = True
        cols = PER_ROW
        if cols == self._cols and not force:
            return
        self._cols = cols
        for n, iid in enumerate(self._order):
            t = self.tiles.get(iid)
            if t:
                t["frame"].grid(row=n // cols, column=n % cols, padx=4, pady=4, sticky="n")

    def _relayout_soon(self):
        if getattr(self, "_relayout_job", None):
            self.parent.after_cancel(self._relayout_job)
        self._relayout_job = self.parent.after(120, self._layout_tiles)

    def _resize_tiles(self):
        self._make_placeholders()
        for iid, t in self.tiles.items():
            t["name"].config(wraplength=self.tile_w)
            if self.gpaths.get(iid):
                self._set_tile_image(iid, self.gpaths[iid])
            elif self.ph_tile:
                audio = not self.items.get(iid, {}).get("has_video", True)
                t["img"].config(image=self.ph_tile_a if audio else self.ph_tile)

    def _sync_grid(self, order):
        """Show tiles for exactly these clips, in this order."""
        keep = set(order)
        for iid in list(self.tiles):
            if iid not in self.items:
                self.tiles.pop(iid)["frame"].destroy()
                self.gimgs.pop(iid, None)
                self.gpaths.pop(iid, None)
            elif iid not in keep:
                self.tiles[iid]["frame"].grid_forget()
        self._order = list(order)
        for iid in order:
            self._tile_for(iid)
            self._tile_text(iid)
        self._layout_tiles(force=True)
        self._paint_tiles()

    def _set_tile_image(self, iid, thumb):
        if not Image or iid not in self.items:
            return
        self.gpaths[iid] = thumb
        try:
            im = Image.open(thumb).convert("RGB").resize(self._tile_size(), Image.LANCZOS)
            self.gimgs[iid] = ImageTk.PhotoImage(im)
        except Exception:  # noqa: BLE001
            return
        t = self.tiles.get(iid)
        if t:
            t["img"].config(image=self.gimgs[iid])

    def _select_all(self):
        kids = self.tree.get_children()
        self.tree.selection_set(kids)

    # ---------- buttons ----------
    def _open_clips(self):
        sel = self._selected()
        if sel and self.open_in_clips:
            self.open_in_clips(sel[0]["path"])
        elif sel:
            subprocess.Popen(["open", sel[0]["path"]])        # the Mac's own player

    def _open_folder(self):
        sel = self._selected()
        folder = os.path.dirname(sel[0]["path"]) if sel else self.folder_var.get()
        if os.path.isdir(folder):
            subprocess.Popen(["open", folder])

    def _folder_in_clips(self):
        sel = self._selected()
        folder = os.path.dirname(sel[0]["path"]) if sel else (self.dest_var.get() or self.folder_var.get())
        if self.open_in_clips and os.path.isdir(folder):
            self.open_in_clips(folder)

    def _reveal(self):
        sel = self._selected()
        if sel:
            subprocess.Popen(["open", "-R", sel[0]["path"]])

    def _open_link(self):
        sel = self._selected()
        url = ((sel[0].get("source") or {}).get("url") if sel else "") or ""
        if url.startswith(("http://", "https://")):
            subprocess.Popen(["open", url])
        else:
            self.status_var.set("No link is known for that clip.")

    def _select_extras(self):
        if not self._need_items(self._select_extras):
            return
        ids = [i for i in self.tree.get_children()
               if self.items[i].get("dup") and not self.items[i].get("dup_keep")]
        if not ids:
            self.status_var.set("No extra copies found." if self.items else "Click Update clips first.")
            return
        self.tree.selection_set(ids)
        self.tree.see(ids[0])
        self.status_var.set(f"Selected {len(ids)} extra copies.")

    def _trash_extras(self):
        if not self._need_items(self._trash_extras):
            return
        extras = [c for c in self.items.values() if c.get("dup") and not c.get("dup_keep")]
        if not extras:
            messagebox.showinfo("Duplicates", "No extra copies found." if self.items else
                                "Click Update clips first.")
            return
        total = sum(c["size"] for c in extras)
        names = "\n".join("•  " + c["name"] for c in extras[:10]) + ("\n…" if len(extras) > 10 else "")
        if not messagebox.askyesno("Move extra copies to Trash",
                                   f"Move {len(extras)} extra cop{'ies' if len(extras) != 1 else 'y'} "
                                   f"({human_size(total)}) to the Trash?\n\nThe best-quality copy of each "
                                   f"video is kept.\n\n{names}\n\nYou can get them back from the Trash."):
            return
        failed = []
        for c in extras:
            p = c["path"].replace("\\", "\\\\").replace('"', '\\"')
            r = subprocess.run(["osascript", "-e", f'tell application "Finder" to delete POSIX file "{p}"'],
                               capture_output=True, text=True)
            if r.returncode != 0 and os.path.exists(c["path"]):
                failed.append(c["name"])
        for iid in [i for i, c in self.items.items() if not os.path.exists(c["path"])]:
            del self.items[iid]
        group_duplicates(list(self.items.values()))
        self._refresh_filters()
        self._populate()
        if failed:
            messagebox.showerror("Duplicates", "Couldn't move:\n" + "\n".join(failed[:10]))
        self.status_var.set(f"Moved {len(extras) - len(failed)} extra copies to the Trash "
                            f"({human_size(total)} freed once the Trash is emptied).")
        if self.on_sorted:
            self.on_sorted()

    def _preview_sort(self):
        if not self._need_items(self._preview_sort):
            return
        clips = self._selected() if self.which_var.get() == "sel" else self._shown()
        if not clips:
            messagebox.showinfo("Sort", "Click Update clips first." if not self.items else
                                "There are no clips to sort (check Show and Search).")
            return
        dest = self.dest_var.get().strip() or os.path.join(self.folder_var.get(), "Sorted")
        self.dest_var.set(dest)
        by1, by2 = self.by1.get(), self.by2.get()
        for k, v in (("sort_by1", by1), ("sort_by2", by2), ("sort_dest", dest), ("sort_copy", self.copy_var.get())):
            self.save_setting(k, v)
        plan = plan_sort(clips, dest, by1, by2)
        if not plan:
            messagebox.showinfo("Sort", "Everything is already in the right folder.")
            return
        copy = self.copy_var.get()
        win = tk.Toplevel(self.parent)
        win.title("Preview sort")
        win.geometry("760x480")
        ttk.Label(win, text=f"{'Copy' if copy else 'Move'} {len(plan)} clip{'s' if len(plan) != 1 else ''} "
                            f"into {dest}", font=("TkDefaultFont", 13, "bold")).pack(anchor="w", padx=10, pady=(10, 4))
        tv = ttk.Treeview(win, show="tree")
        tv.pack(fill="both", expand=True, padx=10)
        folders = {}
        for src, dst in plan:
            rel = os.path.relpath(os.path.dirname(dst), dest)
            folders.setdefault(rel, []).append(os.path.basename(dst))
        for rel in sorted(folders):
            node = tv.insert("", "end", text=f"📁 {rel}   ({len(folders[rel])})", open=len(folders) <= 6)
            for name in sorted(folders[rel]):
                tv.insert(node, "end", text=name)
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        note = ttk.Label(bar, text="Nothing is overwritten. You can Undo afterwards.", foreground="#666")
        note.pack(side="left")

        def go():
            for b in (ok, cancel):
                b.config(state="disabled")
            note.config(text="Working…")

            def work():
                done, failed = do_sort(plan, copy, lambda i, n: self.msgs.put(("sortprog", self.gen, i, n)),
                                       root=dest)
                self.msgs.put(("sorted", self.gen, done, failed, copy, dest))
            threading.Thread(target=work, daemon=True).start()
            win.after(300, win.destroy)
        cancel = ttk.Button(bar, text="Cancel", command=win.destroy)
        cancel.pack(side="right")
        ok = ttk.Button(bar, text="Copy now" if copy else "Move now", command=go)
        ok.pack(side="right", padx=6)
        win.transient(self.parent.winfo_toplevel())
        win.grab_set()

    def _name_selected(self):
        if self.busy:
            messagebox.showinfo("Name clips", "Wait for identifying to finish first.")
            return
        clips = self._selected()
        if not clips:
            messagebox.showinfo("Name clips", "Select one or more clips in the list first "
                                "(⌘-click or Shift-click to pick several).")
            return
        from tkinter import simpledialog
        guess = ""
        ups = {(c.get("source") or {}).get("uploader", "") for c in clips} - {""}
        if len(ups) == 1:
            guess = ups.pop()
        name = simpledialog.askstring("Name clips", f"Name for these {len(clips)} clip"
                                      f"{'s' if len(clips) != 1 else ''}:\n(used for the folder and "
                                      "the file names)", initialvalue=guess, parent=self.parent)
        if not name or not name.strip():
            return
        name = safe_folder_name(name.strip())
        parent = self.dest_var.get().strip() or os.path.join(self.folder_var.get(), "Sorted")
        self.dest_var.set(parent)
        self.save_setting("sort_dest", parent)
        self.save_setting("known_performers", sorted(set(self.load_setting("known_performers", []) or [])
                                                     | {name}, key=str.lower))
        plan = plan_naming(clips, parent, name)
        if not plan:
            messagebox.showinfo("Name clips", "Those clips already have those names.")
            return
        self._confirm_plan(f"Name {len(plan)} clip{'s' if len(plan) != 1 else ''} as {name}", plan, parent,
                           os.path.join(parent, name))

    def _confirm_plan(self, title, plan, root, dest_label, note=None, ok_text="Move & rename"):
        """Show old -> new names, then move them when the user agrees."""
        win = tk.Toplevel(self.parent)
        win.title("Preview")
        win.geometry("880x480")
        ttk.Label(win, text=title, font=("TkDefaultFont", 13, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
        ttk.Label(win, text=note or (f"Into {dest_label}.  Named  Performer_Scene_Date;  clips with no scene "
                                     "name become Performer_01_Date."), foreground="#666").pack(anchor="w", padx=10)
        tv = ttk.Treeview(win, columns=("new",), show="tree headings")
        tv.heading("#0", text="Now")
        tv.heading("new", text="New name")
        tv.column("#0", width=380)
        tv.column("new", width=440)
        tv.pack(fill="both", expand=True, padx=10, pady=6)
        for src, dst in plan:
            tv.insert("", "end", text=os.path.basename(src), values=(os.path.basename(dst),))
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Label(bar, text="Nothing is overwritten. You can Undo afterwards.", foreground="#666").pack(side="left")

        def go():
            def work():
                done, failed = do_sort(plan, False, lambda i, n: self.msgs.put(("sortprog", self.gen, i, n)),
                                       root=root)
                self.msgs.put(("sorted", self.gen, done, failed, False, dest_label))
            threading.Thread(target=work, daemon=True).start()
            win.destroy()
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(bar, text=ok_text, command=go).pack(side="right", padx=6)
        win.transient(self.parent.winfo_toplevel())
        win.grab_set()

    def update_clips(self):
        """The big button: read every clip's details, then offer to rename them
        Performer - Title_Quality_Minutes (a preview comes first; nothing changes until you agree)."""
        if self.busy:
            self._then = self._rename_details
            self.status_var.set("Still reading the clips - the rename preview opens when that's done.")
            return
        if self.items and not any(c.get("pending") for c in self.items.values()):
            self._rename_details()
        else:
            self.start(then=self._rename_details)

    def update_movies(self):
        """Read the chosen movies, then offer to rename them Title_Year_Quality."""
        if self.busy:
            self._then = self._rename_movies
            self.status_var.set("Still reading the files - the movie rename preview opens when that's done.")
            return
        if self.items and not any(c.get("pending") for c in self.items.values()):
            self._rename_movies()
        else:
            self.start(then=self._rename_movies)

    def _rename_movies(self):
        clips = [c for c in (self._selected() or self._shown()) if not c.get("pending")]
        if not clips:
            return
        plan = plan_movie_rename(clips)
        if not plan:
            messagebox.showinfo("Update movies", "Those movies already have those names.")
            return
        self._confirm_plan(f"Rename {len(plan)} movie{'s' if len(plan) != 1 else ''}", plan, None,
                           "the same folders",
                           note="Title, year and quality (e.g. Shang-Chi And The Legend Of The Ten Rings_2021_1080). "
                                "Release info like BluRay, x264, AAC5.1 and [YTS.MX] is dropped.  "
                                "They stay in the same folder.", ok_text="Rename")

    def _rename_details(self):
        """Rename the selected clips Title_Quality_Length, in their own folders."""
        if not self._need_items(self._rename_details):
            return
        clips = self._selected() or self._shown()
        clips = [c for c in clips if not c.get("pending")]
        if not clips:
            return
        plan = plan_details_rename(clips)
        if not plan:
            messagebox.showinfo("Rename from details", "Those clips already have those names.")
            return
        self._confirm_plan(f"Rename {len(plan)} clip{'s' if len(plan) != 1 else ''} from their details", plan,
                           None, "the same folders",
                           note="TV: Title_S01.E01_1080p.  Movies: Title_Year_Quality.  (Release info like "
                                "BluRay, x264, [YTS] dropped.)  "
                                "Clips: Performer - Title_Quality_Minutes (performer from the metadata, else the "
                                "folder's name).  They stay in the same folder.",
                           ok_text="Rename")

    def _names_from_titles(self):
        if not self._need_items(self._names_from_titles):
            return
        clips = self._selected() if self.which_var.get() == "sel" else self._shown()
        if not clips:
            messagebox.showinfo("Find names", "Click Update clips first.")
            return
        win = tk.Toplevel(self.parent)
        win.title("Find names in titles")
        win.geometry("820x680")
        ttk.Label(win, text="Find performer names in titles",
                  font=("TkDefaultFont", 13, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
        ttk.Label(win, text="Matched against each clip's file name, its original title and the uploader "
                            "the site gave. Nothing is moved until you click Move.",
                  foreground="#666").pack(anchor="w", padx=10)
        sug = ttk.Frame(win)
        sug.pack(fill="x", padx=10, pady=(6, 0))
        parent_guess = self.dest_var.get().strip() or os.path.join(self.folder_var.get(), "Sorted")
        known = sorted(set(self.load_setting("known_performers", []) or []) |
                       set(learn_known_performers([parent_guess, self.folder_var.get()])), key=str.lower)
        hits, _ = match_names(clips, known)
        known_found = [(n, len(hits[n])) for n in known if hits[n]]
        known_found.sort(key=lambda kv: -kv[1])
        have = {n.lower() for n, _ in known_found}
        found = known_found + [(n, k) for n, k in suggest_names(clips) if n.lower() not in have]
        nk = len(known_found)
        ttk.Label(sug, text=f"Names found ({len(found)}) - ★ = a performer you've already sorted "
                            f"({len(known)} known). Select the real ones, then Add:").pack(anchor="w")
        lb_frame = ttk.Frame(sug)
        lb_frame.pack(fill="x")
        lb = tk.Listbox(lb_frame, selectmode="extended", height=6, exportselection=False)
        lsb = ttk.Scrollbar(lb_frame, command=lb.yview)
        lb.configure(yscrollcommand=lsb.set)
        lb.pack(side="left", fill="x", expand=True)
        lsb.pack(side="left", fill="y")
        for i, (name, n) in enumerate(found):
            lb.insert("end", f"{'★ ' if i < nk else '   '}{name}   ({n} clip{'s' if n != 1 else ''})")
            if i < nk or n >= 2:
                lb.selection_set(i)

        def add_selected():
            have = {x.strip().lower() for x in re.split(r"[\n,;]+", box.get("1.0", "end")) if x.strip()}
            new = [found[i][0] for i in lb.curselection() if found[i][0].lower() not in have]
            if new:
                cur = box.get("1.0", "end").strip()
                box.delete("1.0", "end")
                box.insert("1.0", "\n".join(([cur] if cur else []) + new))
        sb_row = ttk.Frame(sug)
        sb_row.pack(fill="x", pady=(4, 0))
        ttk.Button(sb_row, text="Add selected names ↓", command=add_selected).pack(side="left")

        def learn():
            d = filedialog.askdirectory(title="Folder with clips you've already named by performer",
                                        initialdir=self.folder_var.get())
            if not d:
                return
            got = learn_known_performers([d])
            allk = sorted(set(self.load_setting("known_performers", []) or []) | set(got), key=str.lower)
            self.save_setting("known_performers", allk)
            win.destroy()
            self._names_from_titles()
            self.status_var.set(f"Learned {len(got)} performer names from {d} ({len(allk)} known in all).")
        ttk.Button(sb_row, text="Learn names from my sorted clips…", command=learn).pack(side="left", padx=6)
        if not found:
            ttk.Label(sug, text="No names are written in these clips' titles or file names - type them below.",
                      foreground="#a33").pack(anchor="w")
        ttk.Label(win, text="Names to use:").pack(anchor="w", padx=10, pady=(6, 0))
        box = tk.Text(win, height=4, wrap="word")
        box.pack(fill="x", padx=10, pady=(0, 6))
        box.insert("1.0", "\n".join(self.load_setting("sort_names", []) or []))
        if not box.get("1.0", "end").strip() and found:
            add_selected()
        tv = ttk.Treeview(win, show="tree")
        tv.pack(fill="both", expand=True, padx=10)
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        note = ttk.Label(bar, text="", foreground="#666")
        note.pack(side="left")
        state = {"plan": []}

        def names():
            raw = box.get("1.0", "end")
            seen, out = set(), []
            for n in re.split(r"[\n,;]+", raw):
                n = n.strip()
                if n and n.lower() not in seen:
                    seen.add(n.lower())
                    out.append(n)
            return out

        online_var = tk.BooleanVar(value=self.load_setting("fill_online", True))
        state["extra"] = {}                       # path -> what the online lookup found

        def augmented(c):
            x = state["extra"].get(c["path"])
            if not x:
                return c
            src = dict(c.get("source") or {})
            if x.get("title") and (not src.get("title") or src.get("video_id")):
                src["title"] = x["title"]
            if x.get("date") and not src.get("uploaded"):
                src["uploaded"] = x["date"].replace("-", "")
            if x.get("performers"):
                src["cast"] = list(dict.fromkeys(list(src.get("cast") or []) + x["performers"]))
            return dict(c, source=src)

        def render():
            ns = names()
            self.save_setting("sort_names", ns)
            tv.delete(*tv.get_children())
            parent = self.dest_var.get().strip() or os.path.join(self.folder_var.get(), "Sorted")
            use = [augmented(c) for c in clips]
            matches, left = match_names(use, ns)
            plan = []
            for n in ns:
                if not matches[n]:
                    tv.insert("", "end", text=f"{n}   (no clips found)")
                    continue
                p = plan_naming(matches[n], parent, n, others=[x for x in ns if x != n])
                plan += p
                node = tv.insert("", "end", text=f"📁 {safe_folder_name(n)}   ({len(p)})", open=True)
                for src, dst in p:
                    web = "   🌐" if src in state["extra"] else ""
                    tv.insert(node, "end", text=f"{os.path.basename(src)}   →   {os.path.basename(dst)}{web}")
            if left:
                node = tv.insert("", "end", text=f"Not matched - left where they are ({len(left)})")
                for c in left[:300]:
                    tv.insert(node, "end", text=c["name"])
            state["plan"], state["parent"], state["matches"], state["left"] = plan, parent, matches, left
            got = len(state["extra"])
            note.config(text=(f"{len(plan)} clips will move into {parent}" if plan else "No matches yet.")
                        + (f"   (🌐 = {got} filled in from Eporner)" if got else ""))
            ok.config(state="normal" if plan else "disabled")

        def find():
            render()
            self.save_setting("fill_online", online_var.get())
            if not online_var.get():
                return
            from media_kit.sorter import scene_lookup
            ns = names()
            known = list(dict.fromkeys(ns + (self.load_setting("known_performers", []) or [])))
            todo = []
            for n, cl in state["matches"].items():
                for c in cl:
                    if c["path"] in state["extra"]:
                        continue
                    if not scene_name(c, n, [x for x in ns if x != n]) or not date_made(c):
                        todo.append((c, n))
            todo += [(c, "") for c in state["left"] if c["path"] not in state["extra"]]
            if not todo:
                return
            ok.config(state="disabled")
            q = queue.Queue()

            def work():
                for i, (c, who) in enumerate(todo):
                    title = scene_name(c, who) or _deslug(os.path.splitext(c["name"])[0])
                    if NOT_A_TITLE.match(title or "x") and not (c.get("source") or {}).get("video_id"):
                        q.put((i, c, None))
                        continue
                    try:
                        vid = (c.get("source") or {}).get("video_id", "") \
                            if (c.get("source") or {}).get("site") == "Eporner" else ""
                        q.put((i, c, scene_lookup.lookup(title, c.get("duration", 0), who, known, vid)))
                    except Exception:  # noqa: BLE001
                        q.put((i, c, None))
                q.put(None)

            def pump():
                if not win.winfo_exists():
                    return
                try:
                    while True:
                        m = q.get_nowait()
                        if m is None:
                            render()
                            return
                        i, c, hit = m
                        if hit:
                            state["extra"][c["path"]] = hit
                        note.config(text=f"Looking up missing details on Eporner… {i + 1} of {len(todo)}")
                except queue.Empty:
                    pass
                win.after(200, pump)
            threading.Thread(target=work, daemon=True).start()
            pump()

        def go():
            plan, parent = state["plan"], state["parent"]
            used = {os.path.basename(os.path.dirname(d)) for _, d in plan}
            self.save_setting("known_performers", sorted(set(self.load_setting("known_performers", []) or [])
                                                         | used, key=str.lower))
            self.dest_var.set(parent)
            self.save_setting("sort_dest", parent)

            def work():
                done, failed = do_sort(plan, False, lambda i, n: self.msgs.put(("sortprog", self.gen, i, n)),
                                       root=parent)
                self.msgs.put(("sorted", self.gen, done, failed, False, parent))
            threading.Thread(target=work, daemon=True).start()
            win.destroy()
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right")
        ok = ttk.Button(bar, text="Move now", command=go, state="disabled")
        ok.pack(side="right", padx=6)
        ttk.Button(bar, text="Find matches", command=find).pack(side="right")
        ttk.Checkbutton(bar, text="Fill missing scene/date from Eporner", variable=online_var).pack(side="right", padx=8)
        win.transient(self.parent.winfo_toplevel())
        win.grab_set()
        box.focus_set()

    def _identify_music(self):
        if not self._need_items(self._identify_music):
            return
        clips = self._selected() if self.which_var.get() == "sel" else self._shown()
        clips = [c for c in clips if c.get("has_audio")]
        if not clips:
            messagebox.showinfo("Identify music", "Click Update clips first - only clips with sound "
                                "are used." if not self.items else "None of these clips have sound.")
            return
        from media_kit.sorter import music
        win = tk.Toplevel(self.parent)
        win.title("Identify music")
        win.geometry("900x560")
        ttk.Label(win, text=f"Band, song and year for {len(clips)} clip{'s' if len(clips) != 1 else ''}",
                  font=("TkDefaultFont", 13, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
        ttk.Label(win, text="Uses what the site said, the file's tags and its title, then looks up the "
                            "release year on MusicBrainz. With an AcoustID key it also recognises songs "
                            "by their sound.", foreground="#666", wraplength=860, justify="left"
                  ).pack(anchor="w", padx=10)
        opts = ttk.Frame(win)
        opts.pack(fill="x", padx=10, pady=6)
        ttk.Label(opts, text="AcoustID key (optional):").pack(side="left")
        key_var = tk.StringVar(value=self.load_setting("acoustid_key", ""))
        ttk.Entry(opts, textvariable=key_var, width=16).pack(side="left", padx=4)
        ttk.Button(opts, text="Get a free key", command=lambda: subprocess.Popen(
            ["open", "https://acoustid.org/new-application"])).pack(side="left")
        band_var = tk.BooleanVar(value=self.load_setting("music_band_folders", True))
        ttk.Checkbutton(opts, text="Put each band in its own folder", variable=band_var).pack(side="left", padx=12)
        cols = ("new", "how")
        tv = ttk.Treeview(win, columns=cols, show="tree headings", selectmode="extended")
        tv.heading("#0", text="Now")
        tv.heading("new", text="New name")
        tv.heading("how", text="Found")
        tv.column("#0", width=280)
        tv.column("new", width=360)
        tv.column("how", width=200)
        tv.pack(fill="both", expand=True, padx=10)
        tv.tag_configure("miss", foreground="#999")
        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=10, pady=10)
        note = ttk.Label(bar, text="Click Look up to start. Nothing is renamed until you click Rename.",
                         foreground="#666")
        note.pack(side="left")
        state = {"found": {}, "gen": 0}
        helper_fp = music.find_fpcalc(self.ffmpeg)

        def lookup():
            key = key_var.get().strip()
            self.save_setting("acoustid_key", key)
            state["gen"] += 1
            gen = state["gen"]
            state["found"] = {}
            tv.delete(*tv.get_children())
            for n, c in enumerate(clips):
                tv.insert("", "end", iid=f"m{n}", text=c["name"], values=("…", ""))
            look_btn.config(state="disabled")
            ren_btn.config(state="disabled")
            q = queue.Queue()

            def work():
                for n, c in enumerate(clips):
                    if gen != state["gen"]:
                        return
                    try:
                        info = music.identify_music(c, self.ffmpeg, key, helper_fp)
                    except Exception as e:  # noqa: BLE001
                        info = {"artist": "", "title": "", "year": "", "how": f"error: {e}"}
                    q.put((n, info))
                q.put(None)

            def pump():
                if gen != state["gen"]:
                    return
                try:
                    while True:
                        m = q.get_nowait()
                        if m is None:
                            look_btn.config(state="normal")
                            ok = len(state["found"])
                            note.config(text=f"Found {ok} of {len(clips)}. Uncheck any you don't want by "
                                             "selecting them and pressing Delete.")
                            ren_btn.config(state="normal" if ok else "disabled")
                            return
                        n, info = m
                        c = clips[n]
                        if info.get("artist") and info.get("title"):
                            new = music.music_name(info, os.path.splitext(c["name"])[1].lower())
                            state["found"][f"m{n}"] = (c, info, new)
                            tv.item(f"m{n}", values=(new, info.get("how", "")))
                        else:
                            tv.item(f"m{n}", values=("(not found - left as is)", info.get("error", "")),
                                    tags=("miss",))
                        note.config(text=f"Looking up… {n + 1} of {len(clips)}")
                except queue.Empty:
                    pass
                win.after(150, pump)
            threading.Thread(target=work, daemon=True).start()
            pump()

        def drop(event=None):
            for iid in tv.selection():
                state["found"].pop(iid, None)
                tv.item(iid, values=("(skipped)", ""), tags=("miss",))

        def rename():
            self.save_setting("music_band_folders", band_var.get())
            base = self.dest_var.get().strip() or os.path.join(self.folder_var.get(), "Sorted")
            plan, taken = [], set()
            for iid, (c, info, new) in state["found"].items():
                if band_var.get():
                    folder = os.path.join(base, safe_folder_name(info["artist"]))
                else:
                    folder = os.path.dirname(c["path"])
                stem, ext = os.path.splitext(new)
                to, k = os.path.join(folder, new), 2
                while (to in taken or os.path.exists(to)) and os.path.abspath(to) != os.path.abspath(c["path"]):
                    to = os.path.join(folder, f"{stem} ({k}){ext}")
                    k += 1
                if os.path.abspath(to) != os.path.abspath(c["path"]):
                    taken.add(to)
                    plan.append((c["path"], to))
            if not plan:
                win.destroy()
                return
            if band_var.get():
                self.dest_var.set(base)
                self.save_setting("sort_dest", base)
            root = base if band_var.get() else None
            state["gen"] += 1

            def work():
                done, failed = do_sort(plan, False, lambda i, n: self.msgs.put(("sortprog", self.gen, i, n)),
                                       root=root)
                self.msgs.put(("sorted", self.gen, done, failed, False,
                               base if band_var.get() else "the same folders"))
            threading.Thread(target=work, daemon=True).start()
            win.destroy()

        tv.bind("<Delete>", drop)
        tv.bind("<BackSpace>", drop)
        ttk.Button(bar, text="Cancel", command=lambda: (state.update(gen=state["gen"] + 1), win.destroy())
                   ).pack(side="right")
        ren_btn = ttk.Button(bar, text="Rename", command=rename, state="disabled")
        ren_btn.pack(side="right", padx=6)
        look_btn = ttk.Button(bar, text="Look up", command=lookup)
        look_btn.pack(side="right")
        win.transient(self.parent.winfo_toplevel())

    def _after_sort(self, done, failed, copy, dest):
        if not copy:
            moved = dict(done)
            for iid, c in list(self.items.items()):
                if c["path"] in moved:
                    c["path"] = moved[c["path"]]
                    c["name"] = os.path.basename(c["path"])
            self._populate()
        if dest == "the same folders":
            msg = f"Renamed {len(done)} clip{'s' if len(done) != 1 else ''}."
        else:
            msg = f"{'Copied' if copy else 'Moved'} {len(done)} clip{'s' if len(done) != 1 else ''} into {dest}."
        self.status_var.set(msg + (f"  {len(failed)} couldn't be {'copied' if copy else 'moved'}." if failed else ""))
        if failed:
            messagebox.showerror("Sort", "These couldn't be sorted:\n" +
                                 "\n".join(f"{os.path.basename(s)}: {e}" for s, e in failed[:10]))
        if self.on_sorted:
            self.on_sorted()
        if done and not copy and len({os.path.dirname(d) for _, d in done}) == 1 and self.open_in_clips \
                and messagebox.askyesno("Sorted", msg + "\n\nView that folder in the Clips tab now?"):
            self.open_in_clips(os.path.dirname(done[0][1]))

    def _undo(self):
        data = _load_json(UNDO_PATH, None)
        if not data or not data.get("moves"):
            messagebox.showinfo("Undo last sort", "There's no sort to undo.")
            return
        n = len(data["moves"])
        what = "delete the copies it made" if data.get("copy") else "give the clips back their old names and places"
        if not messagebox.askyesno("Undo", f"Undo the last change to {n} clip{'s' if n != 1 else ''}?"
                                           f"\n\nThis will {what}."):
            return
        done, failed = undo_last_sort()
        if failed:
            messagebox.showerror("Undo last sort", "Some couldn't be undone:\n" + "\n".join(failed[:10]))
        if not self.open_in_clips and done:
            self.start()                       # reload the clips with their old names
        self.status_var.set(f"Put back the old names for {done} clip{'s' if done != 1 else ''}.")
        if self.on_sorted:
            self.on_sorted()




# ---------------------------------------------------------------- self-test
def selftest(ffmpeg: str) -> int:
    """Used by the build: makes a few test clips and checks every part. Returns 0 if OK."""
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
    if not os.path.exists(ffprobe):
        ffprobe = shutil.which("ffprobe") or ffprobe
    helper = find_helper(ffmpeg)
    t = tempfile.mkdtemp()
    a = os.path.join(t, "clip a.mp4")
    run = lambda *x: subprocess.run([ffmpeg, "-y", "-loglevel", "error", *x], check=True)  # noqa: E731
    run("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-f", "lavfi", "-i", "sine=f=440",
        "-t", "6", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", a)
    b = os.path.join(t, "clip a small copy.webm")
    run("-i", a, "-vf", "scale=640:360", "-c:v", "libvpx-vp9", "-b:v", "300k", "-deadline", "realtime",
        "-cpu-used", "8", "-c:a", "libopus", b)
    c = os.path.join(t, "different.mp4")
    run("-f", "lavfi", "-i", "mandelbrot=size=360x640:rate=25", "-f", "lavfi", "-i", "anullsrc",
        "-t", "6", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", c)
    record_download({"filepath": a, "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
                     "extractor_key": "Youtube", "uploader": "Test Channel", "title": "Clip A"})
    infos = [identify(ffmpeg, ffprobe, helper, p) for p in (a, b, c)]
    ia, ib, ic = infos
    groups = group_duplicates(infos)
    checks = {
        "details": ia["res"] == "720p" and ia["orient"] == "Landscape" and abs(ia["duration"] - 6) < 0.5,
        "portrait": ic["orient"] == "Portrait (vertical)" and ic["res"] == "360p",
        "silent": ic["silent"] and not ia["silent"],
        "source": ia["source"].get("site") == "YouTube" and ia["source"].get("uploader") == "Test Channel",
        "duplicates": groups == 1 and ia.get("dup") and ia.get("dup") == ib.get("dup")
        and ia.get("dup_keep") and not ib.get("dup_keep") and not ic.get("dup"),
    }
    plan = plan_sort(infos, os.path.join(t, "Sorted"), "Resolution", "Orientation")
    done, failed = do_sort(plan, copy=True, root=os.path.join(t, "Sorted"))
    checks["sort"] = len(done) == 3 and not failed and \
        os.path.exists(os.path.join(t, "Sorted", "720p", "Landscape", "clip a.mp4"))
    n, bad = undo_last_sort()
    checks["undo"] = n == 3 and not bad and not os.path.exists(os.path.join(t, "Sorted"))
    nplan = plan_naming([ia, ic], os.path.join(t, "Named"), "Jane Doe")
    ndone, nfail = do_sort(nplan, copy=True, root=os.path.join(t, "Named"))
    again = plan_naming([ib], os.path.join(t, "Named"), "Jane Doe")
    named = sorted(os.listdir(os.path.join(t, "Named", "Jane Doe")))
    checks["naming"] = not nfail and named == ["Jane Doe_Clip A.mp4", "Jane Doe_Different.mp4"] \
        and os.path.basename(again[0][1]) == "Jane Doe_Clip A Small Copy.webm"
    if not checks["naming"]:
        print(f"   naming got: {named} / {os.path.basename(again[0][1]) if again else again} / failed: {nfail}")
        for x in (ia, ic, ib):
            print(f"   {x['name']}: scene={scene_name(x, 'Jane Doe')!r} date={date_made(x)!r} "
                  f"title-tag={x.get('tags', {}).get('title')!r} spotlight={x.get('spotlight')} "
                  f"source={ {k: v for k, v in (x.get('source') or {}).items() if v} }")
    plain = plan_naming([ia, ic], os.path.join(t, "Named"), "Jane Doe", scenes=False)
    checks["numbered names"] = [os.path.basename(d) for _, d in plain] == ["Jane Doe_01.mp4", "Jane Doe_02.mp4"]
    checks["scene + year"] = scene_name({"name": "x.mp4", "source": {"title": "Jane Doe in Pool Party - xHamster",
                                                                      "uploaded": "20190312"}}, "Jane Doe") \
        == "Pool Party" and date_made({"name": "x.mp4", "source": {"uploaded": "20190312"}}) == "2019-03-12" \
        and os.path.basename(plan_naming([{"name": "x.mp4", "path": "/nowhere/x.mp4", "mtime": 0, "source": {
            "title": "Jane Doe in Pool Party", "uploaded": "20190312"}}], "/nowhere2", "Jane Doe")[0][1]) \
        == "Jane Doe_Pool Party_2019-03-12.mp4" \
        and scene_name({"name": "Jane Doe_Pool Party_2019-03-12.mp4"}, "Jane Doe") == "Pool Party"
    m, left = match_names([dict(ia, name="Jane_Doe scene 2.mp4"), dict(ib, name="janedoe-xyz.mp4"),
                           dict(ic, name="other.mp4")], ["Jane Doe", "Sam"])
    checks["name matching"] = len(m["Jane Doe"]) == 2 and not m["Sam"] and len(left) == 1
    sn = suggest_names([{"name": "jane-doe-pool-party-1080p.mp4"}, {"name": "Jane Doe & Ann Lee - Hotel Fun.mp4"},
                        {"name": "x.mp4", "source": {"title": "Ann Lee in Office Break - xHamster"}},
                        {"name": "Mia Rose Solo Scene.mp4"}])
    checks["finds names in titles"] = [n for n, _ in sn][:3] == ["Ann Lee", "Jane Doe", "Mia Rose"] and \
        scene_name({"name": "Jane Doe & Ann Lee - Hotel Fun.mp4"}, "Jane Doe", ["Ann Lee"]) == "Hotel Fun"
    kd = os.path.join(t, "Known")
    os.makedirs(os.path.join(kd, "Ann Lee"))
    for fn in ("Ann Lee_Office Break_2020-01-02.mp4", "Ann Lee_01.mp4"):
        shutil.copy(c, os.path.join(kd, "Ann Lee", fn))
    os.makedirs(os.path.join(kd, "720p"))
    shutil.copy(c, os.path.join(kd, "720p", "x.mp4"))
    checks["learns known performers"] = learn_known_performers([kd]) == ["Ann Lee"]
    dn = {"name": "EPORNER.COM - [0qMwh76Nj5p] Baby Cakes Bounces On A Big Ball (720).mp4",
          "path": "/x/baby cakes/EPORNER.COM - [0qMwh76Nj5p] Baby Cakes Bounces On A Big Ball (720).mp4"}
    dn["source"] = find_source(dn["path"], {}, {})
    checks["reads site download names"] = dn["source"].get("video_id") == "0qMwh76Nj5p" and \
        dn["source"].get("site") == "Eporner" and scene_name(dn, "Baby Cakes") == "Bounces On A Big Ball" \
        and folder_hint(dn) == "Baby Cakes"
    dc = {"name": "EPORNER.COM - [0qMwh76Nj5p] Baby Cakes Bounces On A Big Ball (720).mp4", "path": "/x/a.mp4",
          "width": 1280, "height": 720, "duration": 1704.2, "has_video": True}
    dc["source"] = find_source("/x/" + dc["name"], {}, {})
    again2 = dict(dc, name=details_name(dc), source={})
    hq = {"name": "EPORNER.COM - [GtBAsrdaOMi] Hqcollect 6216 (1080).mp4", "width": 1920, "height": 1080,
          "duration": 3108, "has_video": True}
    hq["path"] = "/x/baby cakes/" + hq["name"]
    hq["source"] = find_source(hq["path"], {}, {})
    dc["path"] = "/x/baby cakes/" + dc["name"]
    checks["performer from folder"] = details_name(hq) == "Baby Cakes_1080p_51m.mp4" \
        and details_name(dc) == "Baby Cakes Bounces On A Big Ball_720p_28m.mp4"
    checks["rename from details"] = details_name(dc) == "Baby Cakes Bounces On A Big Ball_720p_28m.mp4" \
        and details_name(again2) == details_name(dc) and quality_label(2560, 1440) == "2K" \
        and quality_label(3840, 2160) == "4K" and length_label(3912) == "65m" and length_label(20) == "1m"
    enc = {"name": "EPORNER.COM%20-%20[uclnA476bTv]%20Horny%20Mature%20Needs%20Sex%20(1080).mp4",
           "path": "/x/BBW/EPORNER.COM%20-%20[uclnA476bTv]%20Horny%20Mature%20Needs%20Sex%20(1080).mp4",
           "width": 1920, "height": 1080, "duration": 1113, "has_video": True}
    enc["source"] = find_source(enc["path"], {}, {})
    bad = dict(enc, name="%20-%20%20Horny%20Mature%20Needs%20Sex%20_1080p_18m.mp4", source={},
               path="/x/BBW/%20-%20%20Horny%20Mature%20Needs%20Sex%20_1080p_18m.mp4")
    checks["web-encoded names"] = details_name(enc) == "Horny Mature Needs Sex_1080p_18m.mp4" and \
        enc["source"].get("video_id") == "uclnA476bTv" and details_name(bad) == "Horny Mature Needs Sex_1080p_18m.mp4"
    mv = [("Shang-Chi.And.The.Legend.Of.The.Ten.Rings.2021.1080p.BluRay.x264.AAC5.1-[YTS.MX].mkv",
           "Shang-Chi And The Legend Of The Ten Rings_2021_1080.mkv"),
          ("Unholy Night (2026) [1080p] [WEBRip] [5.1] [YTS.GG - YTS.BZ].mp4", "Unholy Night_2026_1080.mp4"),
          ("Darkman 1990 Remastered 1080p BluRay HEVC x265 5.1 BONE.mkv", "Darkman_1990_1080.mkv"),
          ("Blade.Runner.2049.2017.2160p.UHD.BluRay.x265.mkv", "Blade Runner 2049_2017_2160.mkv"),
          ("2001.A.Space.Odyssey.1968.720p.BrRip.x264.mp4", "2001 A Space Odyssey_1968_720.mp4"),
          ("Shang-Chi And The Legend Of The Ten Rings_2021_1080.mkv", "Shang-Chi And The Legend Of The Ten Rings_2021_1080.mkv")]
    got = [movie_name({"name": a, "path": "/m/" + a}) for a, _ in mv]
    checks["movie names"] = got == [b for _, b in mv]
    if not checks["movie names"]:
        print("   movie names got:", got)
    mixed = [{"name": "Dead.End.2003.1080p.WEBRip.x264-[YTS.AM].mp4", "path": "/m/Dead.End.2003.1080p.WEBRip.x264-[YTS.AM].mp4"},
             dict(dc, path="/x/baby cakes/" + dc["name"])]
    names = [os.path.basename(b) for _, b in plan_details_rename(mixed)]
    checks["folder names that aren't people"] = not folder_hint({"path": "/Volumes/D/Music Videos/x.mp4"}) and \
        not folder_hint({"path": "/Volumes/D/Book Covers/x.mp4"}) and \
        folder_hint({"path": "/Volumes/D/Clips/cassie lenior/x.mp4"}) == "Cassie Lenior" and \
        folder_hint({"path": "/Volumes/D/Clips/Zariah/x.mp4"}) == "Zariah" and \
        folder_hint({"path": "/Volumes/D/Clips/dafna may/Sorted/1080p/x.mp4"}) == "Dafna May" and \
        not folder_hint({"path": "/Volumes/D/Clips/x.mp4"}) and not folder_hint({"path": "/Volumes/D/x.mp4"}) \
        and not folder_hint({"path": "/Users/me/Downloads/untitled folder/x.mp4"})
    nf = {"name": "Jerking His Joystick - Barbie Crystal, Xander Corvus_720p_35m.mp4",
          "path": "/Volumes/D/Clips/Barbie Crystal/Jerking His Joystick - Barbie Crystal, Xander Corvus_720p_35m.mp4",
          "source": {}}
    z = {"name": "Washes Up And Fucks_720p_29m.mp4", "path": "/Volumes/D/Clips/Zariah/Washes Up And Fucks_720p_29m.mp4",
         "source": {}}
    jf = lambda n, t="": titled_with_performer({"name": n, "path": "/Volumes/D/Clips/Ana Foxx/" + n,
                                                "tags": {"title": t} if t else {}, "source": {}})
    checks["junk left out of names"] = jf("10025476_hq.mp4") == "Ana Foxx" and \
        jf("1444748_720m.mp4") == "Ana Foxx" and jf("1080p.h264.mp4") == "Ana Foxx" and \
        jf("12588923-1080p.mp4", "PornRips.to - HEVC x265 Porn Downloads") == "Ana Foxx" and \
        jf("12532282-480p.mp4", "mydaddy.cc") == "Ana Foxx" and \
        jf("3way1080p.h264.mp4") == "Ana Foxx - 3way" and \
        jf("x.mp4", "KellyMadison.15.12.25.Ana.Foxxx.And.Nyomi.Banxxx.Three.Years.Old.Re-Posted.Update.From. .INTERNAL. .MP4-KTR") \
        .startswith("Ana Foxxx And Nyomi Banxxx Three Years Old") and \
        not meta_performers({"tags": {"artist": "VideoProc Converter"}})
    if not checks["junk left out of names"]:
        print("   junk got:", [jf("10025476_hq.mp4"), jf("1444748_720m.mp4"), jf("1080p.h264.mp4"),
              jf("12588923-1080p.mp4", "PornRips.to - HEVC x265 Porn Downloads"), jf("12532282-480p.mp4", "mydaddy.cc"),
              jf("3way1080p.h264.mp4"), jf("x.mp4", "KellyMadison.15.12.25.Ana.Foxxx.And.Nyomi.Banxxx.Three.Years.Old.Re-Posted.Update.From. .INTERNAL. .MP4-KTR")])
    checks["performer always first"] = titled_with_performer(nf) == \
        "Barbie Crystal - Jerking His Joystick - Xander Corvus" and \
        titled_with_performer(z) == "Zariah - Washes Up And Fucks"
    if not checks["performer always first"]:
        print("   first got:", titled_with_performer(nf), "|", titled_with_performer(z))
    tv = [("Killing.Eve.S01E01.1080p.BluRay.x264-YELLOWBiRD.mkv", "Killing Eve_S01.E01_1080p.mkv"),
          ("the.office.us.s03e12.720p.web.h264.mp4", "The Office Us_S03.E12_720p.mp4"),
          ("Killing Eve - 2x05 - Nice Face [1080p].mkv", "Killing Eve_S02.E05_1080p.mkv"),
          ("Killing Eve_S01_E01_1080p.mkv", "Killing Eve_S01.E01_1080p.mkv"),
          ("Killing Eve_S01.E01_1080p.mkv", "Killing Eve_S01.E01_1080p.mkv")]
    tv_got = [tv_name({"name": a, "path": "/t/" + a}) for a, _ in tv]
    checks["tv episode names"] = tv_got == [b for _, b in tv] and is_tv({"name": tv[0][0]}) and \
        not is_tv({"name": "Dead.End.2003.1080p.WEBRip.x264-[YTS.AM].mp4"}) and \
        not is_tv({"name": "Baby Cakes WDIBC_720p_30m.mp4"})
    if not checks["tv episode names"]:
        print("   tv got:", tv_got)
    checks["one button for movies and clips"] = names == ["Dead End_2003_1080.mp4",
                                                          "Baby Cakes Bounces On A Big Ball_720p_28m.mp4"] \
        and not is_movie({"name": "Coco Raynes 14506781_1080p_39m.mp4"}) \
        and not is_movie({"name": "Jane Doe_Pool Party_2019-03-12.mp4"})
    if not checks["one button for movies and clips"]:
        print("   mixed got:", names)
    checks["file name isn't a title"] = scene_name({"name": "different.mp4", "tags": {"title": "different.mp4"}},
                                                    "Jane Doe") == "Different"
    checks["reads performers from metadata"] = meta_performers({"tags": {
        "artist": "Jane Doe & Ann Lee", "comment": "Starring: Mia Rose | studio x"}}) == ["Jane Doe", "Ann Lee", "Mia Rose"]
    longer = dict(ib, width=ia["width"], height=ia["height"], duration=ia["duration"] + 5)
    checks["keeps longest when same quality"] = quality_score(longer) > quality_score(ia)
    if helper:
        v = run_vision(helper, ["version"])
        checks["recognition helper"] = isinstance(v, dict) and v.get("ok")
        if not (ia["looked"] and bool(ia["labels"])):     # optional feature: warn, don't stop the build
            print("   WARNING: picture recognition gave no tags this time (the Mac may be busy) - "
                  "renaming doesn't need it")
        print(f"   recognition: A -> {ia['category']}: {tag_list(ia, 8)}; text {ia['text'][:3]}; "
              f"sounds {ia['sounds']}")
    else:
        print("   recognition helper: not bundled (details, sources, duplicates and sorting still work)")
    rc = 0
    for k, ok in checks.items():
        print(f"sort tab {k}: {'OK' if ok else 'FAILED'}")
        rc |= 0 if ok else 1
    # don't leave the test clip in the user's real source list
    with _lock:
        data = _load_json(SOURCES_PATH, {})
        data.pop(os.path.basename(a), None)
        try:
            _save_json(SOURCES_PATH, data)
        except OSError:
            pass
    shutil.rmtree(t, ignore_errors=True)
    return rc


if __name__ == "__main__":
    ff = sys.argv[sys.argv.index("--selftest") + 1] if "--selftest" in sys.argv else shutil.which("ffmpeg")
    sys.exit(selftest(ff))
