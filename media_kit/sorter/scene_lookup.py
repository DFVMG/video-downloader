"""
Fill in a clip's missing scene title, date or performer from Eporner's official public
search API (https://www.eporner.com/api/v2/). Used only for what the file's own metadata
and title don't already say. A result is only accepted when its title is close to the
clip's AND its length matches within a few seconds.
"""

import difflib
import json
import re
import ssl
import time
import urllib.parse
import urllib.request

API = "https://www.eporner.com/api/v2/video/search/"
UA = "ClipSorter/1.0 (personal library organiser)"
_last = [0.0]


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^0-9a-z]+", " ", (t or "").lower())).strip()


def search(query: str, per_page: int = 30) -> list[dict]:
    """Raw results: [{'title', 'keywords', 'added', 'length_sec', 'url'}, ...]"""
    wait = 1.0 - (time.time() - _last[0])          # be polite: at most one request a second
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    params = {"query": query, "per_page": per_page, "page": 1, "thumbsize": "small",
              "order": "top-weekly", "gay": 0, "lq": 1, "format": "json"}
    url = API + "?" + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20, context=_ctx()) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return []
    out = []
    for v in (data or {}).get("videos") or []:
        out.append({"title": v.get("title") or "", "keywords": v.get("keywords") or "",
                    "added": str(v.get("added") or ""), "length_sec": int(v.get("length_sec") or 0),
                    "url": v.get("url") or ""})
    return out


def by_id(video_id: str) -> dict | None:
    """Exact lookup of one Eporner video by its ID (the [xxxxxxxxxxx] in Eporner's download names)."""
    if not re.fullmatch(r"[A-Za-z0-9]{6,20}", video_id or ""):
        return None
    wait = 1.0 - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.time()
    url = "https://www.eporner.com/api/v2/video/id/?" + urllib.parse.urlencode(
        {"id": video_id, "thumbsize": "small", "format": "json"})
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20, context=_ctx()) as r:
            v = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(v, list):
        v = v[0] if v else {}
    if not isinstance(v, dict) or not v.get("title"):
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(v.get("added") or ""))
    return {"title": v.get("title") or "", "keywords": v.get("keywords") or "",
            "date": m.group(1) if m else "", "length_sec": int(v.get("length_sec") or 0),
            "url": v.get("url") or ""}


def best_match(results: list[dict], title: str, duration: float) -> dict | None:
    """The result that is really this clip: close title AND same length (when known)."""
    want = _norm(title)
    best, best_score = None, 0.0
    for r in results:
        ratio = difflib.SequenceMatcher(None, want, _norm(r["title"])).ratio() if want else 0.0
        same_len = bool(duration) and r["length_sec"] and abs(r["length_sec"] - duration) <= 3
        if duration and r["length_sec"] and not same_len:
            continue                               # a different video, whatever its title
        score = ratio + (0.3 if same_len else 0.0)
        ok = (same_len and ratio >= 0.5) or ratio >= 0.88
        if ok and score > best_score:
            best, best_score = r, score
    return best


def lookup(clip_title: str, duration: float, performer: str = "", known=(), video_id: str = "") -> dict | None:
    """{'title', 'date' (YYYY-MM-DD), 'performers' (known names found in its tags), 'url'} or None."""
    if video_id:
        hit = by_id(video_id)
        if hit:
            kw = _norm(hit["keywords"] + " " + hit["title"])
            found = [k for k in known if _norm(k) and f" {_norm(k)} " in f" {kw} "]
            return {"title": hit["title"], "date": hit["date"], "performers": found, "url": hit["url"]}
    words = " ".join(_norm(clip_title).split()[:8])
    query = " ".join(x for x in (performer, words) if x).strip()
    if len(query) < 4:
        return None
    hit = best_match(search(query), f"{performer} {clip_title}".strip() if performer and
                     performer.lower() not in clip_title.lower() else clip_title, duration)
    if not hit and performer:
        hit = best_match(search(words), clip_title, duration)
    if not hit:
        return None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", hit["added"])
    kw = _norm(hit["keywords"] + " " + hit["title"])
    found = [k for k in known if _norm(k) and f" {_norm(k)} " in f" {kw} "]
    return {"title": hit["title"], "date": m.group(1) if m else "", "performers": found, "url": hit["url"]}


def selftest() -> int:
    res = [{"title": "Jane Doe Pool Party", "keywords": "pool, outdoor, jane doe", "added": "2019-03-12 10:00:00",
            "length_sec": 600, "url": "u1"},
           {"title": "Jane Doe Pool Party", "keywords": "x", "added": "2021-01-01 00:00:00",
            "length_sec": 300, "url": "u2"}]
    a = best_match(res, "jane doe pool party", 601)
    b = best_match(res, "something else entirely", 900)
    ok = a and a["url"] == "u1" and b is None
    print(f"scene lookup matching: {'OK' if ok else 'FAILED'}")
    live = search("pool party", per_page=3)
    print(f"scene lookup (Eporner API, needs internet): {len(live)} results")
    if live and live[0].get("url"):
        m = re.search(r"/(?:video-|hd-porn/)([A-Za-z0-9]+)", live[0]["url"])
        one = by_id(m.group(1)) if m else None
        print(f"scene lookup by ID: {'OK' if one and one.get('title') else 'no answer'}")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(selftest())
