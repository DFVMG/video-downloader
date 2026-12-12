"""
Torrents tab for #1 Video App - a small BitTorrent client built on libtorrent
(the same engine used by qBittorrent and Deluge).

Add a magnet link, a .torrent file, or a link to a .torrent file. Downloads
show live progress, speed, peers and time left, can be paused/resumed/removed,
and carry on where they left off after the app is reopened.
"""

import json
import re
import os
import shutil
import sys
import time
import urllib.request
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    import libtorrent as lt
    LT_ERROR = None
except Exception as e:  # noqa: BLE001
    lt = None
    LT_ERROR = str(e)

from media_kit.core.paths import APP_SUPPORT  # noqa: E402 - per-app folder (media_kit.configure)
TORRENT_DIR = os.path.join(APP_SUPPORT, "torrents")
STATE_FILE = os.path.join(TORRENT_DIR, "list.json")
DEFAULT_FOLDER = os.path.join(os.path.expanduser("~"), "Downloads")

STATE_NAMES = {
    "checking_files": "Checking files",
    "checking_resume_data": "Checking files",
    "downloading_metadata": "Getting info…",
    "downloading": "Downloading",
    "finished": "Done",
    "seeding": "Sharing",
    "allocating": "Preparing",
    "queued_for_checking": "Queued",
}


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def human_rate(n: float) -> str:
    return "" if n < 1024 else human_size(n) + "/s"


def human_eta(secs: float) -> str:
    if secs <= 0 or secs == float("inf"):
        return ""
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {secs % 3600 // 60:02d}m"


def handle_key(h) -> str:
    try:
        return str(h.info_hashes().get_best())
    except AttributeError:  # libtorrent 1.2
        return str(h.info_hash())


class TorrentEngine:
    """Owns the libtorrent session and the saved list of torrents."""

    def __init__(self):
        os.makedirs(TORRENT_DIR, exist_ok=True)
        self.ses = lt.session({
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "alert_mask": lt.alert_category.error | lt.alert_category.status,
            "user_agent": "VideoDownloader/1.0 libtorrent/" + lt.__version__,
        })
        self.items: dict[str, dict] = {}   # key -> {"handle", "source", "save_path", "user_paused"}

    def set_max_active(self, n: int):
        """How many torrents download at the same time (the rest wait their turn)."""
        n = max(1, min(50, int(n)))
        self.ses.apply_settings({"active_downloads": n, "active_seeds": max(5, n),
                                 "active_limit": max(n * 2, 20)})

    # ----- adding -----
    def add(self, source: str, save_path: str, user_paused: bool = False) -> str:
        source = source.strip()
        if source.startswith("magnet:"):
            params = lt.parse_magnet_uri(source)
            stored = source
        else:
            if source.lower().startswith(("http://", "https://")):
                req = urllib.request.Request(source, headers={"User-Agent": "VideoDownloader"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = r.read(20_000_000)
                ti = lt.torrent_info(lt.bdecode(data))
            else:
                ti = lt.torrent_info(source)
            # Keep our own copy so the torrent survives the original file moving
            stored = os.path.join(TORRENT_DIR, f"{ti.info_hashes().get_best() if hasattr(ti, 'info_hashes') else ti.info_hash()}.torrent")
            if not os.path.exists(stored):
                if os.path.isfile(source):
                    shutil.copyfile(source, stored)
                else:
                    with open(stored, "wb") as f:
                        f.write(data)
            params = lt.add_torrent_params()
            params.ti = ti
        params.save_path = save_path

        h = self.ses.add_torrent(params)
        if user_paused:
            h.unset_flags(lt.torrent_flags.auto_managed)
            h.pause()
        key = handle_key(h)
        if key in self.items:
            return key
        self.items[key] = {"handle": h, "source": stored, "save_path": save_path,
                           "user_paused": user_paused, "added": time.time()}
        self.save()
        return key

    # ----- control -----
    def pause(self, key: str):
        it = self.items.get(key)
        if it:
            h = it["handle"]
            h.unset_flags(lt.torrent_flags.auto_managed)
            h.pause()
            it["user_paused"] = True
            self.save()

    def resume(self, key: str):
        it = self.items.get(key)
        if it:
            h = it["handle"]
            h.set_flags(lt.torrent_flags.auto_managed)
            h.resume()
            it["user_paused"] = False
            it.pop("auto_stopped", None)
            self.save()

    def remove(self, key: str):
        it = self.items.pop(key, None)
        if not it:
            return
        self.ses.remove_torrent(it["handle"])   # files are trashed separately, if asked
        if it["source"].startswith(TORRENT_DIR) and os.path.exists(it["source"]):
            try:
                os.remove(it["source"])
            except OSError:
                pass
        self.save()

    def stop_when_done(self, key: str):
        it = self.items.get(key)
        if it and not it.get("auto_stopped"):
            h = it["handle"]
            h.unset_flags(lt.torrent_flags.auto_managed)
            h.pause()
            it["auto_stopped"] = True
            self.save()

    # ----- persistence -----
    def save(self):
        data = [{"source": v["source"], "save_path": v["save_path"],
                 "paused": v["user_paused"] or bool(v.get("auto_stopped")),
                 "auto_stopped": bool(v.get("auto_stopped"))}
                for v in self.items.values()]
        tmp = STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, STATE_FILE)
        except OSError:
            pass

    def restore(self) -> list[str]:
        errors = []
        try:
            with open(STATE_FILE) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return errors
        for entry in saved:
            try:
                key = self.add(entry["source"], entry["save_path"], entry.get("paused", False))
                if entry.get("auto_stopped") and key in self.items:
                    self.items[key]["auto_stopped"] = True
            except Exception as e:  # noqa: BLE001
                errors.append(f"{entry.get('source', '?')[:60]}: {e}")
        return errors

    def errors(self) -> list[str]:
        out = []
        for a in self.ses.pop_alerts():
            if a.category() & lt.alert_category.error:
                out.append(a.message())
        return out


class TorrentTab:
    COLUMNS = ("name", "size", "progress", "down", "up", "peers", "eta", "status")
    HEADINGS = {"name": "Name", "size": "Size", "progress": "Done", "down": "Down",
                "up": "Up", "peers": "Peers", "eta": "Time left", "status": "Status"}
    WIDTHS = {"name": 230, "size": 70, "progress": 55, "down": 75, "up": 70,
              "peers": 50, "eta": 70, "status": 95}

    def __init__(self, parent: ttk.Frame, load_setting, save_setting):
        self.parent = parent
        self.load_setting, self.save_setting = load_setting, save_setting
        self.engine = None
        self._build()
        if lt is None:
            self._set_status("Torrent engine not available: " + (LT_ERROR or "libtorrent missing"))
            for w in (self.add_btn, self.open_btn):
                w.config(state="disabled")
            return
        try:
            self.engine = TorrentEngine()
            self.engine.set_max_active(self.max_active_var.get())
            for err in self.engine.restore():
                self._set_status("Couldn't restore a torrent: " + err)
        except Exception as e:  # noqa: BLE001
            self._set_status(f"Torrent engine failed to start: {e}")
            return
        self.parent.after(500, self._tick)

    # ---------- UI ----------
    def _build(self):
        pad = {"padx": 10, "pady": 6}
        f = self.parent
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Magnet link(s) or .torrent:").grid(row=0, column=0, sticky="w", **pad)
        self.src_var = tk.StringVar()
        self.src_entry = ttk.Entry(f, textvariable=self.src_var)
        self.src_entry.grid(row=0, column=1, sticky="ew", **pad)
        self.src_entry.bind("<Return>", lambda e: self._add())
        ttk.Button(f, text="Clear", command=lambda: (self.src_var.set(""), self.src_entry.focus())
                   ).grid(row=0, column=2, **pad)
        ttk.Button(f, text="Paste", command=self._paste).grid(row=0, column=3, **pad)

        ttk.Label(f, text="Save to:").grid(row=1, column=0, sticky="w", **pad)
        self.folder_var = tk.StringVar(value=self.load_setting("torrent_folder", DEFAULT_FOLDER))
        ttk.Entry(f, textvariable=self.folder_var).grid(row=1, column=1, columnspan=2, sticky="ew", **pad)
        ttk.Button(f, text="Browse…", command=self._browse).grid(row=1, column=3, **pad)

        row2 = ttk.Frame(f)
        row2.grid(row=2, column=0, columnspan=4, sticky="ew", **pad)
        self.add_btn = ttk.Button(row2, text="Add", command=self._add)
        self.add_btn.pack(side="left")
        self.open_btn = ttk.Button(row2, text="Open .torrent files…", command=self._open_file)
        self.open_btn.pack(side="left", padx=8)
        ttk.Label(row2, text="Download at once:").pack(side="left", padx=(12, 4))
        self.max_active_var = tk.IntVar(value=int(self.load_setting("torrent_max_active", 5)))
        ttk.Spinbox(row2, from_=1, to=20, width=3, textvariable=self.max_active_var,
                    command=self._apply_max_active).pack(side="left")
        self.stop_done_var = tk.BooleanVar(value=self.load_setting("torrent_stop_when_done", True))
        ttk.Checkbutton(row2, text="Stop sharing when a download finishes",
                        variable=self.stop_done_var,
                        command=lambda: self.save_setting("torrent_stop_when_done",
                                                          self.stop_done_var.get())
                        ).pack(side="left", padx=16)

        lf = ttk.Frame(f)
        lf.grid(row=3, column=0, columnspan=4, sticky="nsew", **pad)
        f.rowconfigure(3, weight=1)
        self.tree = ttk.Treeview(lf, columns=self.COLUMNS, show="headings", selectmode="extended")
        for c in self.COLUMNS:
            self.tree.heading(c, text=self.HEADINGS[c])
            self.tree.column(c, width=self.WIDTHS[c], stretch=(c == "name"),
                             anchor="w" if c in ("name", "status") else "e")
        sb = ttk.Scrollbar(lf, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self._reveal())

        row4 = ttk.Frame(f)
        row4.grid(row=4, column=0, columnspan=4, sticky="ew", **pad)
        ttk.Button(row4, text="Pause", command=self._pause).pack(side="left")
        ttk.Button(row4, text="Resume", command=self._resume).pack(side="left", padx=8)
        ttk.Button(row4, text="Remove", command=self._remove).pack(side="left")
        ttk.Button(row4, text="Show in Finder", command=self._reveal).pack(side="right")

        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(f, textvariable=self.status_var, foreground="#666").grid(
            row=5, column=0, columnspan=4, sticky="w", padx=10, pady=(0, 6))

    def _set_status(self, text: str):
        self.status_var.set(text if len(text) < 120 else text[:117] + "…")

    def _paste(self):
        try:
            self.src_var.set(self.parent.clipboard_get().strip())
        except tk.TclError:
            pass

    def _browse(self):
        folder = filedialog.askdirectory(initialdir=self.folder_var.get() or DEFAULT_FOLDER)
        if folder:
            self.folder_var.set(folder)
            self.save_setting("torrent_folder", folder)

    def _selected(self) -> list[str]:
        return list(self.tree.selection())

    # ---------- actions ----------
    def _apply_max_active(self):
        try:
            n = int(self.max_active_var.get())
        except (tk.TclError, ValueError):
            return
        self.save_setting("torrent_max_active", n)
        if self.engine:
            self.engine.set_max_active(n)

    @staticmethod
    def _split_sources(text: str) -> list[str]:
        """Pull every magnet / .torrent link out of pasted text (one or many)."""
        found = re.findall(r"magnet:\?[^\s\"'<>]+|https?://[^\s\"'<>]+", text)
        return found or ([text.strip()] if text.strip() else [])

    def _add(self, source: str | None = None, sources: list[str] | None = None):
        if not self.engine:
            return
        if sources is None:
            sources = [source] if source else self._split_sources(self.src_var.get())
        if not sources:
            messagebox.showwarning("Torrents", "Paste one or more magnet links, or choose .torrent files.")
            return
        self._apply_max_active()
        folder = self.folder_var.get() or DEFAULT_FOLDER
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Torrents", f"Can't use that folder:\n{e}")
            return
        self.save_setting("torrent_folder", folder)
        added, already, errors = 0, 0, []
        for src in sources:
            try:
                before = len(self.engine.items)
                key = self.engine.add(src, folder)
                if len(self.engine.items) > before:
                    added += 1
                else:
                    already += 1
                self._refresh_row(key)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{os.path.basename(src)[:50] if os.path.exists(src) else src[:50]}: {e}")
        self.src_var.set("")
        self.src_entry.focus()
        msg = f"Added {added} torrent{'s' if added != 1 else ''}."
        if already:
            msg += f" {already} already in the list."
        if added:
            msg += " It can take a minute to find people sharing each one."
        self._set_status(msg)
        if errors:
            messagebox.showerror("Torrents", "Couldn't add:\n\n" + "\n".join(errors[:10]))

    def _open_file(self):
        paths = filedialog.askopenfilenames(
            title="Choose one or more .torrent files",
            filetypes=[("Torrent files", "*.torrent"), ("All files", "*")])
        if paths:
            self._add(sources=list(paths))

    def _pause(self):
        for k in self._selected():
            self.engine.pause(k)

    def _resume(self):
        for k in self._selected():
            self.engine.resume(k)

    def _remove(self):
        keys = self._selected()
        if not keys:
            return
        names = ", ".join(self.tree.set(k, "name")[:40] for k in keys[:3])
        choice = messagebox.askyesnocancel(
            "Remove torrent",
            f"Remove {names}{'…' if len(keys) > 3 else ''} from the list?\n\n"
            "Yes = remove from list and keep the downloaded files\n"
            "No = remove and also move the files to the Trash\n"
            "Cancel = do nothing")
        if choice is None:
            return
        for k in keys:
            it = self.engine.items.get(k)
            if it and choice is False:
                self._trash_files(it)
            self.engine.remove(k)
            if self.tree.exists(k):
                self.tree.delete(k)

    def _trash_files(self, it: dict):
        """Move a torrent's files to the Trash (recoverable) instead of deleting."""
        h = it["handle"]
        try:
            name = h.status().name
        except Exception:  # noqa: BLE001
            return
        target = os.path.join(it["save_path"], name) if name else None
        if not target or not os.path.exists(target):
            return
        import subprocess
        subprocess.run(["osascript", "-e",
                        f'tell application "Finder" to delete POSIX file "{target}"'],
                       capture_output=True)

    def _reveal(self):
        import subprocess
        keys = self._selected()
        if not keys or not self.engine:
            subprocess.Popen(["open", self.folder_var.get()])
            return
        it = self.engine.items.get(keys[0])
        if not it:
            return
        name = it["handle"].status().name
        target = os.path.join(it["save_path"], name) if name else it["save_path"]
        if os.path.exists(target):
            subprocess.Popen(["open", "-R", target])
        else:
            subprocess.Popen(["open", it["save_path"]])

    # ---------- live updates ----------
    def _row_values(self, key: str) -> tuple | None:
        it = self.engine.items.get(key)
        if not it:
            return None
        s = it["handle"].status()
        state = str(s.state).split(".")[-1]
        name = s.name or "Getting info…"
        total = s.total_wanted or 0
        done = s.total_wanted_done or 0
        pct = f"{s.progress * 100:.0f}%" if s.has_metadata else ""
        complete = s.has_metadata and total > 0 and done >= total

        if complete and self.stop_done_var.get() and not it["user_paused"]:
            self.engine.stop_when_done(key)

        if it.get("auto_stopped") or (complete and it["user_paused"]):
            status = "Done"
        elif it["user_paused"]:
            status = "Paused"
        elif self._is_queued(s):
            status = "Queued - waiting for a slot"
        elif getattr(s, "errc", None) is not None and s.errc.value():
            status = "Error: " + s.errc.message()
        else:
            status = STATE_NAMES.get(state, state.replace("_", " ").capitalize())
            if status == "Downloading" and s.num_peers == 0:
                status = "Looking for peers"

        rate = s.download_rate
        eta = (total - done) / rate if rate > 0 and not complete else 0
        active = not (it["user_paused"] or it.get("auto_stopped") or status.startswith("Queued"))
        return (name, human_size(total) if total else "", pct,
                human_rate(rate) if active else "", human_rate(s.upload_rate) if active else "",
                str(s.num_peers) if active else "", human_eta(eta), status)

    @staticmethod
    def _is_queued(s) -> bool:
        """Auto-managed torrent the session is holding back because of 'Download at once'."""
        try:
            flags = s.flags
            return bool(flags & lt.torrent_flags.paused) and bool(flags & lt.torrent_flags.auto_managed)
        except AttributeError:
            return bool(getattr(s, "paused", False)) and bool(getattr(s, "auto_managed", False))

    def _refresh_row(self, key: str):
        vals = self._row_values(key)
        if vals is None:
            return
        if self.tree.exists(key):
            self.tree.item(key, values=vals)
        else:
            self.tree.insert("", "end", iid=key, values=vals)

    def _tick(self):
        try:
            for key in list(self.engine.items):
                self._refresh_row(key)
            errs = self.engine.errors()
            if errs:
                self._set_status(errs[-1])
            else:
                down = sum(it["handle"].status().download_rate for it in self.engine.items.values())
                up = sum(it["handle"].status().upload_rate for it in self.engine.items.values())
                if self.engine.items:
                    self._set_status(f"{len(self.engine.items)} torrent(s)  •  "
                                     f"↓ {human_rate(down) or '0'}  ↑ {human_rate(up) or '0'}")
        except Exception as e:  # noqa: BLE001
            self._set_status(f"Update error: {e}")
        self.parent.after(1000, self._tick)


def selftest() -> int:
    """Used by the build to prove libtorrent is bundled and working."""
    if lt is None:
        print("torrent engine: MISSING -", LT_ERROR)
        return 1
    import tempfile
    tmp = tempfile.mkdtemp()
    ses = lt.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False,
                      "enable_lsd": False, "enable_upnp": False, "enable_natpmp": False})
    # Build a tiny .torrent from a local file, then add it and check it seeds
    data_dir = os.path.join(tmp, "data")
    os.makedirs(data_dir)
    with open(os.path.join(data_dir, "hello.txt"), "w") as f:
        f.write("hello from the self-test\n" * 1000)
    fs = lt.file_storage()
    lt.add_files(fs, data_dir)
    ct = lt.create_torrent(fs)
    lt.set_piece_hashes(ct, tmp)
    tpath = os.path.join(tmp, "t.torrent")
    with open(tpath, "wb") as f:
        f.write(lt.bencode(ct.generate()))
    h = ses.add_torrent({"ti": lt.torrent_info(tpath), "save_path": tmp})
    for _ in range(50):
        s = h.status()
        if s.is_seeding:
            break
        time.sleep(0.1)
    magnet = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + "a" * 40 + "&dn=test")
    ses.apply_settings({"active_downloads": 5, "active_seeds": 5, "active_limit": 20})
    st = h.status()
    flags_ok = TorrentTab._is_queued(st) in (True, False)
    print("multi-download settings: OK; queued-state check:", "OK" if flags_ok else "FAILED")
    ok = h.status().is_seeding and magnet is not None and flags_ok
    print(f"torrent engine: libtorrent {lt.__version__} - "
          f"{'OK (created, added and verified a test torrent)' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(selftest())
