"""
Convert tab for #1 Video App - convert video/audio files between formats
with the ffmpeg that is built into the app.

The catalog below lists every container and codec the app knows how to drive.
At startup the app asks its ffmpeg which encoders it actually has, and (in the
packaged app) also consults codec_support.json, written by the build after it
test-encoded every combination - so only combinations that really work are shown.

Run directly to test every combination:
    python convert_tab.py --matrix /path/to/ffmpeg codec_support.json
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

try:  # the UI part is optional so the matrix test can run headless
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except Exception:  # noqa: BLE001
    tk = ttk = filedialog = messagebox = None

QUALITY = ["Best", "High", "Balanced", "Small file"]

# ---------------------------------------------------------------------------
# Video codecs: id -> label, candidate ffmpeg encoders (first available wins),
# and how to apply the quality setting.
# ---------------------------------------------------------------------------
VIDEO_CODECS = {
    "copy":     ("Keep original (no re-encode, fastest)", []),
    "h264":     ("H.264 / AVC - plays everywhere", ["libx264", "h264_videotoolbox"]),
    "hevc":     ("H.265 / HEVC - smaller files", ["libx265", "hevc_videotoolbox"]),
    "av1":      ("AV1 - smallest files, newer devices", ["libsvtav1", "libaom-av1", "librav1e"]),
    "vp9":      ("VP9 - web / YouTube", ["libvpx-vp9"]),
    "vp8":      ("VP8 - older web", ["libvpx"]),
    "prores":   ("Apple ProRes - video editing", ["prores_ks", "prores"]),
    "dnxhr":    ("Avid DNxHR - video editing", ["dnxhd"]),
    "cineform": ("GoPro CineForm - video editing", ["cfhd"]),
    "mpeg4":    ("MPEG-4 Part 2 (DivX-style)", ["mpeg4"]),
    "xvid":     ("Xvid", ["libxvid"]),
    "mpeg2":    ("MPEG-2 (DVD / broadcast)", ["mpeg2video"]),
    "mpeg1":    ("MPEG-1 (VCD)", ["mpeg1video"]),
    "theora":   ("Theora", ["libtheora"]),
    "wmv2":     ("Windows Media Video 8", ["wmv2"]),
    "wmv1":     ("Windows Media Video 7", ["wmv1"]),
    "msmpeg4":  ("Microsoft MPEG-4 v3", ["msmpeg4"]),
    "flv1":     ("Sorenson Spark (Flash)", ["flv"]),
    "h263":     ("H.263 (old phones, 352x288)", ["h263"]),
    "mjpeg":    ("Motion JPEG", ["mjpeg"]),
    "jpeg2000": ("JPEG 2000", ["jpeg2000", "libopenjpeg"]),
    "hap":      ("HAP (VJ / live playback)", ["hap"]),
    "cinepak":  ("Cinepak (retro)", ["cinepak"]),
    "svq1":     ("Sorenson Video 1 (retro QuickTime)", ["svq1"]),
    "ffv1":     ("FFV1 - lossless archive", ["ffv1"]),
    "utvideo":  ("Ut Video - lossless", ["utvideo"]),
    "magicyuv": ("MagicYUV - lossless", ["magicyuv"]),
    "huffyuv":  ("HuffYUV - lossless", ["huffyuv"]),
    "ffvhuff":  ("FFmpeg HuffYUV - lossless", ["ffvhuff"]),
    "qtrle":    ("QuickTime Animation - lossless", ["qtrle"]),
    "png":      ("PNG - lossless", ["png"]),
    "rawvideo": ("Uncompressed", ["rawvideo"]),
    "gif":      ("GIF animation", ["gif"]),
    "webp":     ("Animated WebP", ["libwebp_anim", "libwebp"]),
    "apng":     ("Animated PNG", ["apng"]),
}

AUDIO_CODECS = {
    "copy":    ("Keep original (no re-encode)", []),
    "none":    ("No audio", []),
    "aac":     ("AAC - plays everywhere", ["aac_at", "libfdk_aac", "aac"]),
    "mp3":     ("MP3", ["libmp3lame", "libshine"]),
    "opus":    ("Opus - best quality per size", ["libopus", "opus"]),
    "vorbis":  ("Vorbis", ["libvorbis", "vorbis"]),
    "flac":    ("FLAC - lossless", ["flac"]),
    "alac":    ("Apple Lossless (ALAC)", ["alac"]),
    "pcm16":   ("Uncompressed 16-bit", ["pcm_s16le"]),
    "pcm24":   ("Uncompressed 24-bit", ["pcm_s24le"]),
    "ac3":     ("Dolby Digital (AC-3)", ["ac3"]),
    "eac3":    ("Dolby Digital Plus (E-AC-3)", ["eac3"]),
    "dts":     ("DTS", ["dca"]),
    "truehd":  ("Dolby TrueHD - lossless", ["truehd"]),
    "mp2":     ("MP2", ["mp2", "libtwolame"]),
    "wma":     ("Windows Media Audio", ["wmav2"]),
    "wavpack": ("WavPack - lossless", ["wavpack"]),
    "tta":     ("True Audio - lossless", ["tta"]),
    "speex":   ("Speex (speech)", ["libspeex"]),
}

V = list(VIDEO_CODECS)
ALL_AUDIO = [a for a in AUDIO_CODECS]

# Containers: ext -> (label, video codecs allowed, audio codecs allowed)
# An empty video list means audio-only output.
CONTAINERS = {
    "mp4":  ("MP4 - plays on Mac, iPhone, TV, web",
             ["copy", "h264", "hevc", "av1", "vp9", "mpeg4", "mpeg2", "mjpeg"],
             ["copy", "aac", "mp3", "alac", "flac", "opus", "ac3", "eac3", "none"]),
    "mov":  ("MOV - QuickTime / Final Cut / iMovie",
             ["copy", "h264", "hevc", "prores", "dnxhr", "cineform", "hap", "mpeg4", "mjpeg",
              "jpeg2000", "qtrle", "png", "cinepak", "svq1", "rawvideo"],
             ["copy", "aac", "alac", "pcm16", "pcm24", "mp3", "ac3", "none"]),
    "m4v":  ("M4V - Apple TV / iTunes", ["copy", "h264", "hevc"],
             ["copy", "aac", "ac3", "alac", "none"]),
    "mkv":  ("MKV - holds almost anything",
             [c for c in V if c not in ("gif", "webp", "apng", "qtrle")],   # qtrle: unreadable in MKV
             [a for a in ALL_AUDIO if a != "speex"]),
    "webm": ("WebM - web browsers", ["copy", "vp9", "vp8", "av1"],
             ["copy", "opus", "vorbis", "none"]),
    "avi":  ("AVI - older players, Windows",
             ["copy", "mpeg4", "xvid", "h264", "msmpeg4", "mjpeg", "huffyuv", "ffvhuff",
              "utvideo", "magicyuv", "ffv1", "cinepak", "rawvideo"],
             ["copy", "mp3", "ac3", "pcm16", "mp2", "aac", "none"]),
    "ts":   ("MPEG-TS - broadcast / streaming", ["copy", "h264", "hevc", "mpeg2", "av1"],
             ["copy", "aac", "mp3", "ac3", "eac3", "mp2", "opus", "dts", "none"]),
    "mpg":  ("MPEG - DVD-style", ["copy", "mpeg2", "mpeg1"],
             ["copy", "mp2", "ac3", "mp3", "none"]),
    "flv":  ("FLV - Flash video", ["copy", "h264", "flv1"], ["copy", "aac", "mp3", "none"]),
    "wmv":  ("WMV - Windows Media", ["copy", "wmv2", "wmv1", "msmpeg4"],
             ["copy", "wma", "mp3", "none"]),
    "ogv":  ("OGV - Ogg video", ["copy", "theora", "vp8"], ["copy", "vorbis", "opus", "flac", "none"]),
    "3gp":  ("3GP - old phones", ["copy", "h264", "mpeg4", "h263"], ["copy", "aac", "none"]),
    "gif":  ("GIF - animated picture (no sound)", ["gif"], []),
    "webp": ("WebP - animated picture (no sound)", ["webp"], []),
    "apng": ("APNG - animated PNG (no sound)", ["apng"], []),
    # ---- audio only ----
    "mp3":  ("MP3 - audio only", [], ["mp3"]),
    "m4a":  ("M4A - audio only (AAC or Apple Lossless)", [], ["aac", "alac", "copy"]),
    "aac":  ("AAC - audio only (raw)", [], ["aac"]),
    "flac": ("FLAC - lossless audio", [], ["flac"]),
    "wav":  ("WAV - uncompressed audio", [], ["pcm16", "pcm24"]),
    "aiff": ("AIFF - uncompressed audio (Mac)", [], ["pcm16", "pcm24"]),
    "ogg":  ("OGG - audio only", [], ["vorbis", "opus", "flac"]),
    "opus": ("Opus - audio only", [], ["opus"]),
    "wma":  ("WMA - Windows audio", [], ["wma"]),
    "ac3":  ("AC3 - Dolby Digital audio", [], ["ac3"]),
    "wv":   ("WavPack - lossless audio", [], ["wavpack"]),
    "mka":  ("MKA - audio only, any codec", [], [a for a in ALL_AUDIO if a not in ("none", "speex")]),
    "spx":  ("Speex - speech audio", [], ["speex"]),
}

RESOLUTIONS = {"Keep original": 0, "4K (2160p)": 2160, "1440p": 1440, "1080p": 1080,
               "720p": 720, "480p": 480, "360p": 360, "240p": 240}
FRAME_RATES = {"Keep original": 0, "60 fps": 60, "50 fps": 50, "30 fps": 30,
               "25 fps": 25, "24 fps": 24, "15 fps": 15}
PICTURE_FORMATS = {"gif", "webp", "apng"}
STANDARD_MPEG_FPS = (24, 25, 30, 50, 60)


# ---------------------------------------------------------------------------
# ffmpeg helpers
# ---------------------------------------------------------------------------
def available_encoders(ffmpeg: str) -> set[str]:
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                             text=True, timeout=30).stdout
    except Exception:  # noqa: BLE001
        return set()
    names = set()
    started = False
    for line in out.splitlines():
        if line.strip().startswith("------"):
            started = True
            continue
        parts = line.split()
        if started and len(parts) >= 2:
            names.add(parts[1])
    return names


def pick_encoder(codec_id: str, table: dict, encoders: set[str], prefer_hw: bool) -> str | None:
    cands = list(table[codec_id][1])
    if not prefer_hw:
        cands = [c for c in cands if "videotoolbox" not in c] + \
                [c for c in cands if "videotoolbox" in c]
    else:
        cands = [c for c in cands if "videotoolbox" in c] + \
                [c for c in cands if "videotoolbox" not in c]
    for c in cands:
        if c in encoders:
            return c
    return None


def probe(ffprobe: str, path: str) -> dict:
    info = {"duration": 0.0, "height": 0, "fps": 0.0, "vcodec": None, "acodec": None,
            "channels": 0, "has_video": False, "has_audio": False}
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height,avg_frame_rate,channels,field_order,disposition:format=duration",
             "-of", "json", path], capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out or "{}")
    except Exception:  # noqa: BLE001
        return info
    info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not info["has_video"] \
                and not (s.get("disposition") or {}).get("attached_pic"):
            info["has_video"] = True
            info["vcodec"] = s.get("codec_name")
            info["height"] = int(s.get("height") or 0)
            info["width"] = int(s.get("width") or 0)
            info["interlaced"] = (s.get("field_order") or "progressive") not in ("progressive", "unknown")
            num, _, den = (s.get("avg_frame_rate") or "0/1").partition("/")
            try:
                info["fps"] = float(num) / float(den or 1)
            except (ValueError, ZeroDivisionError):
                info["fps"] = 0.0
        elif s.get("codec_type") == "audio" and not info["has_audio"]:
            info["has_audio"] = True
            info["acodec"] = s.get("codec_name")
            info["channels"] = int(s.get("channels") or 0)
    return info


def _base_kbps(height: int) -> float:
    for h, k in ((240, 600), (360, 1200), (480, 2500), (720, 5000), (1080, 8000),
                 (1440, 16000), (2160, 35000)):
        if height <= h:
            return k
    return 60000


def video_args(enc: str, q: int, height: int, container: str) -> list[str]:
    """Encoder-specific options. q: 0=Best .. 3=Small file."""
    h = height or 1080
    kbps = lambda f=1.0: f"{int(_base_kbps(h) * (1.6, 1.0, 0.65, 0.4)[q] * f)}k"  # noqa: E731
    qscale = ["-q:v", str((2, 4, 6, 10)[q])]
    tag_hvc1 = ["-tag:v", "hvc1"] if container in ("mp4", "mov", "m4v") else []
    a = {
        "libx264": ["-preset", ("slow", "medium", "medium", "faster")[q],
                    "-crf", str((16, 19, 23, 28)[q]), "-pix_fmt", "yuv420p"],
        "h264_videotoolbox": ["-b:v", kbps(), "-allow_sw", "1", "-pix_fmt", "yuv420p"],
        "libx265": ["-preset", ("slow", "medium", "medium", "faster")[q],
                    "-crf", str((18, 22, 26, 30)[q]), "-x265-params", "log-level=error"] + tag_hvc1,
        "hevc_videotoolbox": ["-b:v", kbps(0.7), "-allow_sw", "1"] + tag_hvc1,
        "libsvtav1": ["-preset", str((5, 7, 8, 10)[q]), "-crf", str((24, 30, 35, 42)[q])],
        "libaom-av1": ["-cpu-used", "6", "-row-mt", "1", "-b:v", "0",
                       "-crf", str((24, 30, 35, 42)[q])],
        "librav1e": ["-speed", "8", "-qp", str((60, 80, 100, 130)[q])],
        "libvpx-vp9": ["-b:v", "0", "-crf", str((20, 28, 33, 40)[q]), "-row-mt", "1",
                       "-deadline", "good", "-cpu-used", str((1, 2, 3, 4)[q])],
        "libvpx": ["-b:v", kbps(1.2), "-crf", str((6, 10, 16, 24)[q]),
                   "-deadline", "good", "-cpu-used", "2"],
        "prores_ks": ["-profile:v", str((3, 2, 1, 0)[q]), "-pix_fmt", "yuv422p10le"],
        "prores": ["-profile:v", str((3, 2, 1, 0)[q]), "-pix_fmt", "yuv422p10le"],
        "dnxhd": (["-profile:v", "dnxhr_hqx", "-pix_fmt", "yuv422p10le"] if q == 0 else
                  ["-profile:v", ("", "dnxhr_hq", "dnxhr_sq", "dnxhr_lb")[q], "-pix_fmt", "yuv422p"]),
        "cfhd": ["-quality", ("film3", "film2", "film1", "medium")[q], "-pix_fmt", "yuv422p10le"],
        "mpeg4": qscale,
        "libxvid": qscale,
        "mpeg2video": qscale,
        "mpeg1video": qscale,
        "msmpeg4": qscale,
        "flv": qscale,
        "h263": qscale,
        "libtheora": ["-q:v", str((9, 7, 5, 3)[q])],
        "wmv2": ["-b:v", kbps()],
        "wmv1": ["-b:v", kbps()],
        "mjpeg": ["-q:v", str((2, 4, 7, 12)[q]), "-pix_fmt", "yuvj420p"],
        "jpeg2000": ["-q:v", str((1, 4, 8, 15)[q]), "-pix_fmt", "yuv420p"],
        "libopenjpeg": ["-compression_level", str((0, 4, 8, 12)[q])],
        "hap": ["-format", ("hap_q", "hap_q", "hap", "hap")[q]],
        "cinepak": [],
        "svq1": ["-q:v", str((2, 4, 6, 10)[q]), "-pix_fmt", "yuv410p"],
        "ffv1": ["-level", "3", "-g", "1", "-slicecrc", "1"],
        "utvideo": [],
        "magicyuv": [],
        "huffyuv": ["-pix_fmt", "yuv422p"],
        "ffvhuff": [],
        "qtrle": [],
        "png": ["-pix_fmt", "rgb24"],
        "rawvideo": ["-pix_fmt", "yuv420p"] + (["-tag:v", "2vuy", "-pix_fmt", "uyvy422"]
                                              if container == "mov" else []),
    }
    return a.get(enc, [])


def audio_args(enc: str, q: int, container: str) -> list[str]:
    br = lambda vals: ["-b:a", f"{vals[q]}k"]  # noqa: E731
    stereo = ["-ac", "2"]
    if container == "aiff" and enc.startswith("pcm_s"):
        enc = enc.replace("le", "be")
    a = {
        "aac_at": br((256, 192, 160, 128)), "libfdk_aac": br((256, 192, 160, 128)),
        "aac": br((256, 192, 160, 128)),
        "libmp3lame": br((320, 256, 192, 128)) + stereo,
        "libshine": br((320, 256, 192, 128)) + stereo,
        "libopus": br((256, 192, 128, 96)), "opus": br((256, 192, 128, 96)) + stereo + ["-strict", "-2"],
        "libvorbis": ["-q:a", str((8, 6, 5, 3)[q])], "vorbis": ["-strict", "-2"] + stereo,
        "flac": ["-compression_level", "8"],
        "ac3": br((640, 448, 384, 256)), "eac3": br((768, 640, 448, 256)),
        "dca": br((1509, 1411, 768, 640)) + ["-strict", "-2"],
        "truehd": ["-strict", "-2"],
        "mp2": br((384, 256, 224, 160)) + stereo, "libtwolame": br((384, 256, 224, 160)) + stereo,
        "wmav2": br((256, 192, 128, 96)) + stereo,
        "libspeex": ["-ar", "16000", "-ac", "1"],
    }
    return ["-c:a", enc] + a.get(enc, [])


def output_path(src: str, ext: str, folder: str | None) -> str:
    base = os.path.splitext(os.path.basename(src))[0]
    folder = folder or os.path.dirname(src)
    cand = os.path.join(folder, f"{base}.{ext}")
    n = 1
    while os.path.exists(cand) or os.path.abspath(cand) == os.path.abspath(src):
        cand = os.path.join(folder, f"{base} - converted{'' if n == 1 else ' ' + str(n)}.{ext}")
        n += 1
    return cand


def build_command(ffmpeg: str, src: str, dst: str, container: str, vcodec: str, acodec: str,
                  q: int, height: int, fps: int, prefer_hw: bool, encoders: set[str],
                  src_info: dict, keep_subs: bool = False) -> list[str]:
    """Return the ffmpeg command line. Raises ValueError with a friendly reason."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
           "-progress", "pipe:1", "-i", src]
    vlist, alist = CONTAINERS[container][1], CONTAINERS[container][2]
    audio_only = not vlist

    # ----- animated pictures -----
    if container in PICTURE_FORMATS:
        if not src_info.get("has_video"):
            raise ValueError("That file has no video to turn into an animation.")
        f = fps or (20, 15, 12, 10)[q]
        hh = height or min(src_info.get("height") or 480, (540, 480, 360, 270)[q])
        scale = f"fps={f},scale=-2:'min({hh},ih)':flags=lanczos"
        if container == "gif":
            cmd += ["-filter_complex",
                    f"[0:V:0]{scale},split[a][b];[a]palettegen=stats_mode=diff[p];"
                    f"[b][p]paletteuse=dither={'sierra2_4a' if q < 2 else 'bayer:bayer_scale=3'}",
                    "-loop", "0"]
        elif container == "webp":
            enc = pick_encoder("webp", VIDEO_CODECS, encoders, False)
            if not enc:
                raise ValueError("This app's ffmpeg can't make WebP.")
            cmd += ["-map", "0:V:0", "-vf", scale, "-c:v", enc, "-loop", "0",
                    "-quality", str((90, 80, 70, 55)[q])]
        else:
            cmd += ["-map", "0:V:0", "-vf", scale, "-c:v", "apng", "-plays", "0"]
        cmd += ["-an", dst]
        return cmd

    # ----- streams -----
    if audio_only:
        if not src_info.get("has_audio"):
            raise ValueError("That file has no audio track.")
        cmd += ["-map", "0:a:0", "-vn"]
    else:
        if not src_info.get("has_video"):
            raise ValueError("That file has no video. Pick an audio-only format instead.")
        cmd += ["-map", "0:V:0"]          # capital V: the real video, never a cover picture
        if acodec != "none" and src_info.get("has_audio"):
            cmd += ["-map", "0:a?"]
        if keep_subs and container == "mkv":
            cmd += ["-map", "0:s?", "-c:s", "copy"]

    # ----- video -----
    if not audio_only:
        if vcodec not in vlist:
            raise ValueError(f"{VIDEO_CODECS[vcodec][0]} can't go in {container.upper()}.")
        if vcodec == "copy":
            cmd += ["-c:v", "copy"]
            if src_info.get("vcodec") == "hevc" and container in ("mp4", "mov", "m4v"):
                cmd += ["-tag:v", "hvc1"]
        else:
            enc = pick_encoder(vcodec, VIDEO_CODECS, encoders, prefer_hw)
            if not enc:
                raise ValueError(f"This app's ffmpeg doesn't include {VIDEO_CODECS[vcodec][0]}.")
            filters = []
            src_h = min(src_info.get("width") or 10**6, src_info.get("height") or 0) or 0   # short side
            if src_info.get("interlaced"):
                filters.append("bwdif=mode=send_frame:parity=auto:deint=interlaced")   # 3. old TV/DVD video
            if height:
                # the size applies to the short side, so a portrait phone video at 720p
                # comes out 720 wide (not 720 tall); never enlarges
                filters.append(f"scale='if(gt(ih,iw),min({height},iw),-2)':'if(gt(ih,iw),-2,min({height},ih))'")
            out_fps = fps
            if vcodec in ("mpeg1", "mpeg2") and not out_fps:
                sf = round(src_info.get("fps") or 25)
                if sf not in STANDARD_MPEG_FPS:
                    out_fps = min(STANDARD_MPEG_FPS, key=lambda x: abs(x - sf))
            if out_fps:
                filters.append(f"fps={out_fps}")
            # Codecs that need even (or 16-aligned) dimensions
            if vcodec in ("h264", "hevc", "av1", "vp9", "vp8", "mpeg4", "xvid", "mpeg2", "mpeg1",
                          "theora", "wmv1", "wmv2", "msmpeg4", "flv1", "mjpeg", "prores",
                          "dnxhr", "cineform", "jpeg2000", "hap", "cinepak", "svq1", "huffyuv",
                          "utvideo", "magicyuv"):
                mult = 16 if vcodec in ("hap", "cineform") else (4 if vcodec in ("svq1", "cinepak") else 2)
                filters.append(f"scale=trunc(iw/{mult})*{mult}:trunc(ih/{mult})*{mult}")
            if vcodec == "h263":   # H.263 only allows a few fixed picture sizes
                filters = [f for f in filters if not f.startswith("scale")] + [
                    "scale=352:288:force_original_aspect_ratio=decrease",
                    "pad=352:288:(ow-iw)/2:(oh-ih)/2"]
                height = 288
            if filters:
                cmd += ["-vf", ",".join(filters)]
            out_h = min(height, src_h) if (height and src_h) else (height or src_h)
            cmd += ["-c:v", enc] + video_args(enc, q, out_h, container)
            if prefer_hw:
                # Speed: decode on the graphics chip too, and let Apple's encoder favour
                # speed (except at 'Best'). A failure retries everything in software.
                from media_kit.core.tools import hw_decode_args, vt_speed_args
                dec = hw_decode_args(ffmpeg)
                if dec:
                    i = cmd.index("-i")
                    cmd[i:i] = dec
                if q >= 1:
                    cmd += vt_speed_args(ffmpeg, enc)
            if vcodec == "xvid" and container == "avi":
                cmd += ["-vtag", "XVID"]

    # ----- audio -----
    if not alist:
        cmd += ["-an"]
    elif acodec == "none" or not src_info.get("has_audio"):
        if audio_only:
            raise ValueError("That file has no audio track.")
        cmd += ["-an"]
    else:
        if acodec not in alist:
            raise ValueError(f"{AUDIO_CODECS[acodec][0]} can't go in {container.upper()}.")
        if acodec == "copy":
            cmd += ["-c:a", "copy"]
        else:
            enc = pick_encoder(acodec, AUDIO_CODECS, encoders, False)
            if not enc:
                raise ValueError(f"This app's ffmpeg doesn't include {AUDIO_CODECS[acodec][0]}.")
            cmd += audio_args(enc, q, container)
            if acodec in ("ac3", "eac3", "dts") and (src_info.get("channels") or 2) > 6:
                cmd += ["-ac", "6"]

    if container in ("mp4", "mov", "m4v", "m4a", "3gp"):
        cmd += ["-movflags", "+faststart"]
    if container == "mpg":
        cmd += ["-f", "vob"]
    if container == "m4v":
        cmd += ["-f", "mp4"]
    if container == "aac":
        cmd += ["-f", "adts"]
    if container == "spx":
        cmd += ["-f", "ogg"]
    cmd += [dst]
    return cmd


def run_ffmpeg(cmd: list[str], duration: float, on_progress=None, is_cancelled=None) -> tuple[bool, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    err_chunks: list[str] = []
    t = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    t.start()
    for line in proc.stdout:  # type: ignore[union-attr]
        if is_cancelled and is_cancelled():
            proc.kill()
            break
        if line.startswith("out_time_us=") and duration and on_progress:
            try:
                on_progress(min(100.0, int(line.split("=", 1)[1]) / 1e6 / duration * 100))
            except ValueError:
                pass
    proc.wait()
    t.join(timeout=5)
    err = "".join(err_chunks).strip()
    return proc.returncode == 0, err[-600:]


# ---------------------------------------------------------------------------
# Support table (which combinations passed the build's test-encode)
# ---------------------------------------------------------------------------
def load_support() -> dict | None:
    from media_kit.core.paths import resource
    path = resource("codec_support.json")
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def supported(support: dict | None, container: str, kind: str, codec: str) -> bool:
    if codec in ("copy", "none"):
        return True
    if not support:
        return True
    return bool(support.get(container, {}).get(kind, {}).get(codec, False))


# ---------------------------------------------------------------------------
# Matrix test - run by the build (and handy locally)
# ---------------------------------------------------------------------------
def run_matrix(ffmpeg: str, out_json: str, report_txt: str | None = None) -> int:
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
    if not os.path.exists(ffprobe):
        ffprobe = shutil.which("ffprobe") or "ffprobe"
    encoders = available_encoders(ffmpeg)
    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, "source.mkv")
    subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
                    "-t", "2", "-ac", "2", "-c:v", "ffv1", "-c:a", "pcm_s16le", src], check=True)
    info = probe(ffprobe, src)
    results: dict = {}
    lines = []
    passed = failed = 0

    def attempt(container, vcodec, acodec, label):
        nonlocal passed, failed
        dst = os.path.join(tmp, f"out.{container}")
        try:
            cmd = build_command(ffmpeg, src, dst, container, vcodec, acodec, 2, 0, 0, False,
                                encoders, info)
        except ValueError as e:
            lines.append(f"  --   {label:<40} {e}")
            return False
        t0 = time.time()
        for _try in range(2):
            ok, err = run_ffmpeg(cmd, info["duration"])
            if ok:
                out = probe(ffprobe, dst)
                ok = os.path.exists(dst) and os.path.getsize(dst) > 0 and (
                    out["has_video"] or out["has_audio"])
                if not ok:
                    err = "output was empty or unreadable"
            if ok:
                break
        if os.path.exists(dst):
            os.remove(dst)
        passed += ok
        failed += not ok
        lines.append(f"  {'OK ' if ok else 'FAIL'} {label:<40} {time.time() - t0:4.1f}s"
                     + ("" if ok else f"  {err.splitlines()[-1] if err else ''}"[:140]))
        return ok

    for container, (clabel, vlist, alist) in CONTAINERS.items():
        res = {"video": {}, "audio": {}}
        lines.append(f"{container.upper()}  ({clabel})")
        default_a = next((a for a in alist if a not in ("copy", "none")), "none") if alist else "none"
        for vc in vlist:
            if vc == "copy":
                continue
            res["video"][vc] = attempt(container, vc, default_a if alist else "none",
                                       f"video {vc}")
        default_v = next((v for v in vlist if v != "copy" and res["video"].get(v)), None)
        for ac in alist:
            if ac in ("copy", "none"):
                continue
            if vlist and not default_v:
                res["audio"][ac] = False
                continue
            res["audio"][ac] = attempt(container, default_v or "copy", ac, f"audio {ac}")
        results[container] = res

    with open(out_json, "w") as f:
        json.dump(results, f, indent=1, sort_keys=True)
    summary = f"{passed} combinations passed, {failed} failed  (encoders found: {len(encoders)})"
    report = "Codec test-encode results\n" + summary + "\n\n" + "\n".join(lines) + "\n"
    if report_txt:
        with open(report_txt, "w") as f:
            f.write(report)
    print(report)
    # Core combinations the app must have
    core = [("mp4", "video", "h264"), ("mp4", "video", "hevc"), ("mp4", "audio", "aac"),
            ("mov", "video", "prores"), ("webm", "video", "vp9"), ("mkv", "video", "h264"),
            ("mp3", "audio", "mp3"), ("gif", "video", "gif"), ("wav", "audio", "pcm16")]
    missing = [c for c in core if not results.get(c[0], {}).get(c[1], {}).get(c[2])]
    if missing:
        print("MISSING CORE COMBINATIONS:", missing)
        return 1
    return 0


# ---------------------------------------------------------------------------
# The tab
# ---------------------------------------------------------------------------
class ConvertTab:
    def __init__(self, parent, ffmpeg: str | None, load_setting, save_setting):
        self.parent = parent
        self.ffmpeg = ffmpeg
        self.ffprobe = None
        if ffmpeg:
            fp = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
            self.ffprobe = fp if os.path.exists(fp) else (shutil.which("ffprobe") or fp)
        self.load_setting, self.save_setting = load_setting, save_setting
        self.encoders = available_encoders(ffmpeg) if ffmpeg else set()
        self.support = load_support()
        self.msgs: "queue.Queue[tuple]" = queue.Queue()
        self.worker = None
        self.cancel = False
        self.files: dict[str, str] = {}   # tree iid -> path
        self._build()
        if not ffmpeg:
            self._status("ffmpeg isn't available, so converting is turned off.")
            self.convert_btn.config(state="disabled")
        self.parent.after(150, self._poll)

    # ----- choices filtered to what works -----
    def _video_choices(self, container):
        return [v for v in CONTAINERS[container][1]
                if v == "copy" or (pick_encoder(v, VIDEO_CODECS, self.encoders, False)
                                   and supported(self.support, container, "video", v))]

    def _audio_choices(self, container):
        return [a for a in CONTAINERS[container][2]
                if a in ("copy", "none") or (pick_encoder(a, AUDIO_CODECS, self.encoders, False)
                                             and supported(self.support, container, "audio", a))]

    # ----- UI -----
    def _build(self):
        pad = {"padx": 10, "pady": 5}
        f = self.parent
        f.columnconfigure(1, weight=1)

        lf = ttk.Frame(f)
        lf.grid(row=0, column=0, columnspan=4, sticky="nsew", **pad)
        f.rowconfigure(0, weight=1)
        cols = ("name", "info", "status")
        self.tree = ttk.Treeview(lf, columns=cols, show="headings", height=6, selectmode="extended")
        for c, t, w in (("name", "File", 330), ("info", "Length / format", 170), ("status", "Status", 170)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, stretch=(c == "name"), anchor="w")
        sb = ttk.Scrollbar(lf, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        fb = ttk.Frame(f)
        fb.grid(row=1, column=0, columnspan=4, sticky="ew", padx=10)
        ttk.Button(fb, text="Add files…", command=self._add_files).pack(side="left")
        ttk.Button(fb, text="Add folder…", command=self._add_folder).pack(side="left", padx=(6, 0))
        ttk.Button(fb, text="Remove", command=self._remove).pack(side="left", padx=8)
        ttk.Button(fb, text="Clear list", command=self._clear).pack(side="left")
        ttk.Label(fb, text="Tip: in the file window, ⌘-click to pick several or ⌘A for all",
                  foreground="#777").pack(side="left", padx=(12, 0))

        # Containers grouped: video formats, picture formats, audio formats
        self.container_keys = list(CONTAINERS)
        self.container_labels = [f"{k.upper():5}  {CONTAINERS[k][0]}" for k in self.container_keys]
        ttk.Label(f, text="Convert to:").grid(row=2, column=0, sticky="w", **pad)
        self.container_var = tk.StringVar()
        self.container_box = ttk.Combobox(f, textvariable=self.container_var, state="readonly",
                                          values=self.container_labels, width=48, height=20)
        self.container_box.grid(row=2, column=1, columnspan=3, sticky="w", **pad)
        self.container_box.bind("<<ComboboxSelected>>", lambda e: self._on_container())

        ttk.Label(f, text="Video codec:").grid(row=3, column=0, sticky="w", **pad)
        self.vcodec_var = tk.StringVar()
        self.vcodec_box = ttk.Combobox(f, textvariable=self.vcodec_var, state="readonly", width=48, height=20)
        self.vcodec_box.grid(row=3, column=1, columnspan=3, sticky="w", **pad)
        self.vcodec_box.bind("<<ComboboxSelected>>", lambda e: self._on_codec())

        ttk.Label(f, text="Audio codec:").grid(row=4, column=0, sticky="w", **pad)
        self.acodec_var = tk.StringVar()
        self.acodec_box = ttk.Combobox(f, textvariable=self.acodec_var, state="readonly", width=48, height=20)
        self.acodec_box.grid(row=4, column=1, columnspan=3, sticky="w", **pad)
        self.acodec_box.bind("<<ComboboxSelected>>", lambda e: self._save())

        opt = ttk.Frame(f)
        opt.grid(row=5, column=0, columnspan=4, sticky="w", **pad)
        ttk.Label(opt, text="Quality:").pack(side="left")
        self.quality_var = tk.StringVar(value=self.load_setting("conv_quality", "High"))
        self.quality_box = ttk.Combobox(opt, textvariable=self.quality_var, values=QUALITY,
                                        state="readonly", width=11)
        self.quality_box.pack(side="left", padx=(4, 16))
        ttk.Label(opt, text="Size:").pack(side="left")
        self.res_var = tk.StringVar(value=self.load_setting("conv_res", "Keep original"))
        self.res_box = ttk.Combobox(opt, textvariable=self.res_var, values=list(RESOLUTIONS),
                                    state="readonly", width=13)
        self.res_box.pack(side="left", padx=(4, 16))
        ttk.Label(opt, text="Frame rate:").pack(side="left")
        self.fps_var = tk.StringVar(value=self.load_setting("conv_fps", "Keep original"))
        self.fps_box = ttk.Combobox(opt, textvariable=self.fps_var, values=list(FRAME_RATES),
                                    state="readonly", width=13)
        self.fps_box.pack(side="left", padx=4)
        for b in (self.quality_box, self.res_box, self.fps_box):
            b.bind("<<ComboboxSelected>>", lambda e: self._save())

        opt2 = ttk.Frame(f)
        opt2.grid(row=6, column=0, columnspan=4, sticky="w", **pad)
        self.hw_var = tk.BooleanVar(value=self.load_setting("conv_hw", True))
        self.hw_check = ttk.Checkbutton(opt2, text="Use the Mac's hardware encoder for H.264/H.265 (much faster)",
                                        variable=self.hw_var, command=self._save)
        self.hw_check.pack(side="left")
        self.subs_var = tk.BooleanVar(value=self.load_setting("conv_subs", True))
        self.subs_check = ttk.Checkbutton(opt2, text="Keep subtitles (MKV)", variable=self.subs_var,
                                          command=self._save)
        self.subs_check.pack(side="left", padx=16)

        ttk.Label(f, text="Save to:").grid(row=7, column=0, sticky="w", **pad)
        sv = ttk.Frame(f)
        sv.grid(row=7, column=1, columnspan=3, sticky="ew", **pad)
        self.same_var = tk.BooleanVar(value=self.load_setting("conv_same_folder", True))
        ttk.Checkbutton(sv, text="Same folder as the original", variable=self.same_var,
                        command=self._on_same).pack(side="left")
        self.folder_var = tk.StringVar(value=self.load_setting(
            "conv_folder", os.path.join(os.path.expanduser("~"), "Downloads")))
        self.folder_entry = ttk.Entry(sv, textvariable=self.folder_var, width=34)
        self.folder_entry.pack(side="left", padx=8, fill="x", expand=True)
        self.browse_btn = ttk.Button(sv, text="Browse…", command=self._browse)
        self.browse_btn.pack(side="left")

        bb = ttk.Frame(f)
        bb.grid(row=8, column=0, columnspan=4, sticky="ew", **pad)
        self.convert_btn = ttk.Button(bb, text="Convert", command=self._start)
        self.convert_btn.pack(side="left")
        self.cancel_btn = ttk.Button(bb, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=8)
        ttk.Button(bb, text="Show in Finder", command=self._reveal).pack(side="right")

        self.progress = ttk.Progressbar(f, mode="determinate", maximum=100)
        self.progress.grid(row=9, column=0, columnspan=4, sticky="ew", padx=10)
        self.status_var = tk.StringVar(value="Add one or more files, pick a format, then click Convert.")
        ttk.Label(f, textvariable=self.status_var).grid(row=10, column=0, columnspan=4,
                                                        sticky="w", padx=10, pady=(4, 8))

        saved = self.load_setting("conv_container", "mp4")
        idx = self.container_keys.index(saved) if saved in self.container_keys else 0
        self.container_box.current(idx)
        self._on_container(initial=True)
        self._on_same()

    def _status(self, t):
        self.status_var.set(t if len(t) < 130 else t[:127] + "…")

    def _container(self) -> str:
        return self.container_keys[self.container_box.current()]

    def _code_for(self, box_var, table, choices):
        label = box_var.get()
        for c in choices:
            if table[c][0] == label:
                return c
        return choices[0] if choices else "none"

    def _on_container(self, initial=False):
        c = self._container()
        vch, ach = self._video_choices(c), self._audio_choices(c)
        self._vch, self._ach = vch, ach
        self.vcodec_box.config(values=[VIDEO_CODECS[v][0] for v in vch])
        self.acodec_box.config(values=[AUDIO_CODECS[a][0] for a in ach])
        sv = self.load_setting(f"conv_v_{c}", None) if initial or True else None
        sa = self.load_setting(f"conv_a_{c}", None)
        # Sensible defaults: re-encode with the first real codec, keep audio compatible
        dv = sv if sv in vch else next((v for v in vch if v != "copy"), vch[0] if vch else None)
        da = sa if sa in ach else next((a for a in ach if a not in ("copy", "none")), ach[0] if ach else None)
        self.vcodec_var.set(VIDEO_CODECS[dv][0] if dv else "")
        self.acodec_var.set(AUDIO_CODECS[da][0] if da else "")
        self.vcodec_box.config(state="readonly" if vch else "disabled")
        self.acodec_box.config(state="readonly" if ach else "disabled")
        if not vch:
            self.vcodec_var.set("(audio-only format)")
        if not ach:
            self.acodec_var.set("(no sound in this format)")
        self.subs_check.config(state="normal" if c == "mkv" else "disabled")
        self._on_codec()
        if not initial:
            self._save()

    def _on_codec(self):
        c = self._container()
        v = self._code_for(self.vcodec_var, VIDEO_CODECS, self._vch) if self._vch else None
        picture = c in PICTURE_FORMATS
        video_reencode = bool(self._vch) and v != "copy"
        for b in (self.res_box, self.fps_box):
            b.config(state="readonly" if video_reencode or picture else "disabled")
        self.hw_check.config(state="normal" if v in ("h264", "hevc") else "disabled")
        self._save()

    def _on_same(self):
        st = "disabled" if self.same_var.get() else "normal"
        self.folder_entry.config(state=st)
        self.browse_btn.config(state=st)
        self._save()

    def _save(self):
        try:
            c = self._container()
        except Exception:  # noqa: BLE001
            return
        self.save_setting("conv_container", c)
        if getattr(self, "_vch", None):
            self.save_setting(f"conv_v_{c}", self._code_for(self.vcodec_var, VIDEO_CODECS, self._vch))
        if getattr(self, "_ach", None):
            self.save_setting(f"conv_a_{c}", self._code_for(self.acodec_var, AUDIO_CODECS, self._ach))
        self.save_setting("conv_quality", self.quality_var.get())
        self.save_setting("conv_res", self.res_var.get())
        self.save_setting("conv_fps", self.fps_var.get())
        self.save_setting("conv_hw", self.hw_var.get())
        self.save_setting("conv_subs", self.subs_var.get())
        self.save_setting("conv_same_folder", self.same_var.get())

    def _browse(self):
        d = filedialog.askdirectory(initialdir=self.folder_var.get())
        if d:
            self.folder_var.set(d)
            self.save_setting("conv_folder", d)

    # ----- file list -----
    def _add_files(self):
        self.add_paths(filedialog.askopenfilenames(
            title="Choose files to convert (⌘-click to pick several, ⌘A for all)"))

    def _add_folder(self):
        """Add every video and audio file in a folder (and, if wanted, its subfolders)."""
        from media_kit.core.tools import list_media, has_media_subfolders
        folder = filedialog.askdirectory(title="Choose a folder of clips to convert")
        if not folder:
            return
        deep = has_media_subfolders(folder) and messagebox.askyesno(
            "Convert", "This folder has subfolders with clips in them too.\n\nInclude the subfolders?")
        paths = list_media(folder, deep)
        if not paths:
            messagebox.showinfo("Convert", "No video or audio files in that folder.")
            return
        self.add_paths(paths)

    def add_paths(self, paths):
        """Add files to the conversion list (used by the Clips tab's Convert button)."""
        for p in paths:
            if p in self.files.values():
                continue
            iid = f"f{len(self.files)}_{int(time.time() * 1000)}"
            self.files[iid] = p
            info = probe(self.ffprobe, p) if self.ffprobe else {}
            dur = info.get("duration") or 0
            desc = []
            if dur:
                desc.append(time.strftime("%H:%M:%S" if dur >= 3600 else "%M:%S", time.gmtime(dur)))
            if info.get("vcodec"):
                desc.append(f"{info['vcodec']} {info.get('height') or ''}p".strip())
            elif info.get("acodec"):
                desc.append(info["acodec"])
            self.tree.insert("", "end", iid=iid,
                             values=(os.path.basename(p), "  ".join(desc) or "?", "Waiting"))

    def _remove(self):
        if self.worker and self.worker.is_alive():
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.files.pop(iid, None)

    def _clear(self):
        if self.worker and self.worker.is_alive():
            return
        for iid in list(self.files):
            self.tree.delete(iid)
        self.files.clear()

    def _reveal(self):
        sel = self.tree.selection()
        target = getattr(self, "last_output", None)
        if sel and self.files.get(sel[0]):
            tags = self.tree.item(sel[0], "tags")
            target = tags[0] if tags else self.files[sel[0]]   # converted file, else original
        if target and os.path.exists(target):
            subprocess.Popen(["open", "-R", target])

    # ----- converting -----
    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        if not self.files:
            messagebox.showinfo("Convert", "Click 'Add files…' to choose what to convert.")
            return
        c = self._container()
        job = {
            "container": c,
            "vcodec": self._code_for(self.vcodec_var, VIDEO_CODECS, self._vch) if self._vch else "copy",
            "acodec": self._code_for(self.acodec_var, AUDIO_CODECS, self._ach) if self._ach else "none",
            "q": QUALITY.index(self.quality_var.get()) if self.quality_var.get() in QUALITY else 1,
            "height": RESOLUTIONS.get(self.res_var.get(), 0),
            "fps": FRAME_RATES.get(self.fps_var.get(), 0),
            "hw": self.hw_var.get(),
            "subs": self.subs_var.get(),
            "folder": None if self.same_var.get() else self.folder_var.get(),
        }
        if job["folder"]:
            os.makedirs(job["folder"], exist_ok=True)
        items = [(iid, self.files[iid]) for iid in self.tree.get_children() if iid in self.files]
        self.cancel = False
        self.convert_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.worker = threading.Thread(target=self._run, args=(items, job), daemon=True)
        self.worker.start()

    def _cancel(self):
        self.cancel = True
        self._status("Cancelling…")

    def _run(self, items, job):
        done = failed = 0
        for n, (iid, src) in enumerate(items, 1):
            if self.cancel:
                break
            self.msgs.put(("row", iid, "Converting…"))
            info = probe(self.ffprobe, src)
            dst = output_path(src, job["container"], job["folder"])
            try:
                cmd = build_command(self.ffmpeg, src, dst, job["container"], job["vcodec"],
                                    job["acodec"], job["q"], job["height"], job["fps"], job["hw"],
                                    self.encoders, info, job["subs"])
            except ValueError as e:
                self.msgs.put(("row", iid, "Skipped"))
                self.msgs.put(("status", f"{os.path.basename(src)}: {e}"))
                failed += 1
                continue

            def prog(p, n=n):
                self.msgs.put(("progress", p, f"Converting {n} of {len(items)}… {p:5.1f}%"))

            ok, err = run_ffmpeg(cmd, info.get("duration") or 0, prog, lambda: self.cancel)
            if self.cancel:
                if os.path.exists(dst):
                    os.remove(dst)
                self.msgs.put(("row", iid, "Cancelled"))
                break
            # Hardware encoder unavailable? Retry once in software.
            if not ok and job["hw"] and "videotoolbox" in " ".join(cmd) and not self.cancel:
                cmd = build_command(self.ffmpeg, src, dst, job["container"], job["vcodec"],
                                    job["acodec"], job["q"], job["height"], job["fps"], False,
                                    self.encoders, info, job["subs"])
                ok, err = run_ffmpeg(cmd, info.get("duration") or 0, prog, lambda: self.cancel)
            if ok:
                done += 1
                self.last_output = dst
                self.msgs.put(("row", iid, "✓ " + os.path.basename(dst), dst))
            else:
                failed += 1
                if os.path.exists(dst):
                    os.remove(dst)
                self.msgs.put(("row", iid, "Failed"))
                hint = ""
                if job["vcodec"] == "copy" or job["acodec"] == "copy":
                    hint = " (Tip: 'Keep original' only works when the format allows it - pick a codec instead.)"
                last = err.splitlines()[-1] if err else "ffmpeg failed"
                self.msgs.put(("status", f"{os.path.basename(src)}: {last}{hint}"))
        summary = "Cancelled." if self.cancel else \
            f"Done - {done} converted" + (f", {failed} failed" if failed else "") + "."
        self.msgs.put(("done", summary, failed == 0))

    def _poll(self):
        try:
            while True:
                m = self.msgs.get_nowait()
                if m[0] == "row":
                    if self.tree.exists(m[1]):
                        self.tree.set(m[1], "status", m[2])
                        if len(m) > 3:
                            self.tree.item(m[1], tags=(m[3],))
                elif m[0] == "progress":
                    self.progress["value"] = m[1]
                    self._status(m[2])
                elif m[0] == "status":
                    self._status(m[1])
                elif m[0] == "done":
                    if m[2] or not self.status_var.get().endswith("…"):
                        pass
                    self.progress["value"] = 100 if m[2] else self.progress["value"]
                    if m[2] or "failed" not in m[1]:
                        self._status(m[1])
                    else:
                        self._status(m[1] + "  " + self.status_var.get())
                    self.convert_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
        except queue.Empty:
            pass
        self.parent.after(150, self._poll)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--matrix":
        sys.exit(run_matrix(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None))
    print(__doc__)
