"""Convert: change a video or audio file's format and codecs (ffmpeg)."""

NAME = "converter"
TITLE = "Convert"


def create(parent, ctx):
    from media_kit.converter.convert_tab import ConvertTab
    tab = ConvertTab(parent, ctx.ffmpeg, ctx.load_setting, ctx.save_setting)
    tab.is_busy = lambda: bool(getattr(tab, "worker", None) and tab.worker.is_alive())
    return tab
