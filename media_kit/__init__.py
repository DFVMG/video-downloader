"""
media_kit - the pieces of #1 Video App as plugins other Mac apps can reuse.

Each plugin is a folder with the same plug-in point:

    NAME   = "clips"           # short id other plugins use to find it
    TITLE  = "Clips"           # tab label
    def create(parent, ctx):   # build the plugin inside `parent` (a tab), return it

Plugins:
    downloader  - paste-a-link video/audio downloader (yt-dlp), queue, auto-fixes
    torrents    - torrent downloader (libtorrent)
    converter   - convert between formats and codecs (ffmpeg)
    clips       - clip list, thumbnails, built-in player with scrubbing, audio meter
    upscaler    - make videos bigger/crisper (Standard or AI)
    sorter      - identify clips & music, find duplicates, name and sort into folders
    core        - shared: settings, tool finding, app updater, leftovers clean-up, PDF export,
                  and the app shell that loads plugins into tabs

Use from another app (see PLUGINS.md):

    import media_kit
    media_kit.configure("Clip Sorter")          # before anything else: settings folder name
    from media_kit.core.shell import run_app
    run_app("Clip Sorter", ["sorter", "clips", "converter"])
"""

ALL_PLUGINS = ("downloader", "torrents", "converter", "clips", "upscaler", "sorter")


def configure(app_name: str):
    """Pick the folder (in ~/Library/Application Support) where this app keeps its
    settings and caches. Call it before importing any plugin."""
    import os
    os.environ["MEDIA_KIT_APP_NAME"] = app_name
    from media_kit.core import paths
    paths.set_app_name(app_name)
