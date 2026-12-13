"""
The app shell: a window with one tab per plugin, and the context plugins use to
reach shared things and each other.

    from media_kit.core.shell import run_app
    run_app("#1 Video App", ["downloader", "torrents", "converter", "clips", "upscaler", "sorter"])
"""

import importlib
import os
import sys

import tkinter as tk
from tkinter import ttk

from media_kit.core.settings import load_setting, save_setting
from media_kit.core.tools import find_ffmpeg


class PluginContext:
    """What every plugin gets in create(parent, ctx).

    ctx.app_title            the app's name (for dialogs)
    ctx.root                 the main window
    ctx.ffmpeg               path of ffmpeg (or None)
    ctx.load_setting(k, d)   read a saved setting
    ctx.save_setting(k, v)   save a setting
    ctx.has("clips")         is that plugin part of this app?
    ctx.get("clips")         that plugin's object once it exists (else None)
    ctx.show("clips")        bring that plugin's tab to the front
    ctx.busy(but=self)       is any other plugin in the middle of work?
    ctx.quit_for_update()    let plugins save, then quit at once (app updater)
    """

    def __init__(self, root, notebook, app_title, enabled):
        self.root = root
        self.notebook = notebook
        self.app_title = app_title
        self.enabled = list(enabled)
        self.ffmpeg = find_ffmpeg()
        self.load_setting = load_setting
        self.save_setting = save_setting
        self.plugins: dict[str, object] = {}
        self.frames: dict[str, object] = {}

    def has(self, name: str) -> bool:
        return name in self.enabled

    def get(self, name: str):
        return self.plugins.get(name)

    def show(self, name: str):
        frame = self.frames.get(name)
        if frame is not None and self.notebook is not None:
            try:
                self.notebook.select(frame)
            except tk.TclError:
                pass

    def busy(self, but=None) -> bool:
        for p in self.plugins.values():
            if p is but:
                continue
            check = getattr(p, "is_busy", None)
            try:
                if check and check():
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def shutdown(self):
        """Give every plugin a chance to save its state."""
        for p in self.plugins.values():
            stop = getattr(p, "shutdown", None)
            if stop:
                try:
                    stop()
                except Exception:  # noqa: BLE001
                    pass

    def quit_for_update(self):
        self.shutdown()
        try:
            self.root.destroy()
        finally:
            os._exit(0)


class AppShell:
    """A window that loads the given plugins, one tab each, in order.
    The plugin objects are also available as attributes (shell.clips, shell.sorter...)."""

    def __init__(self, root, app_title: str, plugin_names, size=("1100x760", (860, 560))):
        self.root = root
        root.title(app_title)
        root.geometry(size[0])
        root.minsize(*size[1])
        if sys.platform.startswith("linux"):
            try:
                ttk.Style().theme_use("clam")
            except tk.TclError:
                pass
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=8)
        self.ctx = PluginContext(root, self.notebook, app_title, plugin_names)
        for name in plugin_names:
            self._load(name)
        if any(n in plugin_names for n in ("converter", "downloader", "upscaler")):
            from media_kit.core.tools import tune_in_background
            tune_in_background(self.ctx.ffmpeg, load_setting, save_setting)
        try:
            self.notebook.select(int(load_setting("last_tab", 0) or 0))
        except (tk.TclError, ValueError):
            pass
        self.notebook.bind("<<NotebookTabChanged>>", lambda e: save_setting(
            "last_tab", self.notebook.index(self.notebook.select())))

    def _load(self, name: str):
        frame = ttk.Frame(self.notebook)
        try:
            mod = importlib.import_module(f"media_kit.{name}")
            title = getattr(mod, "TITLE", name.title())
        except Exception as e:  # noqa: BLE001
            mod, title = None, name.title()
            err = e
        self.notebook.add(frame, text=f"  {title}  ")
        self.ctx.frames[name] = frame
        try:
            if mod is None:
                raise err  # noqa: F821
            plugin = mod.create(frame, self.ctx)
            self.ctx.plugins[name] = plugin
            setattr(self, name, plugin)
        except Exception as e:  # noqa: BLE001 - one plugin must never break the others
            ttk.Label(frame, text=f"The {title} tab couldn't start:\n{e}",
                      justify="left").pack(padx=20, pady=20, anchor="w")


def run_app(app_title: str, plugin_names):
    root = tk.Tk()
    AppShell(root, app_title, plugin_names)
    root.mainloop()
