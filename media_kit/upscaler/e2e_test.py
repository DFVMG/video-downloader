"""
End-to-end test of the Upscale plugin ON ITS OWN, using practice files this test makes.

    "#1 Video App" --test-upscaler          (packaged app; used by the build)
    python video_app.py --test-upscaler     (from the source folder)
"""

import glob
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
    from media_kit.upscaler import upscale_tab as u

    errors: list[str] = []
    results: list[tuple[str, bool, str]] = []
    root = tk.Tk()
    root.report_callback_exception = lambda *e: errors.append("".join(traceback.format_exception(*e))[-500:])
    shell = AppShell(root, f"{app_title} - upscaler test", ["upscaler"])
    tab = shell.ctx.get("upscaler")
    if tab is None:
        print("upscaler test: FAILED - the Upscale plugin didn't start", flush=True)
        return 1
    ff, fp = tab.ffmpeg, tab.ffprobe
    d = tempfile.mkdtemp(prefix="up-test-")
    T = ["-f", "lavfi", "-i"]

    def mk(name, *args):
        path = os.path.join(d, name)
        subprocess.run([ff, "-y", "-loglevel", "error", *args, path], check=True)
        return path

    def pump(secs=0.2):
        end = time.time() + secs
        while time.time() < end:
            root.update()
            time.sleep(0.03)

    def shown(path):
        """(width, height, duration, has_sound, field_order) as a player shows it."""
        r = subprocess.run([fp, "-v", "error", "-show_entries",
                            "stream=codec_type,width,height,field_order:stream_side_data=rotation:format=duration",
                            "-of", "json", path], capture_output=True, text=True)
        j = json.loads(r.stdout or "{}")
        v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
        w, h = v.get("width"), v.get("height")
        rot = [sd.get("rotation") for sd in v.get("side_data_list", []) if "rotation" in sd]
        if rot and abs(int(float(rot[0]))) % 180 == 90:
            w, h = h, w
        snd = any(s.get("codec_type") == "audio" for s in j.get("streams", []))
        return w, h, float((j.get("format") or {}).get("duration") or 0), snd, v.get("field_order")

    # ---------- practice files ----------
    small = mk("small 360p.mp4", *T, "testsrc2=size=640x360:rate=30", *T, "sine", "-t", "2",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest")
    sd480 = mk("sd 480p.mp4", *T, "testsrc2=size=854x480:rate=30", "-t", "2", "-c:v", "libx264",
               "-pix_fmt", "yuv420p")
    land = mk("land.mp4", *T, "testsrc2=size=1920x1080:rate=30", "-t", "1", "-c:v", "libx264",
              "-pix_fmt", "yuv420p")
    phone = os.path.join(d, "phone portrait.mp4")
    if subprocess.run([ff, "-y", "-loglevel", "error", "-display_rotation", "90", "-i", land, "-c", "copy",
                       phone], capture_output=True).returncode != 0:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", land, "-c", "copy",
                        "-metadata:s:v:0", "rotate=90", phone], check=True)
    dvd = mk("dvd widescreen.mp4", *T, "testsrc2=size=720x480:rate=30", "-t", "1", "-vf", "setsar=32/27",
             "-c:v", "libx264", "-pix_fmt", "yuv420p")
    tv = mk("old tv.mp4", *T, "testsrc2=size=720x576:rate=25", "-t", "1",
            "-vf", "tinterlace=mode=interleave_top,setfield=tff", "-flags", "+ilme+ildct",
            "-c:v", "libx264", "-x264opts", "tff=1", "-pix_fmt", "yuv420p")
    song = mk("song.m4a", *T, "sine", "-t", "2", "-c:a", "aac")
    tiny = mk("tiny for ai.mp4", *T, "testsrc2=size=160x120:rate=10", "-t", "1", "-c:v", "libx264",
              "-pix_fmt", "yuv420p")
    long_clip = mk("long.mp4", *T, "testsrc2=size=1280x720:rate=30", "-t", "60", "-c:v", "libx264",
                   "-preset", "ultrafast", "-pix_fmt", "yuv420p")
    speed = mk("speed 720p.mp4", *T, "testsrc2=size=1280x720:rate=30", "-t", "5", "-c:v", "libx264",
               "-pix_fmt", "yuv420p")

    # ---------- driving the tab ----------
    label = lambda choices, key: next(n for n, k in choices if k == key)  # noqa: E731

    def settings(size, method="standard", cleanup="light", sharpen="medium", hw=True):
        tab.size_var.set(label(u.SIZES, size))
        tab.method_var.set(label(u.METHODS, method))
        tab.clean_var.set(label(u.CLEANUPS, cleanup))
        tab.sharp_var.set(label(u.SHARPENS, sharpen))
        tab.hw_var.set(hw)
        tab._refresh_rows()

    def upscale(paths, cancel_after=None, timeout=300):
        tab._clear()
        tab.add_paths(paths)
        pump(0.2)
        recs = [tab.files[i] for i in tab.tree.get_children() if i in tab.files]
        tab._start()
        t0 = time.time()
        while time.time() - t0 < timeout:
            pump(0.2)
            if cancel_after is not None and time.time() - t0 > cancel_after and not tab.cancel:
                tab._cancel()
            if not (tab.worker and tab.worker.is_alive()):
                pump(0.5)
                break
        rows = [tab.tree.set(i, "status") for i in tab.tree.get_children()]
        return rows, [r.get("output") for r in recs], time.time() - t0

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"error: {e}"
        results.append((name, ok, detail))
        print(f"upscaler test: {name}: {'OK' if ok else 'FAILED'} - {detail}", flush=True)

    def t_x2():
        settings("x2")
        rows, outs, secs = upscale([small])
        w, h, dur, snd, _ = shown(outs[0]) if outs[0] else (0, 0, 0, False, None)
        ok = (w, h) == (1280, 720) and abs(dur - 2) < 0.3 and snd
        return ok, f"{rows[0]}; 640x360 -> {w}x{h}, {dur:.1f} s, sound kept {snd}, {secs:.1f} s"
    check("2x (Standard)", t_x2)

    def t_1080():
        settings(1080)
        rows, outs, _ = upscale([sd480])
        w, h, *_ = shown(outs[0]) if outs[0] else (0, 0)
        return (w, h) == (1920, 1080), f"{rows[0]}; 854x480 -> {w}x{h}"
    check("480p -> 1080p", t_1080)

    def t_same():
        settings("same")
        rows, outs, _ = upscale([small])
        w, h, *_ = shown(outs[0]) if outs[0] else (0, 0)
        ok = (w, h) == (640, 360) and outs[0] and "enhanced" in os.path.basename(outs[0])
        return ok, f"{rows[0]}; {w}x{h}"
    check("Same size (just clean up & sharpen)", t_same)

    def t_phone():
        settings(1440)
        rows, outs, _ = upscale([phone])
        w, h, *_ = shown(outs[0]) if outs[0] else (0, 0)
        return (w, h) == (1440, 2560), f"{rows[0]}; phone video shown 1080x1920 -> {w}x{h} (should be 1440x2560)"
    check("portrait phone video stays upright, 1440p", t_phone)

    def t_dvd():
        settings(1080)
        rows, outs, _ = upscale([dvd])
        w, h, *_ = shown(outs[0]) if outs[0] else (0, 0)
        return (w, h) == (1920, 1080), f"{rows[0]}; widescreen DVD 720x480 -> {w}x{h}"
    check("widescreen DVD keeps its shape", t_dvd)

    def t_tv():
        settings(1080)
        rows, outs, _ = upscale([tv])
        *_, fo = shown(outs[0]) if outs[0] else (0, 0, 0, 0, "?")
        return fo in (None, "progressive", "unknown"), f"{rows[0]}; field order {fo}"
    check("old interlaced TV video gets de-interlaced", t_tv)

    def t_skip():
        settings(720)
        rows, outs, _ = upscale([land])
        return rows[0].startswith("Skipped") and not outs[0], f"1080p video at 720p: {rows[0]}"
    check("already bigger is skipped", t_skip)

    def t_song():
        tab._clear()
        tab.add_paths([song])
        pump(0.2)
        n = len(tab.files)
        return n == 0 and "song.m4a" in tab.status_var.get(), f"added {n}; message: {tab.status_var.get()[:80]}"
    check("a song isn't added (no video)", t_song)

    def t_preview():
        settings(1080)
        tab._clear()
        tab.add_paths([sd480])
        tab._preview()
        for _ in range(300):
            pump(0.1)
            if tab._imgs or "Couldn't" in tab.prev_note.get():
                break
        return bool(tab._imgs), f"before/after shown: {bool(tab._imgs)}; {tab.prev_note.get()[:80]}"
    check("before/after preview", t_preview)

    for method in ("ai_anime", "ai_real"):
        def t_ai(method=method):
            settings("x2", method, cleanup="off", sharpen="off")
            rows, outs, secs = upscale([tiny], timeout=600)
            w, h, dur, *_ = shown(outs[0]) if outs[0] else (0, 0, 0)
            used_ai = bool(tab.ai) and "Standard instead" not in tab.status_var.get()
            ok = (w, h) == (320, 240) and abs(dur - 1) < 0.3
            return ok, (f"{rows[0]}; 160x120 -> {w}x{h} in {secs:.1f} s; "
                        f"{'AI ran' if used_ai else 'AI not available here, Standard used'}")
        check(f"AI 2x ({'cartoons' if method == 'ai_anime' else 'real footage'})", t_ai)

    def t_cancel():
        settings(2160, cleanup="strong")
        before = set(os.listdir(d))
        rows, outs, secs = upscale([long_clip], cancel_after=3)
        new = set(os.listdir(d)) - before
        return rows[0] == "Cancelled" and not new, f"{rows[0]} after {secs:.1f} s; left behind {sorted(new) or 'nothing'}"
    check("cancel (Standard) leaves nothing", t_cancel)

    def t_cancel_ai():
        if not tab.ai:
            return True, "AI not available here - skipped"
        settings("x2", "ai_real", cleanup="off", sharpen="off")
        tmp_before = set(glob.glob(os.path.join(tempfile.gettempdir(), "upscale-*")))
        before = set(os.listdir(d))
        rows, outs, secs = upscale([long_clip], cancel_after=6)
        pump(1.0)
        new = set(os.listdir(d)) - before
        tmp_new = set(glob.glob(os.path.join(tempfile.gettempdir(), "upscale-*"))) - tmp_before
        ok = rows[0] == "Cancelled" and not new and not tmp_new
        return ok, f"{rows[0]} after {secs:.1f} s; left behind {sorted(new) or 'nothing'}; working files {sorted(tmp_new) or 'gone'}"
    check("cancel (AI) leaves nothing", t_cancel_ai)

    def t_fallback():
        real = u.video_encode_args

        def broken(encoders, h, prefer_hw=False, w=0):
            if prefer_hw:
                return ["-c:v", "h264_videotoolbox", "-no_such_option", "1"]
            return real(encoders, h, False, w)
        u.video_encode_args = broken
        try:
            settings("x2", hw=True)
            rows, outs, _ = upscale([small])
        finally:
            u.video_encode_args = real
        w, h, *_ = shown(outs[0]) if outs[0] else (0, 0)
        return (w, h) == (1280, 720), f"{rows[0]} (hardware refused on purpose, redone in software)"
    check("if the hardware encoder fails, it redoes it in software", t_fallback)

    def t_speed():
        times = {}
        for hw in (False, True):
            settings(1080, cleanup="light", sharpen="medium", hw=hw)
            rows, outs, secs = upscale([speed])
            w, h, dur, *_ = shown(outs[0]) if outs[0] else (0, 0, 0)
            times[hw] = (secs, (w, h) == (1920, 1080) and abs(dur - 5) < 0.3)
        ok = all(v[1] for v in times.values())
        return ok, (f"5 s 720p -> 1080p: software {times[False][0]:.1f} s, hardware encoder "
                    f"{times[True][0]:.1f} s ({times[False][0] / max(0.1, times[True][0]):.1f}x)")
    check("speed: hardware encoder vs software", t_speed)

    def t_names():
        settings("x2")
        _, outs1, _ = upscale([small])
        _, outs2, _ = upscale([small])
        ok = outs1[0] and outs2[0] and outs1[0] != outs2[0] and os.path.exists(outs1[0])
        return ok, f"{os.path.basename(outs1[0] or '')} / {os.path.basename(outs2[0] or '')}"
    check("never overwrites an earlier result", t_names)

    def t_folder():
        fold = os.path.join(d, "folder pick")
        os.makedirs(os.path.join(fold, "sub"))
        for name in ("a.mp4", "b.mov", "song.m4a"):
            shutil.copy(small if name != "song.m4a" else song, os.path.join(fold, name))
        shutil.copy(small, os.path.join(fold, "sub", "c.mp4"))
        real_dir, real_ask = u.filedialog.askdirectory, u.messagebox.askyesno
        got = {}
        try:
            u.filedialog.askdirectory = lambda **k: fold
            for answer in (False, True):
                u.messagebox.askyesno = lambda *a, ans=answer, **k: ans
                tab._clear()
                tab._add_folder()
                pump(0.3)
                got[answer] = sorted(os.path.basename(r["path"]) for r in tab.files.values())
        finally:
            u.filedialog.askdirectory, u.messagebox.askyesno = real_dir, real_ask
            tab._clear()
        ok = got[False] == ["a.mp4", "b.mov"] and got[True] == ["a.mp4", "b.mov", "c.mp4"]
        return ok, f"folder only: {got[False]}; with subfolders: {got[True]} (the song is left out)"
    check("Add folder (with and without subfolders)", t_folder)

    pump(0.5)
    if errors:
        results.append(("no errors in the window", False, errors[0][-300:]))
        print(f"upscaler test: no errors in the window: FAILED - {errors[0][-300:]}", flush=True)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"Upscaler test: {passed} of {len(results)} passed", flush=True)
    shutil.rmtree(d, ignore_errors=True)
    return 0 if passed == len(results) else 1
