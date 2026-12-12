"""Torrents: download several torrents at once (magnet links or .torrent files)."""

NAME = "torrents"
TITLE = "Torrents"


def create(parent, ctx):
    from media_kit.torrents.torrent_tab import TorrentTab
    tab = TorrentTab(parent, ctx.load_setting, ctx.save_setting)

    def shutdown():
        if getattr(tab, "engine", None):
            tab.engine.save()
    tab.shutdown = shutdown
    return tab
