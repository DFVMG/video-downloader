"""
Music identification for the Sort tab: band, song and year released.

In order:
  1. what's already known - what the site said when it was downloaded (YouTube Music
     gives artist / track / release year), the file's own tags, and the file name
     ("Band - Song (Official Video)")
  2. MusicBrainz (free, no key) - finds the year the song was first released,
     and fills in a missing band or song name
  3. AcoustID (free key from acoustid.org) - recognises the song from its sound
     when nothing is written anywhere
"""

import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

UA = "ClipSorter/1.0 ( https://github.com/DFVMG )"
_mb_lock = threading.Lock()
_mb_last = [0.0]

JUNK = re.compile(
    r"\s*[\(\[\{](?:[^\)\]\}]*\b(?:official|video|audio|lyrics?|lyric video|visuali[sz]er|hd|hq|4k|"
    r"remaster(?:ed)?|live|explicit|clean|music video|mv|full album|color coded|subtitulado|"
    r"with lyrics|360|1080p|720p)\b[^\)\]\}]*)[\)\]\}]", re.IGNORECASE)
TAIL_JUNK = re.compile(r"\s*(?:[-•]\s*(?:official.*|lyrics?.*|audio.*|video.*)|\s\|\s.*)$", re.IGNORECASE)


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


LAST_ERROR = [""]


def _get(url: str, timeout=20, tries=3) -> dict | None:
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
                LAST_ERROR[0] = ""
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            LAST_ERROR[0] = str(e)[:200]
            if "503" in LAST_ERROR[0] or "timed out" in LAST_ERROR[0]:
                time.sleep(2 + 2 * n)          # MusicBrainz is busy - wait and try again
                continue
            return None
    return None


def clean_title(t: str) -> str:
    t = re.sub(r"\s+", " ", t or "").strip()
    for _ in range(3):
        t2 = JUNK.sub("", t)
        t2 = TAIL_JUNK.sub("", t2).strip(" -_|")
        if t2 == t:
            break
        t = t2
    t = re.sub(r"\s*\b(ft|feat)\.?\s.*$", "", t, flags=re.IGNORECASE).strip()
    return t.strip(" \"'")


def split_artist_title(text: str) -> tuple[str, str]:
    """'Band - Song (Official Video)' -> ('Band', 'Song')."""
    text = clean_title(text.replace("_", " "))
    for sep in (" - ", " – ", " — ", " -- ", " | ", " ~ "):
        if sep in text:
            a, t = text.split(sep, 1)
            a, t = a.strip(), clean_title(t)
            if a and t:
                return a, t
    m = re.match(r'^(.+?)\s+["“](.+?)["”]', text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", text


def known_info(c: dict) -> dict:
    """Band / song / year from what's already in or about the file."""
    src = c.get("source") or {}
    tags = c.get("tags") or {}
    artist = src.get("artist") or tags.get("artist") or tags.get("album_artist") or ""
    title = src.get("track") or (tags.get("title") if tags.get("artist") else "") or ""
    year = str(src.get("release_year") or "")[:4]
    if not year:
        m = re.match(r"(\d{4})", str(tags.get("date") or tags.get("year") or ""))
        year = m.group(1) if m else ""
    how = "from the site / file tags" if artist and title else ""
    if not (artist and title):
        for text in (src.get("title", ""), tags.get("title", ""), os.path.splitext(c.get("name", ""))[0]):
            a, t = split_artist_title(text or "")
            if a and t:
                artist, title = artist or a, title or t
                how = "from the title"
                break
        if not artist and src.get("uploader"):
            up = re.sub(r"\s*(-\s*Topic|VEVO|Official)$", "", src["uploader"], flags=re.IGNORECASE).strip()
            if up and src.get("title"):
                artist, title = up, clean_title(src["title"])
                how = "from the uploader"
    return {"artist": artist.strip(), "title": clean_title(title), "year": year, "how": how}


def _mb_wait():
    with _mb_lock:                       # MusicBrainz allows 1 request a second
        d = time.time() - _mb_last[0]
        if d < 1.1:
            time.sleep(1.1 - d)
        _mb_last[0] = time.time()


def _q(s: str) -> str:
    return '"' + re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s) + '"'


def musicbrainz(artist: str, title: str) -> dict | None:
    """Best matching recording, with the earliest release year."""
    if not title:
        return None
    q = f"recording:{_q(title)}" + (f" AND artist:{_q(artist)}" if artist else "")
    _mb_wait()
    data = _get("https://musicbrainz.org/ws/2/recording/?fmt=json&limit=100&query=" + urllib.parse.quote(q))
    recs = (data or {}).get("recordings") or []
    if os.environ.get("MUSIC_DEBUG"):
        print(f"   MusicBrainz: {len(recs)} results, error: {LAST_ERROR[0] or 'none'}; "
              f"top: {[(r.get('score'), r.get('title')) for r in recs[:3]]}")
    best = None
    for r in recs:
        score = int(r.get("score") or 0)
        if score < 85:
            continue
        name = "".join(a.get("name", "") + a.get("joinphrase", "") for a in r.get("artist-credit") or [])
        if artist and _norm(artist) not in _norm(name) and _norm(name) not in _norm(artist):
            continue
        years = [x for x in [str(r.get("first-release-date") or "")[:4]] +
                 [str(rel.get("date") or "")[:4] for rel in r.get("releases") or []] if re.fullmatch(r"\d{4}", x)]
        year = min(years) if years else ""
        cand = {"artist": name or artist, "title": r.get("title") or title, "year": year, "score": score}
        if best is None or (year and (not best["year"] or year < best["year"]) and score >= 90):
            best = cand
    return best


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", (s or "").lower().replace("&", "and").replace("the ", ""))


def fingerprint(ffmpeg: str | None, path: str, fpcalc: str | None = None) -> tuple[str, int] | None:
    if fpcalc:
        try:
            r = subprocess.run([fpcalc, "-json", "-length", "120", path], capture_output=True, text=True,
                               timeout=120)
            d = json.loads(r.stdout)
            if d.get("fingerprint"):
                return d["fingerprint"], int(d.get("duration") or 0)
        except Exception:  # noqa: BLE001
            pass
    if ffmpeg:                                     # ffmpeg built with chromaprint
        try:
            r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", path, "-t", "120",
                                "-vn", "-ac", "2", "-f", "chromaprint", "-fp_format", "base64", "-"],
                               capture_output=True, text=True, timeout=120)
            fp = (r.stdout or "").strip()
            if fp and r.returncode == 0:
                return fp, 0
        except Exception:  # noqa: BLE001
            pass
    return None


def acoustid(key: str, fp: str, duration: float) -> dict | None:
    if not key or not fp:
        return None
    body = urllib.parse.urlencode({"client": key, "fingerprint": fp, "duration": int(duration or 0),
                                   "meta": "recordings releasegroups compress", "format": "json"}).encode()
    try:
        req = urllib.request.Request("https://api.acoustid.org/v2/lookup", data=body,
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30, context=_ctx()) as r:
            data = json.loads(r.read().decode())
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    if data.get("status") != "ok":
        return {"error": (data.get("error") or {}).get("message", "lookup failed")}
    best = None
    for res in data.get("results") or []:
        if float(res.get("score") or 0) < 0.6:
            continue
        for rec in res.get("recordings") or []:
            artist = "".join(a.get("name", "") + a.get("joinphrase", "") for a in rec.get("artists") or [])
            title = rec.get("title") or ""
            if artist and title:
                cand = {"artist": artist, "title": title, "year": "", "score": float(res["score"])}
                if not best or cand["score"] > best["score"]:
                    best = cand
    return best


def identify_music(c: dict, ffmpeg: str | None, key: str = "", fpcalc: str | None = None,
                   online: bool = True) -> dict:
    """{'artist','title','year','how'} - empty strings for what couldn't be found."""
    info = known_info(c)
    if online and info["artist"] and info["title"] and not info["year"]:
        mb = musicbrainz(info["artist"], info["title"])
        if mb:
            info["year"] = mb["year"]
            if _norm(mb["title"]) == _norm(info["title"]):
                info["title"] = mb["title"]          # proper capitalisation
            if _norm(mb["artist"]) == _norm(info["artist"]):
                info["artist"] = mb["artist"]
            info["how"] += " + MusicBrainz"
    if online and key and not (info["artist"] and info["title"]):
        got = fingerprint(ffmpeg, c["path"], fpcalc)
        if got:
            hit = acoustid(key, got[0], got[1] or c.get("duration", 0))
            if hit and not hit.get("error"):
                info["artist"], info["title"] = hit["artist"], hit["title"]
                info["how"] = "recognised by its sound (AcoustID)"
                mb = musicbrainz(hit["artist"], hit["title"])
                if mb:
                    info["year"] = mb["year"]
            elif hit and hit.get("error"):
                info["error"] = hit["error"]
    return info


def music_name(info: dict, ext: str) -> str:
    """'Band - Song (1994).mp4'"""
    bad = r'[/:\\\x00-\x1f]'
    a = re.sub(bad, "-", info.get("artist", "")).strip(" .")
    t = re.sub(bad, "-", info.get("title", "")).strip(" .")
    y = f" ({info['year']})" if info.get("year") else ""
    return f"{a} - {t}{y}"[:180] + ext


def find_fpcalc(ffmpeg: str | None) -> str | None:
    dirs = [os.path.dirname(ffmpeg)] if ffmpeg else []
    if getattr(sys, "_MEIPASS", None):
        dirs.append(sys._MEIPASS)
    for d in dirs:
        p = os.path.join(d, "fpcalc")
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("fpcalc")


def selftest() -> int:
    ok = split_artist_title("Radiohead - Creep (Lyrics) | HD") == ("Radiohead", "Creep") and \
        split_artist_title("Queen – Bohemian Rhapsody [Official Video Remastered]") == ("Queen", "Bohemian Rhapsody") \
        and music_name({"artist": "AC/DC", "title": "Back in Black", "year": "1980"}, ".mp3") == \
        "AC-DC - Back in Black (1980).mp3"
    print(f"music names: {'OK' if ok else 'FAILED'}")
    os.environ["MUSIC_DEBUG"] = "1"
    mb = musicbrainz("Nirvana", "Smells Like Teen Spirit")
    print(f"music lookup (MusicBrainz, needs internet): {mb}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(selftest())
