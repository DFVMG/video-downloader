"""
End-to-end test of the Videos (downloader) plugin ON ITS OWN, against a small practice
website this test runs on the Mac itself - no real sites, so results don't depend on
the internet.

    "#1 Video App" --test-downloader          (packaged app; used by the build)
    python video_app.py --test-downloader     (from the source folder)

Checks: plain video link (MP4 and MKV), a stream (.m3u8) that refuses downloads
without the right Referer, a page with an embedded video, a blocked site (auto-fixes +
friendly message), several downloads at once, removing a running download (its pieces
get cleaned up), and a stuck download restarted with Refresh.
"""

import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# ---------------------------------------------------------------------------
# The practice website
# ---------------------------------------------------------------------------
class Site:
    def __init__(self, ffmpeg: str):
        self.dir = tempfile.mkdtemp(prefix="dl-site-")
        self.ffmpeg = ffmpeg
        self.hits: list[tuple[str, str]] = []          # (path, referer)
        self.resumed = False             # a download asked to continue where it stopped
        self._make_media()
        handler = self._handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.base = f"http://localhost:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def _ff(self, *args):
        subprocess.run([self.ffmpeg, "-y", "-loglevel", "error", *args], check=True)

    def _make_media(self):
        d = self.dir
        src = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25", "-f", "lavfi",
               "-i", "sine=frequency=440", "-pix_fmt", "yuv420p", "-c:v", "libx264",
               "-preset", "ultrafast", "-c:a", "aac", "-shortest"]
        self._ff(*src[:4], "-t", "3", *src[4:6], "-t", "3", *src[6:], os.path.join(d, "clip.mp4"))
        # a bigger file for slow (throttled) downloads: ~2 MB
        self._ff("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25", "-f", "lavfi", "-i",
                 "anoisesrc=d=8", "-t", "8", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset",
                 "ultrafast", "-b:v", "1800k", "-c:a", "aac", "-shortest", os.path.join(d, "big.mp4"))
        os.makedirs(os.path.join(d, "hls"))
        self._ff(*src[:4], "-t", "6", *src[4:6], "-t", "6", *src[6:], "-f", "hls", "-hls_time", "2",
                 "-hls_playlist_type", "vod", "-hls_segment_filename",
                 os.path.join(d, "hls", "seg%d.ts"), os.path.join(d, "hls", "index.m3u8"))

    def _handler(self):
        site = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send_file(self, path, rate=None, ctype="video/mp4", stall_after=None):
                size = os.path.getsize(path)
                start = 0
                m = re.match(r"bytes=(\d+)-", self.headers.get("Range") or "")
                if m and int(m.group(1)) < size:
                    start = int(m.group(1))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size - start))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if self.command == "HEAD":
                    return
                with open(path, "rb") as f:
                    f.seek(start)
                    sent = 0
                    while True:
                        if stall_after is not None and sent >= stall_after:
                            time.sleep(30)          # stop sending: a stuck download
                            return
                        chunk = f.read(16384)
                        if not chunk:
                            return
                        try:
                            self.wfile.write(chunk)
                        except OSError:
                            return
                        sent += len(chunk)
                        if rate:
                            time.sleep(len(chunk) / rate)

            def _refuse(self):
                self.send_response(403)
                body = b"Forbidden"
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _html(self, html):
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                path = self.path.split("?")[0]
                ref = self.headers.get("Referer") or ""
                site.hits.append((path, ref))
                d = site.dir
                local_ref = re.match(r"https?://(localhost|127\.0\.0\.1)(:\d+)?/", ref)
                if path == "/clip.mp4":
                    return self._send_file(os.path.join(d, "clip.mp4"))
                if path.startswith("/slow/"):
                    return self._send_file(os.path.join(d, "big.mp4"), rate=300_000)
                if path == "/stall/video.mp4":
                    # a fresh request gets stuck partway; a request that resumes (Range) works
                    resuming = bool(re.match(r"bytes=[1-9]", self.headers.get("Range") or ""))
                    site.resumed = site.resumed or resuming
                    return self._send_file(os.path.join(d, "big.mp4"),
                                           stall_after=None if resuming else 600_000)
                if path.startswith(("/hls/", "/slowhls/")):
                    if not local_ref:                   # like a CDN: no Referer, no video
                        return self._refuse()
                    name = os.path.basename(path)
                    ctype = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t"
                    slow = path.startswith("/slowhls/") and not name.endswith(".m3u8")
                    return self._send_file(os.path.join(d, "hls", name), ctype=ctype,
                                           rate=40_000 if slow else None)
                if path == "/watch/embed":
                    return self._html("<html><head><title>Practice embedded video</title></head><body>"
                                      "<h1>Practice embedded video</h1><video controls width=640>"
                                      "<source src='/media/embedded.mp4' type='video/mp4'></video>"
                                      "</body></html>")
                if path == "/media/embedded.mp4":
                    if "/watch/embed" not in ref:       # only plays on its own page
                        return self._refuse()
                    return self._send_file(os.path.join(d, "clip.mp4"))
                if path.startswith("/watch/blocked"):
                    return self._refuse()
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        return H

    def stop(self):
        self.httpd.shutdown()
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# The test
# ---------------------------------------------------------------------------
def run(app_title: str) -> int:
    import tkinter as tk
    from media_kit.core.shell import AppShell
    from media_kit.core import cleanup
    from media_kit.downloader import downloader as dlmod

    # No real browsers, Finder or engine updates during the test
    dlmod.installed_browsers = lambda: []
    dlmod.DownloaderApp._last_engine_try = time.time()
    def _trash(paths):                     # delete instead of asking Finder (no prompts in a test)
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
        return []
    cleanup.move_to_trash = _trash
    cleanup.remove.__defaults__ = (_trash,)

    results: list[tuple[str, bool, str]] = []
    errors: list[str] = []
    root = tk.Tk()
    root.report_callback_exception = lambda *e: errors.append("".join(traceback.format_exception(*e))[-500:])
    shell = AppShell(root, f"{app_title} - downloader test", ["downloader"])
    dl = shell.ctx.get("downloader")
    if dl is None:
        print("downloader test: FAILED - the Videos plugin didn't start", flush=True)
        return 1
    site = Site(dl.ffmpeg_path or shutil.which("ffmpeg"))
    out = tempfile.mkdtemp(prefix="dl-out-")
    dl.folder_var.set(out)
    final: dict[str, str] = {}             # url -> last state seen
    kinds: dict[str, str] = {}             # url -> 'clip' / 'stream'
    colors: dict[str, str] = {}            # url -> bar colour used while downloading
    seen_active_max = [0]
    pieces_in_folder = set()               # anything but a finished file seen in the download folder

    def pump(secs=0.2):
        end = time.time() + secs
        while time.time() < end:
            root.update()
            for it in list(dl.qitems.values()):
                if it.get("replaced"):
                    continue
                final[it["url"]] = it["state"]
                if it.get("kind"):
                    kinds[it["url"]] = it["kind"]
                bar = it.get("bar", (0, ""))[1]
                if bar in ("clip", "stream"):              # the colour its bar was drawn in
                    colors[it["url"]] = bar
            seen_active_max[0] = max(seen_active_max[0], len(dl._active_ids()))
            pieces_in_folder.update(leftovers())
            time.sleep(0.03)

    def add(url, container="mp4"):
        dl.container_var.set(container)
        dl.url_var.set(url)
        dl._start()
        pump(0.2)

    def wait(urls, timeout=120, states=("done", "failed", "cancelled")):
        end = time.time() + timeout
        while time.time() < end:
            pump(0.3)
            if all(final.get(u) in states for u in urls):
                return True
        return False

    def log_text():
        return dl.log.get("1.0", "end")

    def media_files(ext=None):
        files = [f for f in os.listdir(out) if not f.startswith(".") and os.path.isfile(os.path.join(out, f))]
        return [f for f in files if ext is None or f.lower().endswith(ext)]

    def leftovers():
        return [f for f in os.listdir(out) if re.search(r"\.part($|-Frag)|\.ytdl$|\.temp\.|\.f\d+\.", f)]

    def work_left(url):
        return os.path.isdir(dlmod.work_dir_for(url))

    def duration(name):
        probe = os.path.join(os.path.dirname(dl.ffmpeg_path or ""), "ffprobe")
        r = subprocess.run([probe if os.path.exists(probe) else "ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1", os.path.join(out, name)],
                           capture_output=True, text=True)
        try:
            return float(r.stdout.strip())
        except ValueError:
            return 0.0

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"error: {e}"
        results.append((name, ok, detail))
        print(f"downloader test: {name}: {'OK' if ok else 'FAILED'} - {detail}", flush=True)

    def clean_out():
        for f in os.listdir(out):
            p = os.path.join(out, f)
            if os.path.isfile(p):
                os.remove(p)

    # 1. plain MP4 link
    def t_mp4():
        u = site.base + "/clip.mp4"
        add(u)
        if not wait([u]):
            return False, f"still {final.get(u)} after 2 minutes"
        pump(1.0)
        files = media_files(".mp4")
        same = files and os.path.getsize(os.path.join(out, files[0])) == os.path.getsize(os.path.join(site.dir, "clip.mp4"))
        ok = (final[u] == "done" and len(files) == 1 and same and kinds.get(u) == "clip"
              and colors.get(u) == "clip" and not leftovers() and not work_left(u))
        return ok, (f"{final[u]}; {kinds.get(u)} ({colors.get(u)} bar); saved {files}; byte-for-byte "
                    f"the original: {bool(same)}; working folder left: {work_left(u)}")
    check("plain clip: green, kept exactly as is", t_mp4)
    clean_out()

    # 2. same kind of link, MKV chosen
    def t_mkv():
        u = site.base + "/clip.mp4?as=mkv"
        add(u, "mkv")
        if not wait([u]):
            return False, f"still {final.get(u)}"
        files = media_files()
        ok = final[u] == "done" and files and all(f.endswith(".mp4") for f in files) and kinds.get(u) == "clip"
        return ok, f"{final[u]}; {kinds.get(u)}; saved {files} (MKV setting doesn't touch a clip)"
    check("MKV chosen: a clip is still kept as is", t_mkv)
    clean_out()

    # 3. a stream that refuses downloads without a Referer
    def t_hls():
        u = site.base + "/hls/index.m3u8"
        pieces_in_folder.clear()
        add(u)
        if not wait([u], 150):
            return False, f"still {final.get(u)}"
        pump(1.0)
        files = media_files()
        refs = {r for p, r in site.hits if p.startswith("/hls/")}
        ok = (final[u] == "done" and files and duration(files[0]) > 5 and kinds.get(u) == "stream"
              and colors.get(u) == "stream" and not pieces_in_folder and not work_left(u))
        return ok, (f"{final[u]}; {kinds.get(u)} ({colors.get(u)} bar); saved {files}; "
                    f"{duration(files[0]) if files else 0:.1f} s; Referer sent: {sorted(refs)}; pieces "
                    f"seen in the download folder: {sorted(pieces_in_folder) or 'none'}; working folder "
                    f"left: {work_left(u)}")
    check("stream: orange, stitched out of sight (.m3u8 needing a Referer)", t_hls)
    clean_out()

    # 3b. a stream with MKV chosen -> .mkv
    def t_hls_mkv():
        u = site.base + "/hls/index.m3u8?as=mkv"
        add(u, "mkv")
        if not wait([u], 150):
            return False, f"still {final.get(u)}"
        files = media_files()
        ok = final[u] == "done" and any(f.endswith(".mkv") for f in files) and kinds.get(u) == "stream"
        return ok, f"{final[u]}; {kinds.get(u)}; saved {files}"
    check("stream with MKV chosen becomes .mkv", t_hls_mkv)
    clean_out()

    # 4. a page with a video embedded in it (only plays from its own page)
    def t_embed():
        u = site.base + "/watch/embed"
        add(u)
        if not wait([u], 150):
            return False, f"still {final.get(u)}"
        files = media_files()
        ok = final[u] == "done" and files and duration(files[0]) > 2.5
        return ok, f"{final[u]}; saved {files}"
    check("page with an embedded video", t_embed)
    clean_out()

    # 5. a site that blocks downloads
    def t_blocked():
        u = site.base + "/watch/blocked"
        add(u)
        if not wait([u], 150):
            return False, f"still {final.get(u)}"
        lt = log_text()
        friendly = any(w in lt for w in ("refused", "blocked", "403", "couldn't", "Couldn't"))
        ok = final[u] == "failed" and friendly and not leftovers()
        tail = " | ".join(l.strip() for l in lt.strip().splitlines()[-3:])
        return ok, f"{final[u]}; last log lines: {tail[:300]}"
    check("blocked site gives a clear message", t_blocked)
    clean_out()

    # 6. several at once, limited by 'Download at once'
    def t_parallel():
        dl.parallel_var.set(2)
        urls = [site.base + f"/slow/p{i}.mp4" for i in range(3)]
        seen_active_max[0] = 0
        for u in urls:
            add(u)
        if not wait(urls, 180):
            return False, f"states {[final.get(u) for u in urls]}"
        ok = all(final[u] == "done" for u in urls) and seen_active_max[0] == 2 and not leftovers()
        return ok, f"states {[final[u] for u in urls]}; most at once {seen_active_max[0]} (limit 2); files {len(media_files())}"
    check("several at once (limit 2)", t_parallel)
    clean_out()

    # 7. remove a download while it's running -> its pieces are cleaned up
    def t_remove():
        u = site.base + "/slow/removed.mp4"
        add(u)
        iid = next(i for i, it in dl.qitems.items() if it["url"] == u)
        work = dlmod.work_dir_for(u)
        end = time.time() + 60
        while time.time() < end and not glob.glob(os.path.join(work, "*.part")):
            pump(0.2)
        had_part = bool(glob.glob(os.path.join(work, "*.part")))
        pump(1.0)
        dl.qtree.selection_set((iid,))
        dl._q_remove()
        pump(8.0)                       # the download notices, stops, cleans up
        ok = had_part and not leftovers() and not media_files() and not work_left(u)
        return ok, (f"was downloading (in the working folder): {had_part}; left in download folder: "
                    f"{leftovers() + media_files() or 'nothing'}; working folder left: {work_left(u)}")
    check("removing a running download cleans up", t_remove)
    clean_out()

    # 7b. remove a STREAM while it's running -> it really stops, nothing left
    def t_remove_stream():
        u = site.base + "/slowhls/index.m3u8"
        add(u)
        iid = next(i for i, it in dl.qitems.items() if it["url"] == u)
        work = dlmod.work_dir_for(u)
        end = time.time() + 60
        while time.time() < end and not (os.path.isdir(work) and os.listdir(work)):
            pump(0.2)
        started = os.path.isdir(work) and bool(os.listdir(work))
        pump(1.0)
        hits_before = sum(1 for p, _ in site.hits if p.startswith("/slowhls/"))
        dl.qtree.selection_set((iid,))
        dl._q_remove()
        pump(10.0)
        hits_after = sum(1 for p, _ in site.hits if p.startswith("/slowhls/"))
        pump(6.0)
        still_fetching = sum(1 for p, _ in site.hits if p.startswith("/slowhls/")) > hits_after
        ok = started and not still_fetching and not media_files() and not leftovers() and not work_left(u)
        return ok, (f"was downloading pieces: {started}; requests before/after removing: "
                    f"{hits_before}/{hits_after}; kept fetching afterwards: {still_fetching}; "
                    f"left behind: {media_files() + leftovers() or 'nothing'}; working folder left: {work_left(u)}")
    check("removing a running stream stops it and cleans up", t_remove_stream)
    clean_out()

    # 8. a download that gets stuck, restarted with Refresh
    def t_stall():
        dl.STALL_SECONDS = 6
        u = site.base + "/stall/video.mp4"
        add(u)
        end = time.time() + 90
        stalled = False
        while time.time() < end:
            pump(0.5)
            if any(it.get("stalled") for it in dl.qitems.values() if it["url"] == u):
                stalled = True
                break
        if not stalled:
            return False, "never marked Stalled"
        dl.qtree.selection_set(())
        dl._q_refresh()
        end = time.time() + 120
        new = None
        while time.time() < end:
            pump(0.5)
            new = [it for it in dl.qitems.values() if it["url"] == u and not it.get("replaced")]
            if new and new[0]["state"] in ("done", "failed"):
                break
            if not new and final.get(u) == "done":
                break
        pump(1.0)
        files = media_files(".mp4")
        size_ok = files and os.path.getsize(os.path.join(out, files[0])) > 1_500_000
        ok = bool(files) and size_ok and duration(files[0]) > 7
        return ok, (f"marked Stalled, restarted; result {files} "
                    f"{os.path.getsize(os.path.join(out, files[0])) if files else 0:,} bytes, "
                    f"{duration(files[0]) if files else 0:.1f} s; continued where it stopped: {site.resumed}")
    check("stuck download + Refresh", t_stall)

    pump(1.0)
    if errors:
        results.append(("no errors in the window", False, errors[0][-300:]))
        print(f"downloader test: no errors in the window: FAILED - {errors[0][-300:]}", flush=True)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"Downloader test: {passed} of {len(results)} passed", flush=True)
    site.stop()
    shutil.rmtree(out, ignore_errors=True)
    return 0 if passed == len(results) else 1
