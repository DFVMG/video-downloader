"""Videos: paste a link (or search) and download video or audio, with a queue,
automatic fixes for blocked sites, per-site memory and self-updating engine."""

NAME = "downloader"
TITLE = "Videos"


def create(parent, ctx):
    from media_kit.downloader.downloader import DownloaderApp
    return DownloaderApp(parent, ctx)
