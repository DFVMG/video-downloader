"""Upscale: make videos bigger and crisper - Standard (filters) or AI (Real-ESRGAN)."""

NAME = "upscaler"
TITLE = "Upscale"


def create(parent, ctx):
    import os
    from media_kit.upscaler.upscale_tab import UpscaleTab
    tab = UpscaleTab(parent, ctx.ffmpeg, ctx.load_setting, ctx.save_setting)

    def finished(path):
        clips = ctx.get("clips")
        if clips:
            clips.refresh(os.path.dirname(path))
    tab.on_finished = finished
    tab.is_busy = lambda: bool(getattr(tab, "worker", None) and tab.worker.is_alive())
    return tab
