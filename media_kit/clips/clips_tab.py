"""
Clips tab for #1 Video App - browse and watch downloaded videos.

Lists the video/audio files in a folder with thumbnails, length, resolution,
size and date; shows a large preview of the selected clip; plays clips in the
built-in player (ffplay, which handles every format the app makes, including
MKV and WebM), or in QuickTime; and can rename, convert, reveal or trash them.
"""

import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog
except Exception:  # noqa: BLE001 - allows headless tests
    tk = ttk = filedialog = messagebox = simpledialog = None

try:
    from PIL import Image, ImageDraw, ImageTk
except Exception:  # noqa: BLE001
    Image = ImageDraw = ImageTk = None

from media_kit.core.paths import APP_SUPPORT  # noqa: E402 - per-app folder (media_kit.configure)
THUMB_DIR = os.path.join(APP_SUPPORT, "thumbnails")
DEFAULT_FOLDER = os.path.join(os.path.expanduser("~"), "Downloads")

# Every format the app downloads or converts to, plus other common ones
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".mts", ".m2ts", ".mpg", ".mpeg",
             ".m2v", ".vob", ".flv", ".f4v", ".wmv", ".asf", ".ogv", ".3gp", ".3g2", ".gif", ".apng",
             ".webp", ".mxf", ".dv", ".divx", ".rm", ".rmvb", ".mod", ".tod", ".y4m", ".nut"}
AUDIO_EXT = {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".wav", ".aiff", ".aif", ".caf", ".ogg", ".oga",
             ".opus", ".wma", ".ac3", ".eac3", ".dts", ".mp2", ".wv", ".mka", ".spx", ".ape", ".amr",
             ".au", ".tta"}
QUICKTIME_OK = {".mp4", ".mov", ".m4v", ".mp3", ".m4a", ".aac", ".wav", ".aiff"}
SMALL, LARGE = (112, 63), (560, 315)       # list thumbnail, viewer
MAX_FILES = 3000


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_len(secs: float) -> str:
    if not secs:
        return ""
    secs = int(round(secs))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def scan_folder(folder: str, recursive: bool = False) -> list[dict]:
    """Media files in `folder` (newest first), skipping partial downloads."""
    out = []
    try:
        if recursive:
            walker = ((root, files) for root, dirs, files in os.walk(folder)
                      if not any(p.startswith(".") for p in os.path.relpath(root, folder).split(os.sep)
                                 if p != "."))
        else:
            walker = [(folder, os.listdir(folder))]
        for root, files in walker:
            for name in files:
                ext = os.path.splitext(name)[1].lower()
                if ext not in VIDEO_EXT and ext not in AUDIO_EXT:
                    continue
                # skip hidden files and unfinished downloads
                if name.startswith(".") or name.endswith((".part", ".ytdl", ".temp")) \
                        or ".part-Frag" in name or ".temp." in name:
                    continue
                path = os.path.join(root, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                out.append({"path": path, "name": name, "size": st.st_size, "mtime": st.st_mtime,
                            "audio_only": ext in AUDIO_EXT})
                if len(out) >= MAX_FILES:
                    break
            if len(out) >= MAX_FILES:
                break
    except OSError:
        pass
    out.sort(key=lambda c: c["mtime"], reverse=True)
    return out


def probe(ffprobe: str, path: str) -> dict:
    info = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": ""}
    try:
        r = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,width,height,disposition:format=duration",
                            "-of", "json", path], capture_output=True, text=True, timeout=30)
        data = json.loads(r.stdout or "{}")
    except Exception:  # noqa: BLE001
        return info
    info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not info["vcodec"] \
                and not (s.get("disposition") or {}).get("attached_pic"):
            info["vcodec"] = s.get("codec_name") or ""
            info["width"], info["height"] = int(s.get("width") or 0), int(s.get("height") or 0)
        elif s.get("codec_type") == "audio" and not info["acodec"]:
            info["acodec"] = s.get("codec_name") or ""
    return info


def thumb_path(path: str, mtime: float) -> str:
    key = hashlib.sha1(f"{path}|{mtime}|{LARGE[0]}x{LARGE[1]}".encode()).hexdigest()[:20]
    return os.path.join(THUMB_DIR, key + ".jpg")


def make_thumbnail(ffmpeg: str, path: str, mtime: float, duration: float) -> str | None:
    """A viewer-sized frame from ~10% into the clip (cached). None for audio/unreadable."""
    out = thumb_path(path, mtime)
    if os.path.exists(out):
        return out
    os.makedirs(THUMB_DIR, exist_ok=True)
    at = max(0.0, min(duration * 0.1, max(duration - 0.5, 0))) if duration else 1.0
    W, H = LARGE
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,"
          f"crop='min(iw,{W})':'min(ih,{H})',"          # rounding can overshoot by a pixel
          f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=0x1c1c1e")
    for seek in (at, 0.0):
        try:
            subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{seek:.2f}",
                            "-i", path, "-frames:v", "1", "-vf", vf, "-q:v", "4", out],
                           capture_output=True, timeout=40)
        except Exception:  # noqa: BLE001
            pass
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return out
    return None


def placeholder(size, audio: bool):
    """Grey tile with a play or note symbol, for audio files and while thumbnails load."""
    img = Image.new("RGB", size, (44, 44, 46))
    d = ImageDraw.Draw(img)
    w, h = size
    c = (150, 150, 155)
    if audio:
        r = h // 7
        d.ellipse([w // 2 - r * 2, h // 2, w // 2, h // 2 + r * 2 - 2], fill=c)
        d.rectangle([w // 2 - 3, h // 4, w // 2, h // 2 + r], fill=c)
        d.polygon([(w // 2, h // 4), (w // 2 + r * 2, h // 4 + r), (w // 2, h // 4 + r * 2)], fill=c)
    else:
        s = h // 5
        d.polygon([(w // 2 - s // 2, h // 2 - s), (w // 2 - s // 2, h // 2 + s), (w // 2 + s, h // 2)], fill=c)
    return img


COLUMN_INFO = (("length", "Length", 62), ("res", "Size", 78), ("size", "File size", 74),
               ("date", "Date", 112))


class ClipsTab:
    COLUMNS = tuple(c for c, _, _ in COLUMN_INFO)

    def __init__(self, parent, ffmpeg: str | None, load_setting, save_setting, send_to_convert=None,
                 send_to_upscale=None):
        self.parent = parent
        self.ffmpeg = ffmpeg
        here = os.path.dirname(ffmpeg) if ffmpeg else ""
        self.ffprobe = os.path.join(here, "ffprobe") if ffmpeg else None
        if self.ffprobe and not os.path.exists(self.ffprobe):
            self.ffprobe = shutil.which("ffprobe")
        ffplay = os.path.join(here, "ffplay") if ffmpeg else ""
        self.ffplay = ffplay if ffplay and os.path.exists(ffplay) else shutil.which("ffplay")
        self.load_setting, self.save_setting = load_setting, save_setting
        self.send_to_convert = send_to_convert
        self.send_to_upscale = send_to_upscale
        self.clips: dict[str, dict] = {}          # iid -> clip
        self.images: dict[str, object] = {}       # keep PhotoImages alive
        self.msgs: "queue.Queue[tuple]" = queue.Queue()
        self.scan_gen = 0
        self.loaded_path = None
        self._dragging = False
        self._build()
        self.parent.after(150, self._poll)
        self.refresh()

    # ---------- UI ----------
    def _build(self):
        pad = {"padx": 10, "pady": 5}
        f = self.parent
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", **pad)
        ttk.Label(top, text="Folder:").pack(side="left")
        self.folder_var = tk.StringVar(value=self.load_setting("clips_folder", DEFAULT_FOLDER))
        ttk.Entry(top, textvariable=self.folder_var, width=30).pack(side="left", padx=4, fill="x", expand=True)
        ttk.Button(top, text="Choose…", command=self._choose).pack(side="left")
        self.sub_var = tk.BooleanVar(value=self.load_setting("clips_subfolders", False))
        ttk.Checkbutton(top, text="Include subfolders", variable=self.sub_var,
                        command=self._on_sub).pack(side="left", padx=10)
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="left")
        ttk.Label(top, text="Search:").pack(side="left", padx=(14, 2))
        self.search_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.search_var, width=14).pack(side="left")
        self.search_var.trace_add("write", lambda *a: self._populate())

        # list on the left, viewer on the right; drag the divider to resize
        self.panes = ttk.Panedwindow(f, orient="horizontal")
        self.panes.grid(row=1, column=0, sticky="nsew", padx=10, pady=5)
        left = ttk.Frame(self.panes)
        right = ttk.Frame(self.panes)
        self.panes.add(left, weight=1)
        self.panes.add(right, weight=0)
        self._sash_ready = False
        # Place the divider once the tab is really on screen (it measures 1 px wide while
        # hidden behind another tab), and never let the list be squeezed out of sight.
        self.panes.bind("<Configure>", lambda e: self._keep_list_visible())
        self.panes.bind("<ButtonRelease-1>", lambda e: self._save_sash())

        # --- left: column toggles + list ---
        shown = self.load_setting("clips_columns", list(self.COLUMNS))
        self.col_vars = {}
        cols = ttk.Frame(left)
        cols.pack(fill="x", pady=(0, 4))
        ttk.Label(cols, text="Show:", foreground="#666").pack(side="left")
        for c, label, _ in COLUMN_INFO:
            v = tk.BooleanVar(value=c in shown)
            self.col_vars[c] = v
            ttk.Checkbutton(cols, text=label, variable=v, command=self._apply_columns).pack(side="left", padx=(6, 0))

        style = ttk.Style()
        style.configure("Clips.Treeview", rowheight=SMALL[1] + 8)
        lf = ttk.Frame(left)
        lf.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(lf, columns=self.COLUMNS, show="tree headings",
                                 style="Clips.Treeview", selectmode="extended")
        # Column widths are remembered. No column stretches, so a divider stays exactly
        # where you drop it; if the columns get wider than the list, scroll sideways.
        widths = self.load_setting("clips_col_widths", {}) or {}
        def _w(key, default, low):
            try:
                return max(low, min(1200, int(widths.get(key, default))))
            except (TypeError, ValueError):
                return default
        self.tree.heading("#0", text="Clip", command=lambda: self._sort("name"))
        self.tree.column("#0", width=_w("#0", 250, 120), minwidth=120, stretch=False, anchor="w")
        for c, t, w in COLUMN_INFO:
            self.tree.heading(c, text=t, command=lambda c=c: self._sort(c))
            self.tree.column(c, width=_w(c, w, 40), minwidth=40, stretch=False,
                             anchor="e" if c != "date" else "w")
        self._saved_widths = self._column_widths()
        sb = ttk.Scrollbar(lf, command=self.tree.yview)
        xsb = ttk.Scrollbar(lf, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=xsb.set)
        lf.columnconfigure(0, weight=1)
        lf.rowconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<ButtonRelease-1>", lambda e: self._remember_widths(), add="+")
        self.tree.bind("<Shift-MouseWheel>",
                       lambda e: (self.tree.xview_scroll(-1 if e.delta > 0 else 1, "units"), "break")[1])
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_selected())
        self.tree.bind("<Double-1>", lambda e: self._play())
        self.tree.bind("<Return>", lambda e: self._play())
        self.tree.bind("<space>", lambda e: (self._toggle(), "break")[1])
        self.tree.bind("<Left>", lambda e: (self.player.skip(-10), "break")[1])
        self.tree.bind("<Right>", lambda e: (self.player.skip(10), "break")[1])
        self.tree.bind("f", lambda e: self._fullscreen())
        self.tree.bind("<Up>", lambda e: self._move_selection(-1))
        self.tree.bind("<Down>", lambda e: self._move_selection(1))
        # arrows also work when something else in the tab has focus (not while typing)
        top = self.parent.winfo_toplevel()
        for key, delta in (("<Up>", -1), ("<Down>", 1)):
            top.bind(key, lambda e, d=delta: self._arrow_from_anywhere(e, d), add="+")
        for key, sec in (("<Left>", -10), ("<Right>", 10)):
            top.bind(key, lambda e, t=sec: self._skip_from_anywhere(e, t), add="+")
        self._apply_columns()

        # --- right: the viewer ---
        stage = ttk.Frame(right)
        stage.pack(anchor="nw", padx=(8, 0))
        screen = tk.Frame(stage, width=LARGE[0], height=LARGE[1], background="#1c1c1e")
        screen.pack(side="left")
        screen.pack_propagate(False)
        # stereo audio meter beside the picture
        meter_canvas = tk.Canvas(stage, width=46, height=LARGE[1], background="#1c1c1e",
                                 highlightthickness=0, borderwidth=0)
        meter_canvas.pack(side="left", padx=(4, 0))
        from media_kit.clips.audio_meter import AudioMeter
        self.meter = AudioMeter(meter_canvas, LARGE[1])
        self.levels = None
        self.preview = tk.Label(screen, background="#1c1c1e", borderwidth=0)
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Button-1>", lambda e: self._toggle())
        self.preview.bind("<Double-Button-1>", lambda e: self._fullscreen())

        # timeline: full width of the viewer, then the buttons and time underneath
        self.time_var = tk.StringVar(value="0:00 / 0:00")
        self.seek_var = tk.DoubleVar(value=0.0)
        tl = ttk.Frame(right, width=LARGE[0])
        tl.pack(fill="x", padx=(8, 0), pady=(6, 0))
        self.seek = ttk.Scale(tl, from_=0, to=1, variable=self.seek_var, orient="horizontal",
                              command=self._on_drag, length=LARGE[0])
        self.seek.pack(fill="x", expand=True)
        self.seek.bind("<ButtonPress-1>", self._on_seek_press)
        self.seek.bind("<ButtonRelease-1>", self._on_seek_release)

        ctl = ttk.Frame(right)
        ctl.pack(fill="x", padx=(8, 0), pady=(2, 0))
        self.play_btn = ttk.Button(ctl, text="▶ Play", width=9, command=self._toggle)
        self.play_btn.pack(side="left")
        ttk.Label(ctl, textvariable=self.time_var, width=20, anchor="w",
                  font=("TkFixedFont", 12)).pack(side="left", padx=(10, 0))
        ttk.Button(ctl, text="⤢ Full screen", command=self._fullscreen).pack(side="right")

        info = ttk.Frame(right)
        info.pack(fill="x", padx=(8, 0))
        self.title_var = tk.StringVar(value="")
        ttk.Label(info, textvariable=self.title_var, wraplength=LARGE[0], font=("TkDefaultFont", 13, "bold"),
                  justify="left").pack(anchor="w", pady=(8, 2))
        self.detail_var = tk.StringVar(value="Pick a clip to watch it here.")
        ttk.Label(info, textvariable=self.detail_var, wraplength=LARGE[0], justify="left",
                  foreground="#666").pack(anchor="w")
        bb = ttk.Frame(info)
        bb.pack(anchor="w", pady=8, fill="x")
        self.qt_btn = ttk.Button(bb, text="Open in QuickTime", command=self._quicktime)
        self.qt_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6), pady=2)
        ttk.Button(bb, text="Show in Finder", command=self._reveal).grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=2)
        if self.send_to_convert:
            ttk.Button(bb, text="Convert…", command=self._convert).grid(row=0, column=2, sticky="ew", pady=2)
        ttk.Button(bb, text="Rename…", command=self._rename).grid(row=1, column=0, sticky="ew", padx=(0, 6), pady=2)
        ttk.Button(bb, text="Move to Trash", command=self._trash).grid(row=1, column=1, sticky="ew", padx=(0, 6), pady=2)
        if self.send_to_upscale:
            ttk.Button(bb, text="Upscale…", command=self._upscale).grid(row=1, column=2, sticky="ew", pady=2)
        for i in range(3):
            bb.columnconfigure(i, weight=1)
        ttk.Label(info, text="↑ ↓ choose a clip • Return or Space plays/pauses (or click the picture) • "
                             "drag the timeline to scrub • ← → skip 10 s • double-click or F for full "
                             "screen (Space pauses, Q or Esc closes it)",
                  wraplength=LARGE[0], foreground="#888", justify="left").pack(anchor="w")

        self.status_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.status_var, foreground="#666").grid(
            row=2, column=0, sticky="w", padx=10, pady=(0, 8))
        self.sort_key, self.sort_rev = self.load_setting("clips_sort", "date"), True
        if Image:
            self._ph_small_v = ImageTk.PhotoImage(placeholder(SMALL, False))
            self._ph_small_a = ImageTk.PhotoImage(placeholder(SMALL, True))
            self._ph_large_v = ImageTk.PhotoImage(placeholder(LARGE, False))
            self._ph_large_a = ImageTk.PhotoImage(placeholder(LARGE, True))
            self.preview.config(image=self._ph_large_v)

        from media_kit.clips.inline_player import InlinePlayer
        self.player = InlinePlayer(self.preview, self.ffmpeg, self.ffplay, LARGE,
                                   on_time=self._on_time, on_state=self._on_state)
        import atexit
        atexit.register(self.player.close)
        self.parent.after(33, self._meter_tick)

    def _meter_tick(self):
        """~30 times a second: show the sound level at the current playback position."""
        lv = None
        if self.levels is not None and self.player.state == "playing":
            lv = self.levels.at(self.player.pos)
        try:
            self.meter.feed(lv)
        except Exception:  # noqa: BLE001
            pass
        self.parent.after(33, self._meter_tick)

    LIST_MIN, VIEWER_MIN = 240, 420

    def _sash_limits(self, total: int) -> tuple[int, int]:
        lo = self.LIST_MIN
        hi = max(lo, total - self.VIEWER_MIN)
        return lo, hi

    def _keep_list_visible(self):
        try:
            total = self.panes.winfo_width()
            if total < self.LIST_MIN + self.VIEWER_MIN:   # not laid out / still hidden
                return
            lo, hi = self._sash_limits(total)
            if not self._sash_ready:
                want = self.load_setting("clips_sash", None)
                if not isinstance(want, (int, float)) or not lo <= want <= hi:
                    want = total - (LARGE[0] + 30)       # default: viewer at full size
                self.panes.sashpos(0, int(min(max(want, lo), hi)))
                self._sash_ready = True
                return
            pos = self.panes.sashpos(0)
            if pos < lo or pos > hi:
                self.panes.sashpos(0, int(min(max(pos, lo), hi)))
        except Exception:  # noqa: BLE001
            pass

    def _save_sash(self):
        try:
            total = self.panes.winfo_width()
            pos = self.panes.sashpos(0)
            lo, hi = self._sash_limits(total)
            if pos < lo or pos > hi:
                self.panes.sashpos(0, int(min(max(pos, lo), hi)))
                pos = self.panes.sashpos(0)
            if lo <= pos <= hi:
                self.save_setting("clips_sash", int(pos))
        except Exception:  # noqa: BLE001
            pass

    # ---------- keyboard ----------
    def _tab_active(self) -> bool:
        try:
            return bool(self.parent.winfo_ismapped())
        except Exception:  # noqa: BLE001
            return False

    def _typing(self, event) -> bool:
        try:
            cls = event.widget.winfo_class()
        except Exception:  # noqa: BLE001
            return False
        return cls in ("Entry", "TEntry", "Text", "Spinbox", "TSpinbox", "TCombobox")

    def _move_selection(self, delta: int):
        """Move the highlight up/down the list and load that clip into the viewer."""
        rows = self.tree.get_children()
        if not rows:
            return "break"
        sel = self.tree.selection()
        if sel and sel[0] in rows:
            i = max(0, min(len(rows) - 1, rows.index(sel[0]) + delta))
        else:
            i = 0 if delta > 0 else len(rows) - 1
        iid = rows[i]
        self.tree.selection_set((iid,))
        self.tree.focus(iid)
        self.tree.see(iid)
        self._show_selected()
        return "break"

    def _arrow_from_anywhere(self, event, delta):
        if event.widget is self.tree or not self._tab_active() or self._typing(event):
            return None
        self.tree.focus_set()
        return self._move_selection(delta)

    def _skip_from_anywhere(self, event, seconds):
        if event.widget is self.tree or not self._tab_active() or self._typing(event):
            return None
        if self.player.path:
            self.player.skip(seconds)
            return "break"
        return None

    def _column_widths(self) -> dict:
        out = {}
        for c in ("#0",) + self.COLUMNS:
            try:
                out[c] = int(self.tree.column(c, "width"))
            except Exception:  # noqa: BLE001
                pass
        return out

    def _remember_widths(self):
        """Save the column widths after a divider is dragged (only when they changed)."""
        w = self._column_widths()
        if w and w != self._saved_widths:
            self._saved_widths = w
            self.save_setting("clips_col_widths", w)

    def _apply_columns(self):
        shown = [c for c in self.COLUMNS if self.col_vars[c].get()]
        self.tree["displaycolumns"] = shown
        self.save_setting("clips_columns", shown)

    # ---------- player glue ----------
    def _on_time(self, pos, dur):
        self.time_var.set(f"{human_len(pos) or '0:00'} / {human_len(dur) or '0:00'}")
        if not self._dragging:
            self.seek.config(to=max(dur, 0.1))
            self.seek_var.set(pos)

    def _on_state(self, state):
        self.play_btn.config(text="❚❚ Pause" if state == "playing" else "▶ Play")

    def _on_seek_press(self, event):
        if not self._load_selected_into_player():
            return
        self._dragging = True
        self.player.scrub_start()

    def _on_drag(self, value):
        if self._dragging:
            v = float(value)
            self.time_var.set(f"{human_len(v) or '0:00'} / {human_len(self.player.duration) or '0:00'}")
            self.player.scrub_to(v)          # picture follows the slider

    def _on_seek_release(self, event):
        was = self._dragging
        self._dragging = False
        if was:
            self.player.scrub_end(float(self.seek_var.get()))

    def _load_selected_into_player(self) -> bool:
        """Make sure the selected clip is the one in the player. False if nothing is selected."""
        sel = self.tree.selection()
        if not sel or sel[0] not in self.clips:
            return bool(self.player.path)
        c = self.clips[sel[0]]
        if c["path"] != self.loaded_path:
            has_audio = bool(c.get("acodec")) or c["audio_only"]
            self.player.load(c["path"], c.get("duration", 0), bool(c.get("vcodec")), has_audio)
            self.loaded_path = c["path"]
            if self.levels is not None:
                self.levels.cancel()
            from media_kit.clips.audio_meter import LevelIndex
            self.levels = LevelIndex(self.ffmpeg, c["path"]) if has_audio else None
        return True

    def _toggle(self):
        if self._load_selected_into_player():
            self.player.toggle()

    def _fullscreen(self):
        if self._load_selected_into_player():
            if not self.player.fullscreen():
                self._play_external()
            else:
                self._status("Playing full screen - Space pauses, Q or Esc closes it.")

    def _status(self, t):
        self.status_var.set(t)

    def _choose(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get() or DEFAULT_FOLDER)
        if d:
            self.folder_var.set(d)
            self.save_setting("clips_folder", d)
            self.refresh()

    def _on_sub(self):
        self.save_setting("clips_subfolders", self.sub_var.get())
        self.refresh()

    # ---------- loading ----------
    def refresh(self, folder: str | None = None):
        """Rescan the folder (call after a download finishes)."""
        if folder and os.path.abspath(folder) != os.path.abspath(self.folder_var.get()):
            return
        if folder is None:
            self.player.stop()
            self.loaded_path = None
        self.scan_gen += 1
        gen = self.scan_gen
        folder = self.folder_var.get() or DEFAULT_FOLDER
        self._status("Looking for clips…")
        threading.Thread(target=self._scan_worker, args=(gen, folder, self.sub_var.get()),
                         daemon=True).start()

    def _scan_worker(self, gen, folder, recursive):
        clips = scan_folder(folder, recursive)
        self.msgs.put(("scanned", gen, folder, clips))
        for c in clips:                                    # details + thumbnails, newest first
            if gen != self.scan_gen:
                return
            if self.ffprobe:
                c.update(probe(self.ffprobe, c["path"]))
            thumb = None
            if self.ffmpeg and not c["audio_only"] and Image:
                thumb = make_thumbnail(self.ffmpeg, c["path"], c["mtime"], c.get("duration", 0))
            self.msgs.put(("detail", gen, c["path"], dict(c), thumb))
        self.msgs.put(("scan_done", gen, len(clips)))

    def _poll(self):
        try:
            for _ in range(60):
                m = self.msgs.get_nowait()
                if m[1] != self.scan_gen:
                    continue
                if m[0] == "scanned":
                    _, _, folder, clips = m
                    self.clips = {f"c{i}": c for i, c in enumerate(clips)}
                    self.by_path = {c["path"]: iid for iid, c in self.clips.items()}
                    self._populate()
                    if self._tab_active():
                        self.tree.focus_set()
                    want = getattr(self, "_pending_select", None)
                    if want and want in self.by_path and self.tree.exists(self.by_path[want]):
                        self._pending_select = None
                        self._select_iid(self.by_path[want])
                    if not clips:
                        self._status(f"No videos in {folder}. Downloads appear here when they finish.")
                elif m[0] == "detail":
                    _, _, path, c, thumb = m
                    iid = getattr(self, "by_path", {}).get(path)
                    if iid:
                        self.clips[iid].update(c)
                        if thumb and Image:
                            try:
                                big = Image.open(thumb).convert("RGB")
                                self.clips[iid]["thumb"] = thumb
                                self.images[iid + "s"] = ImageTk.PhotoImage(big.resize(SMALL, Image.LANCZOS))
                            except Exception:  # noqa: BLE001
                                pass
                        if self.tree.exists(iid):
                            self._update_row(iid)
                        if path == self.loaded_path and self.player.state == "stopped" \
                                and self.player.pos == 0:
                            self.loaded_path = None           # reload with full details
                        if iid in self.tree.selection():
                            self._show_selected()
                elif m[0] == "scan_done":
                    n = m[2]
                    total = sum(c["size"] for c in self.clips.values())
                    if n:
                        self._status(f"{n} clip{'s' if n != 1 else ''}  •  {human_size(total)}"
                                     + ("  (showing the newest 3,000)" if n >= MAX_FILES else ""))
        except queue.Empty:
            pass
        self.parent.after(150, self._poll)

    # ---------- list ----------
    def _row_values(self, c: dict):
        res = f"{c['width']}×{c['height']}" if c.get("height") else ("audio" if c["audio_only"] else "")
        return (human_len(c.get("duration", 0)), res, human_size(c["size"]),
                time.strftime("%b %-d, %-I:%M %p", time.localtime(c["mtime"])))

    def _image_for(self, iid: str):
        if not Image:
            return ""
        c = self.clips[iid]
        return self.images.get(iid + "s") or (self._ph_small_a if c["audio_only"] else self._ph_small_v)

    def _update_row(self, iid):
        c = self.clips[iid]
        self.tree.item(iid, text="  " + c["name"], image=self._image_for(iid), values=self._row_values(c))

    def _sorted_ids(self):
        key = {"name": lambda i: self.clips[i]["name"].lower(),
               "length": lambda i: self.clips[i].get("duration", 0),
               "res": lambda i: self.clips[i].get("height", 0),
               "size": lambda i: self.clips[i]["size"],
               "date": lambda i: self.clips[i]["mtime"]}[self.sort_key]
        rev = self.sort_rev if self.sort_key != "name" else not self.sort_rev
        return sorted(self.clips, key=key, reverse=rev)

    def _sort(self, key):
        if key == self.sort_key:
            self.sort_rev = not self.sort_rev
        else:
            self.sort_key, self.sort_rev = key, True
        self.save_setting("clips_sort", key)
        self._populate()

    def _populate(self):
        sel = set(self.tree.selection())
        q = self.search_var.get().strip().lower()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for iid in self._sorted_ids():
            c = self.clips[iid]
            if q and q not in c["name"].lower():
                continue
            self.tree.insert("", "end", iid=iid, text="  " + c["name"], image=self._image_for(iid),
                             values=self._row_values(c))
        keep = [i for i in sel if self.tree.exists(i)]
        if keep:
            self.tree.selection_set(keep)

    def _selected(self) -> list[dict]:
        return [self.clips[i] for i in self.tree.selection() if i in self.clips]

    def _show_selected(self):
        sel = self.tree.selection()
        if not sel or sel[0] not in self.clips:
            return
        c = self.clips[sel[0]]
        if c["path"] != self.loaded_path:
            self.player.stop()
            self.loaded_path = None
            self._load_selected_into_player()
        self.title_var.set(c["name"])
        bits = []
        if c.get("duration"):
            bits.append(human_len(c["duration"]))
        if c.get("height"):
            bits.append(f"{c['width']}×{c['height']}")
        codecs = " / ".join(x for x in (c.get("vcodec", "").upper(), c.get("acodec", "").upper()) if x)
        if codecs:
            bits.append(codecs)
        bits.append(human_size(c["size"]))
        bits.append(time.strftime("%b %-d, %Y %-I:%M %p", time.localtime(c["mtime"])))
        extra = "" if os.path.splitext(c["path"])[1].lower() in QUICKTIME_OK else \
            "\nQuickTime can't open this format - use Play, or convert it to MP4."
        self.detail_var.set("  •  ".join(bits) + extra)
        self.qt_btn.config(state="normal" if not extra else "disabled")
        if Image:
            img = None
            if c.get("thumb") and os.path.exists(c["thumb"]):
                try:
                    img = ImageTk.PhotoImage(Image.open(c["thumb"]).convert("RGB"))
                except Exception:  # noqa: BLE001
                    img = None
            img = img or (self._ph_large_a if c["audio_only"] else self._ph_large_v)
            self.images["preview"] = img
            if self.player.state == "stopped" and self.player.pos == 0:
                self.preview.config(image=img)

    def show_folder(self, folder: str):
        """Show a folder's clips (from the Sort tab)."""
        self.folder_var.set(folder)
        self.save_setting("clips_folder", folder)
        self.search_var.set("")
        self.refresh()

    def show_path(self, path: str):
        """Select a clip (from the Sort tab), switching folders if needed."""
        iid = getattr(self, "by_path", {}).get(path)
        if iid and self.tree.exists(iid):
            self._select_iid(iid)
            return
        if iid:                                   # hidden by the search box
            self.search_var.set("")
            if self.tree.exists(iid):
                self._select_iid(iid)
                return
        self._pending_select = path
        folder = os.path.dirname(path)
        if os.path.abspath(folder) != os.path.abspath(self.folder_var.get()) and not (
                self.sub_var.get() and os.path.abspath(path).startswith(os.path.abspath(self.folder_var.get()))):
            self.folder_var.set(folder)
            self.save_setting("clips_folder", folder)
        self.refresh()

    def _select_iid(self, iid):
        self.tree.selection_set((iid,))
        self.tree.focus(iid)
        self.tree.see(iid)
        self.tree.focus_set()
        self._show_selected()

    # ---------- actions ----------
    def _play(self):
        """Play the selected clip in the viewer."""
        if self._load_selected_into_player():
            if self.player.state != "playing":
                self.player.play()

    def _play_external(self):
        sel = self._selected()
        if not sel:
            return
        c = sel[0]
        if not os.path.exists(c["path"]):
            self._status("That file has moved or been deleted - click Refresh.")
            return
        if self.ffplay:
            cmd = [self.ffplay, "-hide_banner", "-loglevel", "error", "-autoexit",
                   "-window_title", c["name"]]
            if c["audio_only"]:
                cmd += ["-showmode", "1", "-x", "640", "-y", "200"]
            else:
                w, h = c.get("width") or 1280, c.get("height") or 720
                scale = min(1.0, 1280 / max(w, 1), 760 / max(h, 1))
                cmd += ["-x", str(int(w * scale)), "-y", str(int(h * scale))]
            subprocess.Popen(cmd + [c["path"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            self._status(f"Playing {c['name']}  -  Space pauses, F is full screen, Q closes.")
        else:
            subprocess.Popen(["open", c["path"]])

    def _quicktime(self):
        for c in self._selected()[:1]:
            subprocess.Popen(["open", "-a", "QuickTime Player", c["path"]])

    def _reveal(self):
        sel = self._selected()
        if sel:
            subprocess.Popen(["open", "-R", sel[0]["path"]])
        else:
            subprocess.Popen(["open", self.folder_var.get()])

    def _convert(self):
        sel = self._selected()
        if sel and self.send_to_convert:
            self.send_to_convert([c["path"] for c in sel])

    def _upscale(self):
        sel = self._selected()
        if sel and self.send_to_upscale:
            self.send_to_upscale([c["path"] for c in sel])

    def _rename(self):
        sel = self._selected()
        if not sel:
            return
        c = sel[0]
        base, ext = os.path.splitext(c["name"])
        new = simpledialog.askstring("Rename", "New name:", initialvalue=base, parent=self.parent)
        if not new or new.strip() == base:
            return
        new = new.strip().replace("/", "-").replace(":", "-")
        dst = os.path.join(os.path.dirname(c["path"]), new + ext)
        if os.path.exists(dst):
            messagebox.showerror("Rename", f"There's already a file called {new + ext}.")
            return
        try:
            os.rename(c["path"], dst)
        except OSError as e:
            messagebox.showerror("Rename", f"Couldn't rename it:\n{e}")
            return
        self._status(f"Renamed to {new + ext}.")
        self.refresh()

    def _trash(self):
        sel = self._selected()
        if not sel:
            return
        names = "\n".join("•  " + c["name"] for c in sel[:8]) + ("\n…" if len(sel) > 8 else "")
        if not messagebox.askyesno("Move to Trash",
                                   f"Move {len(sel)} clip{'s' if len(sel) != 1 else ''} to the Trash?\n\n"
                                   f"{names}\n\nYou can get them back from the Trash."):
            return
        failed = []
        for c in sel:
            r = subprocess.run(["osascript", "-e",
                                f'tell application "Finder" to delete POSIX file "{c["path"]}"'],
                               capture_output=True, text=True)
            if r.returncode != 0 and os.path.exists(c["path"]):
                failed.append(c["name"])
        if failed:
            messagebox.showerror("Move to Trash", "Couldn't move:\n" + "\n".join(failed[:10]))
        self._status(f"Moved {len(sel) - len(failed)} to the Trash.")
        self.refresh()
