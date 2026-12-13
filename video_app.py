"""
#1 Video App - the app itself is just a window that loads plugins from media_kit.

Videos, Torrents, Convert, Clips, Upscale and Sort are each a plugin
(media_kit/<name>/), so other apps can reuse any of them. See PLUGINS.md.

Command-line modes used by the build:
    --selftest [--youtube]   check bundled tools and each plugin's core functions
    --uitest                 open the window with every plugin and use the Sort tab
    --update-now             end-to-end test of the in-app updater
    --uitest-each            open each plugin ALONE in its own window and exercise it
    --test-downloader        the Videos plugin alone, downloading from a practice website
    --test-converter         the Convert plugin alone, converting practice files
    --only NAME[,NAME]       run just those plugins (used by the Plugins menu's
                             "Open by itself"; keeps its own separate settings)
"""

import os
import sys
import time

import media_kit

ONLY = None
if "--only" in sys.argv:                     # a plugin opened by itself, for testing
    i = sys.argv.index("--only")
    ONLY = [n for n in (sys.argv[i + 1] if i + 1 < len(sys.argv) else "").split(",") if n]
# keep the existing settings folder; a plugin opened by itself gets its own
media_kit.configure("#1 Video App Plugin Test" if ONLY else "Video Downloader")

import tkinter as tk  # noqa: E402
from media_kit.core.shell import AppShell, run_app  # noqa: E402
from media_kit.core.tools import find_ffmpeg  # noqa: E402

APP_TITLE = "#1 Video App"
PLUGINS = ["downloader", "torrents", "converter", "clips", "upscaler", "sorter"]


def open_by_itself(name: str):
    """Start a second copy of the app showing only one plugin (Plugins menu)."""
    import subprocess as sp
    sp.Popen(_self_cmd("--only", name), start_new_session=True)


def add_plugin_menu(root, shell):
    """Menu bar: Plugins > Open by itself > <each plugin>."""
    import importlib
    bar = tk.Menu(root)
    menu = tk.Menu(bar, tearoff=False)
    solo = tk.Menu(menu, tearoff=False)
    for name in PLUGINS:
        try:
            title = getattr(importlib.import_module(f"media_kit.{name}"), "TITLE", name.title())
        except Exception:  # noqa: BLE001
            title = name.title()
        solo.add_command(label=f"{title}  ({name})", command=lambda n=name: open_by_itself(n))
    menu.add_cascade(label="Open by itself (for testing)", menu=solo)
    bar.add_cascade(label="Plugins", menu=menu)
    root.config(menu=bar)


def _self_cmd(*args) -> list[str]:
    """Command that starts this app again (packaged app or the script)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, os.path.abspath(__file__), *args]


def uitest_each() -> int:
    """Open every plugin ALONE - each in a fresh copy of the app, like another app
    using just that plugin - and exercise it. Catches hidden dependencies between plugins."""
    import subprocess as sp
    failed = []
    for name in PLUGINS:
        err = ""
        try:
            r = sp.run(_self_cmd("--uitest-one", name), capture_output=True, text=True, timeout=240)
            out, err, rc = r.stdout.strip(), r.stderr or "", r.returncode
        except sp.TimeoutExpired as e:
            got = e.stdout or ""
            out = (got.decode("utf-8", "replace") if isinstance(got, bytes) else got).strip() + "\n(timed out)"
            rc = -1
        lines = [l for l in out.splitlines() if l.strip()]
        print("\n".join(lines) if lines else f"{name} alone: FAILED - no report (exit code {rc})", flush=True)
        if rc != 0 or not any(l.startswith(f"{name} alone: OK") for l in lines):
            failed.append(name)
            for l in err.strip().splitlines()[-6:]:
                print("      |", l[:200], flush=True)
    print("Plugins alone:", "OK" if not failed else f"FAILED {failed}", flush=True)
    return 1 if failed else 0


def uitest_one(name: str):
    """One plugin alone in this window; print a one-line report, then exit at once
    (so background threads can't trip over a closing window)."""
    import subprocess as sp
    import tempfile
    import traceback
    ff = find_ffmpeg()
    t = tempfile.mkdtemp()
    clip = os.path.join(t, "solo test.mp4")
    sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", clip], check=True)
    errors, note = [], ""
    root = tk.Tk()
    root.report_callback_exception = lambda *exc: errors.append("".join(traceback.format_exception(*exc))[-400:])

    def pump(secs=1.0):
        end = time.time() + secs
        while time.time() < end:
            root.update()
            time.sleep(0.05)

    try:
        shell = AppShell(root, f"{name} alone", [name])
        pump(1.0)
        p = shell.ctx.get(name)
        if p is None:
            raise RuntimeError("didn't start (see its tab)")
        if name == "downloader":
            note = f"download folder {p.folder_var.get()!r}"
        elif name == "torrents":
            note = "engine ready" if getattr(p, "engine", None) else "no torrent engine"
            if not getattr(p, "engine", None):
                errors.append("torrent engine missing")
        elif name == "converter":
            p.add_paths([clip])
            pump(0.5)
            note = f"{len(p.files)} file added"
            if len(p.files) != 1:
                errors.append("add file")
        elif name == "clips":
            p.show_folder(t)
            pump(3.0)
            note = (f"{len(p.tree.get_children())} clip listed; Convert/Upscale buttons "
                    f"{'hidden' if not p.send_to_convert and not p.send_to_upscale else 'SHOWN'}")
            if not p.tree.get_children():
                errors.append("clip not listed")
            if p.send_to_convert or p.send_to_upscale:
                errors.append("buttons for missing plugins")
        elif name == "upscaler":
            p.add_paths([clip])
            p._preview()
            for _ in range(200):
                pump(0.1)
                if p._imgs or "Couldn't" in p.prev_note.get():
                    break
            note = f"{len(p.files)} clip, preview {'shown' if p._imgs else 'MISSING: ' + p.prev_note.get()}"
            if not p.files or not p._imgs:
                errors.append("preview")
        elif name == "sorter":
            p.folder_var.set(t)
            p.start()
            for _ in range(600):
                pump(0.05)
                if not p.busy and p.items and not any(c.get("pending") for c in p.items.values()):
                    break
            pump(1.0)
            note = (f"{len(p.items)} clip identified, {len(p.tiles)} thumbnail; Open-in-Clips "
                    f"{'off' if not p.open_in_clips else 'ON'}")
            if not p.items or p.open_in_clips:
                errors.append("identify / open-in-clips")
        pump(0.5)
        shell.ctx.shutdown()
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
    print(f"{name} alone: {'OK' if not errors else 'FAILED'} - {note}", flush=True)
    for e in errors:
        print("      " + e.replace(chr(10), chr(10) + "      "), flush=True)
    os._exit(1 if errors else 0)


def main():
    if "--update-now" in sys.argv:          # used by the build's end-to-end update test
        from media_kit.core import app_update
        rel = app_update.check()
        if not rel:
            print("update test: no newer version found")
            sys.exit(2)
        print(f"update test: installed build {app_update.build_info().get('build')} -> "
              f"downloading build {rel['build']}")
        new_app = app_update.download_and_verify(rel)
        print("update test: downloaded and verified", new_app)
        app_update.install_and_relaunch(new_app)
        print("update test: handed off to the swap helper; quitting")
        os._exit(0)
    if "--selftest" in sys.argv:            # used by the build to check bundling
        from media_kit.downloader import downloader as dl
        from media_kit.torrents.torrent_tab import selftest
        print(f"video engine: yt-dlp {dl.engine_version()} ({dl.ENGINE_SOURCE}); ffmpeg: {find_ffmpeg()}")
        disguise = dl.DownloaderApp._with_browser_disguise({})
        print(f"browser disguise for 403 retries: {'OK' if disguise else 'NOT AVAILABLE'}")
        deno_ver = ""
        if dl.DENO:
            try:
                import subprocess as _sp
                deno_ver = _sp.run([dl.DENO, "--version"], capture_output=True, text=True,
                                   timeout=60).stdout.splitlines()[0]
            except Exception as _e:  # noqa: BLE001
                deno_ver = f"won't run: {_e}"
        try:
            import yt_dlp_ejs  # noqa: F401
            ejs = "bundled"
        except Exception:  # noqa: BLE001
            ejs = "MISSING"
        print(f"YouTube helper: deno {dl.DENO or 'MISSING'} ({deno_ver}); challenge scripts (yt-dlp-ejs): {ejs}")
        if "--youtube" in sys.argv:
            try:
                with dl.yt_dlp.YoutubeDL({"quiet": True, "skip_download": True,
                                       "js_runtimes": {"deno": {"path": dl.DENO}} if dl.DENO else None}) as ydl:
                    info = ydl.extract_info("https://www.youtube.com/watch?v=jNQXAC9IVRw", download=False)
                print(f"YouTube test: OK - {len(info.get('formats') or [])} formats, "
                      f"best {max((f.get('height') or 0) for f in info.get('formats') or [{}])}p")
            except Exception as _e:  # noqa: BLE001
                print(f"YouTube test: couldn't check from this machine ({str(_e)[:200]})")
        print(f"auto 403 fixes: browsers found on this Mac = {dl.installed_browsers() or 'none'}; "
              f"engine reload available = {callable(dl.reload_engine)}")
        rc = selftest()
        from media_kit.converter import convert_tab as ct
        import subprocess as sp
        import tempfile
        ff = find_ffmpeg()
        support = ct.load_support()
        print(f"converter: {len(ct.available_encoders(ff))} encoders; support table "
              f"{'bundled' if support else 'MISSING'}")
        t = tempfile.mkdtemp()
        src = os.path.join(t, "s.mkv")
        sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
                "-f", "lavfi", "-i", "sine", "-t", "1", "-c:v", "ffv1", "-c:a", "pcm_s16le", src], check=True)
        fp = os.path.join(os.path.dirname(ff), "ffprobe")
        info = ct.probe(fp, src)
        for cont, vc, ac in (("mp4", "h264", "aac"), ("mov", "prores", "pcm16"), ("mp3", "copy", "mp3")):
            cmd = ct.build_command(ff, src, os.path.join(t, "o." + cont), cont, vc, ac, 2, 0, 0, True,
                                   ct.available_encoders(ff), info)
            ok, err = ct.run_ffmpeg(cmd, info["duration"])
            print(f"converter {cont}/{vc}/{ac}: {'OK' if ok else 'FAILED ' + err[-200:]}")
            rc |= 0 if ok else 1
        # Speed: the same 1080p VP9 video to H.264 three ways (informational, plus a check
        # that the faster way still makes a good file)
        try:
            from media_kit.core.tools import hw_decode_args, vt_speed_args
            big = os.path.join(t, "speed.webm")
            sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30",
                    "-t", "8", "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
                    "-b:v", "4M", big], check=True)
            binfo = ct.probe(fp, big)
            encs = ct.available_encoders(ff)
            new_cmd = ct.build_command(ff, big, os.path.join(t, "fast.mp4"), "mp4", "h264", "aac", 2, 0, 0,
                                       True, encs, binfo)
            old_cmd, skip = [], 0
            for a in new_cmd:                      # the same command without the two speed-ups
                if skip:
                    skip -= 1
                elif a in ("-hwaccel", "-prio_speed"):
                    skip = 1
                else:
                    old_cmd.append(a)
            old_cmd[old_cmd.index(os.path.join(t, "fast.mp4"))] = os.path.join(t, "old.mp4")
            sw_cmd = ct.build_command(ff, big, os.path.join(t, "sw.mp4"), "mp4", "h264", "aac", 2, 0, 0,
                                      False, encs, binfo)
            times = {}
            for label, cmd, out in (("all on the processor", sw_cmd, "sw.mp4"),
                                    ("hardware encode (before)", old_cmd, "old.mp4"),
                                    ("hardware decode+encode, speed first (now)", new_cmd, "fast.mp4")):
                t0 = time.time()
                ok, err = ct.run_ffmpeg(cmd, binfo["duration"])
                o = ct.probe(fp, os.path.join(t, out)) if ok else {}
                good = ok and abs((o.get("duration") or 0) - 8) < 0.5 and o.get("height") == 1080
                times[label] = time.time() - t0
                print(f"convert speed - {label}: {times[label]:.1f} s {'OK' if good else 'FAILED ' + err[-160:]}")
                if label.endswith("(now)"):
                    rc |= 0 if good else 1
            print(f"convert speed - decode on graphics chip available: {bool(hw_decode_args(ff))}; "
                  f"speed-first switch available: {bool(vt_speed_args(ff, 'h264_videotoolbox'))}")
        except Exception as e:  # noqa: BLE001
            print(f"convert speed - couldn't measure: {e}")
        from media_kit.clips import clips_tab
        ffplay = os.path.join(os.path.dirname(ff), "ffplay")
        print(f"clip player (ffplay): {'OK' if os.path.exists(ffplay) else 'MISSING'}")
        thumb = clips_tab.make_thumbnail(ff, src, os.path.getmtime(src), 1.0)
        found = clips_tab.scan_folder(t)
        okclips = bool(thumb) and any(c["name"] == "s.mkv" for c in found)
        print(f"clips viewer: {'OK' if okclips else 'FAILED'} (thumbnail + folder scan)")
        rc |= 0 if okclips else 1
        from media_kit.core.pdf_export import text_to_pdf
        pdf = os.path.join(t, "log.pdf")
        pages = text_to_pdf("→ test line ✓\n" * 200, pdf, "Self-test log")
        with open(pdf, "rb") as fh:
            okpdf = fh.read(5) == b"%PDF-" and pages >= 2
        print(f"log PDF export: {'OK' if okpdf else 'FAILED'} ({pages} pages)")
        rc |= 0 if okpdf else 1
        from media_kit.upscaler import upscale_tab
        rc |= 1 if upscale_tab.selftest(ff) else 0
        from media_kit.sorter import sort_tab
        rc |= 1 if sort_tab.selftest(ff) else 0
        sys.exit(rc if support else 1)
    if "--test-converter" in sys.argv:      # the Convert plugin alone, with practice files
        from media_kit.converter import e2e_test as conv_test
        os._exit(conv_test.run(APP_TITLE))
    if "--test-downloader" in sys.argv:     # the Videos plugin alone, against a practice website
        from media_kit.downloader import e2e_test
        rc = e2e_test.run(APP_TITLE)
        os._exit(rc)
    if "--uitest-one" in sys.argv:          # one plugin alone (started by --uitest-each)
        uitest_one(sys.argv[sys.argv.index("--uitest-one") + 1])
    if "--uitest-each" in sys.argv:         # used by the build: every plugin on its own
        sys.exit(uitest_each())
    if "--uitest" in sys.argv:              # used by the build: open every tab and use the Sort tab
        root = tk.Tk()
        app = AppShell(root, APP_TITLE, PLUGINS)
        root.update()
        problems = [n for n in PLUGINS
                    if not getattr(app, n, None)]
        if not problems:
            from media_kit.sorter import sort_tab
            import subprocess as sp
            import tempfile
            ff = find_ffmpeg()
            t = tempfile.mkdtemp()
            src = os.path.join(t, "ui test.mp4")
            sp.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                    "-t", "3", "-pix_fmt", "yuv420p", src], check=True)
            st = app.sorter
            info = sort_tab.identify(ff, st.ffprobe, st.helper, src)
            st.items = {"x1": info, "x2": dict(info, path=src, name="copy.mp4")}
            sort_tab.group_duplicates(list(st.items.values()))
            st._refresh_filters()
            st._populate()
            st.tree.selection_set(("x1",))
            st._show()
            root.update()
            for _ in range(20):
                root.update()
                time.sleep(0.1)
            text = st.info.get("1.0", "end")
            print("Sort tab list rows:", len(st.tree.get_children()), "| filters:", len(st.show_box["values"]))
            print("Sort tab info starts:", text.splitlines()[0])
            if len(st.tree.get_children()) != 2 or "WHAT'S IN IT" not in text:
                problems.append("sort tab list")
            st.folder_var.set(t)
            st.start()
            for _ in range(600):
                root.update()
                time.sleep(0.05)
                if not st.busy and st.items and not any(c.get("pending") for c in st.items.values()):
                    break
            for _ in range(20):
                root.update()
                time.sleep(0.05)
            print("Thumbnail grid: tiles", len(st.tiles), "| pictures", len(st.gimgs), "| selected",
                  len(st.tree.selection()), "of", len(st.tree.get_children()))
            if not st.tiles or len(st.tree.selection()) != len(st.tree.get_children()) or not st.gimgs:
                problems.append("thumbnail grid")
            app.notebook.select(app.notebook.tabs()[-1])
            root.update()
            app.clips.show_folder(t)
            root.update()
        print("UI test:", "OK" if not problems else f"FAILED {problems}")
        root.destroy()
        sys.exit(1 if problems else 0)
    if ONLY:
        run_app(f"{APP_TITLE} - plugin test: {', '.join(ONLY)}", ONLY)
        return
    root = tk.Tk()
    shell = AppShell(root, APP_TITLE, PLUGINS)
    add_plugin_menu(root, shell)
    root.mainloop()


if __name__ == "__main__":
    main()
