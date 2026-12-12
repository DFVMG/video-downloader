"""Sort: identify clips and music, find duplicates, name and sort them into folders."""

NAME = "sorter"
TITLE = "Sort"


def create(parent, ctx):
    import os
    from media_kit.sorter.sort_tab import SortTab

    def open_in_clips(path):
        clips = ctx.get("clips")
        if clips:
            ctx.show("clips")
            if os.path.isdir(path):
                clips.show_folder(path)
            else:
                clips.show_path(path)

    def clips_folder():
        clips, dl = ctx.get("clips"), ctx.get("downloader")
        if clips:
            return clips.folder_var.get()
        if dl:
            return dl.folder_var.get()
        return ctx.load_setting("clips_folder", os.path.expanduser("~/Downloads"))

    def sorted_done():
        clips = ctx.get("clips")
        if clips:
            clips.refresh()

    return SortTab(parent, ctx.ffmpeg, ctx.load_setting, ctx.save_setting,
                   open_in_clips if ctx.has("clips") else None, clips_folder, sorted_done)
