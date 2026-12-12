# media_kit — the plugins behind #1 Video App

Every part of #1 Video App is a plugin in the `media_kit` folder. #1 Video App is
just a small starter file (`video_app.py`) that loads all of them. Any other Mac app
can load the same plugins, all of them or only a few.

## The plugins

| Plugin | Folder | Tab | What it does |
|---|---|---|---|
| `downloader` | `media_kit/downloader/` | Videos | Paste a link or search; downloads video/audio with a queue, auto-fixes for blocked sites, per-site memory, YouTube helper (Deno), self-updating engine (yt-dlp), app updater |
| `torrents` | `media_kit/torrents/` | Torrents | Several torrents at once (libtorrent) |
| `converter` | `media_kit/converter/` | Convert | Change format and codecs (ffmpeg) |
| `clips` | `media_kit/clips/` | Clips | Clip list with thumbnails, built-in player, scrubbing, full screen, audio meter, rename, trash |
| `upscaler` | `media_kit/upscaler/` | Upscale | Bigger/crisper video: Standard filters or AI (Real-ESRGAN), before/after preview |
| `sorter` | `media_kit/sorter/` | Sort | Identify clips and music, find duplicates, name and sort into folders, undo |
| `core` | `media_kit/core/` | – | Shared: settings, finding ffmpeg/Deno, the window shell, app updater, leftover clean-up, PDF export |

## Using plugins in another app

A whole app can be this short:

```python
import media_kit
media_kit.configure("Clip Sorter")      # first! names this app's settings folder

from media_kit.core.shell import run_app
run_app("Clip Sorter", ["sorter", "clips", "converter"])
```

- **Order** of the list is the order of the tabs.
- **Plugins work together automatically when both are present**: Clips shows
  *Convert…* and *Upscale…* buttons only if those plugins are loaded, and the Sort
  tab's "Open in Clips" only appears with the Clips plugin.
- **Settings** go to `~/Library/Application Support/<the name you configured>`, so
  apps don't mix their settings. #1 Video App keeps its existing folder,
  "Video Downloader".

### Packaging another app

Use the same PyInstaller command as `.github/workflows/build.yml`, with your own
`--name`, icon, bundle id and starter file. `--collect-submodules media_kit` brings
in every plugin. Only add the extra programs your plugins need:

| Plugin | Needs bundled |
|---|---|
| any video plugin | `ffmpeg`, `ffprobe` (and `ffplay` for the Clips player) |
| downloader | `yt-dlp`, `deno`, `yt-dlp-ejs`, `curl_cffi` |
| torrents | `libtorrent` |
| upscaler (AI) | `realesrgan/` folder (program + models) |
| sorter | `clip_vision` (built from `media_kit/sorter/clip_vision.swift`), `fpcalc` (music) |
| converter | `codec_support.json` (made by the build's codec test) |

To use the plugins from a different GitHub project, have its build check out this
project too (for example a second `actions/checkout` step for `DFVMG/video-downloader`)
and copy or point Python at its `media_kit` folder.

## Writing a plugin

A plugin is a folder in `media_kit/` whose `__init__.py` has:

```python
NAME = "myplugin"        # short id other plugins use
TITLE = "My Tab"         # tab label

def create(parent, ctx): # build inside `parent` (the tab), return your object
    ...
```

`ctx` (see `media_kit/core/shell.py`) gives every plugin:

| | |
|---|---|
| `ctx.app_title`, `ctx.root` | app name (for dialogs), main window |
| `ctx.ffmpeg` | path of ffmpeg, or None |
| `ctx.load_setting(key, default)` / `ctx.save_setting(key, value)` | saved settings |
| `ctx.has("clips")` | is that plugin part of this app? |
| `ctx.get("clips")` | that plugin's object (None if absent) |
| `ctx.show("clips")` | bring its tab to the front |
| `ctx.busy(but=self)` | is another plugin in the middle of work? |

Optional methods on your plugin object: `is_busy()` (asked before quitting or
updating) and `shutdown()` (save state before the app quits).

One broken plugin never stops the others: its tab shows what went wrong instead.

## Making changes

- Fix or improve a plugin in its folder; every app that loads it gets the change
  on its next build.
- Each plugin can still be tested on its own, for example
  `python -m media_kit.sorter.sort_tab --selftest /path/to/ffmpeg`.
- App-specific things (name, icon, which tabs) stay in each app's starter file.
