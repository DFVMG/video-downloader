"""
#1 Video App - the app itself is just a window that loads plugins from media_kit.

Videos, Torrents, Convert, Clips, Upscale and Sort are each a plugin
(media_kit/<name>/), so other apps can reuse any of them. See PLUGINS.md.

Command-line modes used by the build:
    --selftest [--youtube]   check bundled tools and each plugin's core functions
    --uitest                 open the window with every plugin and use the Sort tab
    --update-now             end-to-end test of the in-app updater
"""

import os
import sys
import time

import media_kit
media_kit.configure("Video Downloader")      # keep the existing settings folder

import tkinter as tk  # noqa: E402
from media_kit.core.shell import AppShell, run_app  # noqa: E402
from media_kit.core.tools import find_ffmpeg  # noqa: E402

APP_TITLE = "#1 Video App"
PLUGINS = ["downloader", "torrents", "converter", "clips", "upscaler", "sorter"]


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
    run_app(APP_TITLE, PLUGINS)


if __name__ == "__main__":
    main()
