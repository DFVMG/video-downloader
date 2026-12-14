"""
End-to-end test of the Convert plugin ON ITS OWN, using practice files this test makes.

    "#1 Video App" --test-converter          (packaged app; used by the build)
    python video_app.py --test-converter     (from the source folder)
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import traceback


def run(app_title: str) -> int:
    import tkinter as tk
    from media_kit.core.shell import AppShell
    from media_kit.core import tools
    from media_kit.converter import convert_tab as ct

    errors: list[str] = []
    results: list[tuple[str, bool, str]] = []
    root = tk.Tk()
    root.report_callback_exception = lambda *e: errors.append("".join(traceback.format_exception(*e))[-500:])
    shell = AppShell(root, f"{app_title} - converter test", ["converter"])
    tab = shell.ctx.get("converter")
    if tab is None:
        print("converter test: FAILED - the Convert plugin didn't start", flush=True)
        return 1
    ff = tab.ffmpeg
    fp = tab.ffprobe
    work = tempfile.mkdtemp(prefix="conv-test-")
    src_dir = os.path.join(work, "src")
    out_dir = os.path.join(work, "out")
    os.makedirs(src_dir)
    os.makedirs(out_dir)

    def mk(name, *args):
        path = os.path.join(src_dir, name)
        subprocess.run([ff, "-y", "-loglevel", "error", *args, path], check=True)
        return path

    def pump(secs=0.2):
        end = time.time() + secs
        while time.time() < end:
            root.update()
            time.sleep(0.03)

    def streams(path):
        r = subprocess.run([fp, "-v", "error", "-show_entries",
                            "stream=index,codec_type,codec_name,width,height,pix_fmt,field_order,nb_frames,"
                            "disposition:stream_side_data=rotation:format=duration", "-of", "json", path],
                           capture_output=True, text=True)
        d = json.loads(r.stdout or "{}")
        return d.get("streams", []), float((d.get("format") or {}).get("duration") or 0)

    def video(path):
        s, dur = streams(path)
        v = [x for x in s if x.get("codec_type") == "video" and not (x.get("disposition") or {}).get("attached_pic")]
        return (v[0] if v else {}), dur, s

    # ---------- practice files ----------
    T = ["-f", "lavfi", "-i"]
    normal = mk("normal.mp4", *T, "testsrc2=size=1280x720:rate=30", *T, "sine=frequency=440", "-t", "3",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest")
    vp9 = mk("vp9 1080p.webm", *T, "testsrc2=size=1920x1080:rate=30", *T, "sine=frequency=550", "-t", "3",
             "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "3M",
             "-c:a", "libopus", "-shortest")
    hevc10 = mk("hevc 10-bit.mkv", *T, "testsrc2=size=1280x720:rate=30", "-t", "3", "-c:v", "libx265",
                "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error")
    land = mk("land.mp4", *T, "testsrc2=size=1920x1080:rate=30", "-t", "2", "-c:v", "libx264",
              "-preset", "ultrafast", "-pix_fmt", "yuv420p")
    portrait = os.path.join(src_dir, "portrait phone.mp4")
    r = subprocess.run([ff, "-y", "-loglevel", "error", "-display_rotation", "90", "-i", land, "-c", "copy",
                        portrait], capture_output=True)
    if r.returncode != 0:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", land, "-c", "copy", "-metadata:s:v:0", "rotate=90",
                        portrait], check=True)
    cover_png = mk("cover.png", *T, "color=c=orange:size=320x320", "-frames:v", "1")
    cover_first = os.path.join(src_dir, "with cover art.mp4")
    subprocess.run([ff, "-y", "-loglevel", "error", "-i", cover_png, "-i", normal, "-map", "0", "-map", "1",
                    "-c", "copy", "-disposition:v:0", "attached_pic", cover_first], check=True)
    interlaced = mk("old tv.mp4", *T, "testsrc2=size=720x576:rate=25", "-t", "2",
                    "-vf", "tinterlace=mode=interleave_top,setfield=tff", "-flags", "+ilme+ildct",
                    "-c:v", "libx264", "-x264opts", "tff=1", "-pix_fmt", "yuv420p")
    song = mk("song.m4a", *T, "sine=frequency=330", "-t", "3", "-c:a", "aac")
    odd = mk("odd size.mkv", *T, "testsrc2=size=853x481:rate=25", "-t", "2", "-c:v", "ffv1")
    srt = os.path.join(src_dir, "subs.srt")
    with open(srt, "w") as f:
        f.write("1\n00:00:00,000 --> 00:00:02,000\nHello\n")
    subs = os.path.join(src_dir, "two audio + subs.mkv")
    subprocess.run([ff, "-y", "-loglevel", "error", *T, "testsrc2=size=640x360:rate=25", *T,
                    "sine=frequency=440", *T, "sine=frequency=660", "-i", srt, "-t", "3",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s", "-c:v", "libx264",
                    "-preset", "ultrafast", "-c:a", "aac", "-c:s", "srt", subs], check=True)
    long_clip = mk("long.mp4", *T, "testsrc2=size=1920x1080:rate=30", "-t", "60", "-c:v", "libx264",
                   "-preset", "ultrafast", "-pix_fmt", "yuv420p")
    os.makedirs(os.path.join(src_dir, "A"))
    os.makedirs(os.path.join(src_dir, "B"))
    same_a = os.path.join(src_dir, "A", "clip.mp4")
    same_b = os.path.join(src_dir, "B", "clip.mp4")
    shutil.copy(normal, same_a)
    shutil.copy(normal, same_b)

    # ---------- driving the tab like a person would ----------
    def target(container, v=None, a=None, q="High", res="Keep original", hw=True, folder=None):
        tab.container_box.current(tab.container_keys.index(container))
        tab._on_container()
        if v:
            tab.vcodec_var.set(ct.VIDEO_CODECS[v][0])
            tab._on_codec()
        if a:
            tab.acodec_var.set(ct.AUDIO_CODECS[a][0])
        tab.quality_var.set(q)
        tab.res_var.set(res)
        tab.hw_var.set(hw)
        tab.same_var.set(folder is None)
        if folder:
            tab.folder_var.set(folder)
        pump(0.1)

    def convert(paths, cancel_after=None, timeout=240):
        tab._clear()
        tab.add_paths(paths)
        pump(0.2)
        tab._start()
        t0 = time.time()
        while time.time() - t0 < timeout:
            pump(0.2)
            if cancel_after is not None and time.time() - t0 > cancel_after and not tab.cancel:
                tab._cancel()
            if not (tab.worker and tab.worker.is_alive()):
                pump(0.5)
                break
        rows = []
        for iid in tab.tree.get_children():
            tags = tab.tree.item(iid, "tags")
            rows.append((tab.tree.set(iid, "status"), tags[0] if tags else None))
        return rows, time.time() - t0

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"error: {e}"
        results.append((name, ok, detail))
        print(f"converter test: {name}: {'OK' if ok else 'FAILED'} - {detail}", flush=True)

    def t_basic():
        target("mp4", "h264", "aac")
        rows, secs = convert([normal])
        out = rows[0][1]
        v, dur, s = video(out) if out else ({}, 0, [])
        has_a = any(x.get("codec_type") == "audio" for x in s)
        ok = out and v.get("codec_name") == "h264" and abs(dur - 3) < 0.3 and has_a
        return ok, f"{rows[0][0]}; {v.get('codec_name')} {v.get('width')}x{v.get('height')}, {dur:.1f} s, sound {has_a}, {secs:.1f} s"
    check("MP4 -> MP4 H.264 (hardware)", t_basic)

    def t_vp9():
        target("mp4", "h264", "aac")
        rows, secs = convert([vp9])
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("height") == 1080 and abs(dur - 3) < 0.3
        return ok, f"{rows[0][0]}; {v.get('codec_name')} {v.get('height')}p {dur:.1f} s in {secs:.1f} s"
    check("VP9 1080p WebM -> MP4", t_vp9)

    def t_speedups():
        saved = dict(tools._TUNE)
        tools.apply_tuning({"hw_decode": True, "prio_speed": True})   # as if they measured faster
        try:
            target("mp4", "h264", "aac", q="Balanced")
            rows, secs = convert([vp9])
        finally:
            tools._TUNE.update(saved)
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("height") == 1080 and abs(dur - 3) < 0.3
        return ok, (f"{rows[0][0]}; {dur:.1f} s in {secs:.1f} s (decode on graphics chip possible here: "
                    f"{tools.can_hw_decode(ff)}, speed-first possible: {tools.can_prio_speed(ff)})")
    check("with both speed-ups switched on, the file is still right", t_speedups)

    def t_hevc10():
        target("mp4", "h264", "aac")
        rows, _ = convert([hevc10])
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("codec_name") == "h264" and v.get("pix_fmt") == "yuv420p"
        return ok, f"{rows[0][0]}; {v.get('codec_name')} {v.get('pix_fmt')}"
    check("10-bit HEVC -> MP4 H.264 (8-bit, plays everywhere)", t_hevc10)

    def t_portrait():
        target("mp4", "h264", "aac", res="720p")
        rows, _ = convert([portrait])
        out = rows[0][1]
        v, _, _ = video(out) if out else ({}, 0, [])
        rot = [d.get("rotation") for d in v.get("side_data_list", [])] if v else []
        w, h = v.get("width"), v.get("height")
        if rot and rot[0] in (90, -90, 270, -270):
            w, h = h, w
        ok = out and (w, h) == (720, 1280)
        return ok, f"{rows[0][0]}; shows as {w}x{h} (portrait 720p should be 720x1280)"
    check("portrait phone video at 720p", t_portrait)

    def t_cover():
        target("mp4", "h264", "aac")
        rows, _ = convert([cover_first])
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        frames = int(v.get("nb_frames") or 0)
        ok = out and v.get("width") == 1280 and frames > 60
        return ok, f"{rows[0][0]}; video {v.get('width')}x{v.get('height')}, {frames} frames (the real video, not the cover picture)"
    check("file with cover art stored first", t_cover)

    def t_interlaced():
        target("mp4", "h264", "aac")
        rows, _ = convert([interlaced])
        out = rows[0][1]
        v, _, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("field_order") in (None, "progressive", "unknown")
        return ok, f"{rows[0][0]}; field order {v.get('field_order')}"
    check("old interlaced TV video gets de-interlaced", t_interlaced)

    def t_mp3():
        target("mp3", a="mp3")
        rows, _ = convert([normal])
        out = rows[0][1]
        s, dur = streams(out) if out else ([], 0)
        ok = out and out.endswith(".mp3") and [x["codec_type"] for x in s] == ["audio"] and abs(dur - 3) < 0.4
        return ok, f"{rows[0][0]}; streams {[x['codec_name'] for x in s]}, {dur:.1f} s"
    check("sound only: video -> MP3", t_mp3)

    def t_no_video():
        target("mp4", "h264", "aac")
        rows, _ = convert([song])
        status = tab.status_var.get()
        ok = rows[0][0] == "Skipped" and not rows[0][1] and "no video" in status.lower()
        return ok, f"{rows[0][0]}; message: {status[:120]}"
    check("song into a video format is skipped with a clear message", t_no_video)

    def t_copy():
        target("mkv", "copy", "copy")
        rows, secs = convert([normal])
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        ok = out and out.endswith(".mkv") and v.get("codec_name") == "h264" and secs < 5
        return ok, f"{rows[0][0]}; {v.get('codec_name')}, {secs:.1f} s (no re-encode)"
    check("'Keep original' just repackages (MP4 -> MKV)", t_copy)

    def t_odd():
        target("mp4", "h264", "aac")
        rows, _ = convert([odd])
        out = rows[0][1]
        v, _, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("width", 1) % 2 == 0 and v.get("height", 1) % 2 == 0
        return ok, f"{rows[0][0]}; 853x481 -> {v.get('width')}x{v.get('height')}"
    check("odd picture size", t_odd)

    def t_subs():
        target("mkv", "h264", "aac")
        tab.subs_var.set(True)
        rows, _ = convert([subs])
        out = rows[0][1]
        s, _ = streams(out) if out else ([], 0)
        kinds = [x["codec_type"] for x in s]
        ok = out and kinds.count("audio") == 2 and kinds.count("subtitle") == 1
        return ok, f"{rows[0][0]}; tracks {kinds}"
    check("MKV keeps both sound tracks and the subtitles", t_subs)

    def t_names():
        target("mp4", "h264", "aac", folder=out_dir)
        rows, _ = convert([same_a, same_b])
        outs = [r[1] for r in rows]
        target("mp4", "h264", "aac")
        rows2, _ = convert([normal])
        ok = (len(set(outs)) == 2 and all(o and os.path.exists(o) for o in outs)
              and rows2[0][1] and rows2[0][1] != normal and os.path.exists(normal))
        return ok, (f"two 'clip.mp4' -> {[os.path.basename(o or '') for o in outs]}; same folder: "
                    f"{os.path.basename(rows2[0][1] or '')} (original kept)")
    check("never overwrites (same names, same folder)", t_names)

    def t_cancel():
        target("mp4", "h264", "aac", q="Best", hw=False)
        before = set(os.listdir(src_dir))
        rows, secs = convert([long_clip], cancel_after=2.0)
        new = set(os.listdir(src_dir)) - before
        ok = rows[0][0] == "Cancelled" and not new
        return ok, f"{rows[0][0]} after {secs:.1f} s; files left: {sorted(new) or 'none'}"
    check("cancel stops and leaves nothing behind", t_cancel)

    def t_fallback():
        real = tools.hw_decode_args
        tools.hw_decode_args = lambda f: ["-hwaccel", "no_such_accelerator"]
        try:
            target("mp4", "h264", "aac", hw=True)
            rows, _ = convert([normal])
        finally:
            tools.hw_decode_args = real
        out = rows[0][1]
        v, dur, _ = video(out) if out else ({}, 0, [])
        ok = out and v.get("codec_name") == "h264" and abs(dur - 3) < 0.3
        return ok, f"{rows[0][0]} (hardware attempt failed on purpose, redone in software)"
    check("if the hardware fails, it redoes it in software", t_fallback)

    def t_gif():
        target("gif")
        rows, _ = convert([normal])
        out = rows[0][1]
        v, _, _ = video(out) if out else ({}, 0, [])
        ok = out and out.endswith(".gif") and v.get("codec_name") == "gif"
        return ok, f"{rows[0][0]}; {v.get('width')}x{v.get('height')}"
    check("animated GIF", t_gif)

    def t_folder():
        fold = os.path.join(work, "folder pick")
        os.makedirs(os.path.join(fold, "sub"))
        for name in ("a.mp4", "b.webm", "c.m4a", "notes.txt", "d.mp4.part"):
            shutil.copy(normal if name != "notes.txt" else srt, os.path.join(fold, name))
        shutil.copy(normal, os.path.join(fold, "sub", "e.mp4"))
        real_dir, real_ask = ct.filedialog.askdirectory, ct.messagebox.askyesno
        counts = {}
        try:
            ct.filedialog.askdirectory = lambda **k: fold
            for answer in (False, True):
                ct.messagebox.askyesno = lambda *a, ans=answer, **k: ans
                tab._clear()
                tab._add_folder()
                pump(0.3)
                counts[answer] = sorted(os.path.basename(p) for p in tab.files.values())
        finally:
            ct.filedialog.askdirectory, ct.messagebox.askyesno = real_dir, real_ask
            tab._clear()
        ok = counts[False] == ["a.mp4", "b.webm", "c.m4a"] and counts[True] == ["a.mp4", "b.webm", "c.m4a", "e.mp4"]
        return ok, f"folder only: {counts[False]}; with subfolders: {counts[True]} (notes.txt and a .part skipped)"
    check("Add folder (with and without subfolders)", t_folder)

    pump(0.5)
    if errors:
        results.append(("no errors in the window", False, errors[0][-300:]))
        print(f"converter test: no errors in the window: FAILED - {errors[0][-300:]}", flush=True)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"Converter test: {passed} of {len(results)} passed", flush=True)
    shutil.rmtree(work, ignore_errors=True)
    return 0 if passed == len(results) else 1
