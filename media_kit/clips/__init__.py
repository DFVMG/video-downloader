"""Clips: browse a folder of clips with thumbnails, play them in a built-in player
(scrubbing, full screen, audio meter), rename, trash, send to Convert/Upscale."""

NAME = "clips"
TITLE = "Clips"


def create(parent, ctx):
    from media_kit.clips.clips_tab import ClipsTab

    def send_to(name):
        def go(paths):
            target = ctx.get(name)
            if target:
                target.add_paths(paths)
                ctx.show(name)
        return go

    return ClipsTab(parent, ctx.ffmpeg, ctx.load_setting, ctx.save_setting,
                    send_to("converter") if ctx.has("converter") else None,
                    send_to("upscaler") if ctx.has("upscaler") else None)
