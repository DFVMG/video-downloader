"""
Upscale tab for #1 Video App - make older, low-resolution videos bigger and crisper.

Two methods:
  * Standard (fast): ffmpeg filters - deinterlace, clean up grain/blockiness,
    remove banding, enlarge with Lanczos, then contrast-adaptive sharpening.
  * AI (slow, best): Real-ESRGAN (realesrgan-ncnn-vulkan, runs on the Mac's GPU)
    redraws each frame at 2-4x, then the result is resized to the exact target.
    If the AI tool can't run on this Mac, the app falls back to Standard.

Run directly to self-test (headless):
    python upscale_tab.py --selftest /path/to/ffmpeg
"""

import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

try:  # the UI part is optional so the self-test can run headless
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
except Exception:  # noqa: BLE001
    tk = ttk = filedialog = messagebox = None

from media_kit.converter.convert_tab import available_encoders, run_ffmpeg

VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".m4v", ".avi", ".wmv", ".flv", ".webm", ".mpg", ".mpeg",
              ".ts", ".m2ts", ".mts", ".3gp", ".vob", ".ogv", ".divx", ".dv", ".asf", ".rm", ".rmvb")

SIZES = (("Same size (just clean up & sharpen)", "same"), ("2× (double the size)", "x2"), ("720p HD", 720), ("1080p Full HD", 1080),
         ("1440p", 1440), ("4K (2160p)", 2160))
METHODS = (("Standard (fast)", "standard"),
           ("AI – real footage (slow, best)", "ai_real"),
           ("AI – cartoons & animation", "ai_anime"))
CLEANUPS = (("Off", "off"), ("Light", "light"), ("Strong (slower)", "strong"))
SHARPENS = (("Off", "off"), ("Light", "light"), ("Medium", "medium"), ("Strong", "strong"))
AUDIO_COPY_OK = {"aac", "mp3", "ac3", "eac3", "alac"}
AI_CHUNK = 48          # frames handled per AI round (keeps temporary disk use small)


# ---------------------------------------------------------------------------
# Probing and planning
# ---------------------------------------------------------------------------
def find_ffprobe(ffmpeg: str) -> str:
    fp = os.path.join(os.path.dirname(ffmpeg), "ffprobe")
    return fp if os.path.exists(fp) else (shutil.which("ffprobe") or fp)


def probe(ffprobe: str, path: str) -> dict:
    info = {"width": 0, "height": 0, "sar": 1.0, "fps": "30/1", "fps_f": 30.0, "duration": 0.0,
            "frames": 0, "acodec": None, "has_video": False}
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height,sample_aspect_ratio,avg_frame_rate,"
             "r_frame_rate,nb_frames,disposition:stream_tags=rotate:stream_side_data=rotation:format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=60).stdout
        data = json.loads(out or "{}")
    except Exception:  # noqa: BLE001
        return info
    info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not info["has_video"] \
                and not (s.get("disposition") or {}).get("attached_pic"):
            info["has_video"] = True
            info["width"], info["height"] = int(s.get("width") or 0), int(s.get("height") or 0)
            rot = 0
            for sd in s.get("side_data_list") or []:
                if "rotation" in sd:
                    rot = int(float(sd["rotation"]))
            if not rot:
                try:
                    rot = int((s.get("tags") or {}).get("rotate") or 0)
                except ValueError:
                    rot = 0
            if abs(rot) % 180 == 90:              # phones: stored sideways, shown upright
                info["width"], info["height"] = info["height"], info["width"]
            info["rotation"] = rot
            num, _, den = (s.get("sample_aspect_ratio") or "1:1").partition(":")
            try:
                sar = float(num) / float(den)
                info["sar"] = sar if 0.2 < sar < 5 else 1.0
            except (ValueError, ZeroDivisionError):
                info["sar"] = 1.0
            for key in ("avg_frame_rate", "r_frame_rate"):
                n, _, d = (s.get(key) or "0/1").partition("/")
                try:
                    f = float(n) / float(d or 1)
                except (ValueError, ZeroDivisionError):
                    f = 0
                if 1 <= f <= 240:
                    info["fps"], info["fps_f"] = f"{int(n)}/{int(d or 1)}", f
                    break
            try:
                info["frames"] = int(s.get("nb_frames") or 0)
            except ValueError:
                info["frames"] = 0
        elif s.get("codec_type") == "audio" and info["acodec"] is None:
            info["acodec"] = s.get("codec_name")
    return info


def short_side(info: dict) -> int:
    """The picture's short side as shown (what '720p', '1080p' etc. refer to)."""
    w, h = info.get("width") or 0, info.get("height") or 0
    return min(round(w * info.get("sar", 1.0)), h) if w and h else 0


def target_size(info: dict, size) -> tuple[int, int]:
    """Output width/height for a size choice, keeping the picture's shape. Sizes like
    1080p apply to the short side, so a portrait video at 1080p is 1080 wide."""
    w, h = info["width"], info["height"]
    if not w or not h:
        return 0, 0
    dar = w * info.get("sar", 1.0) / h
    portrait = dar < 1
    shape = 1 / dar if portrait else dar
    for std in (16 / 9, 4 / 3, 1.0, 21 / 9):          # 854x480 is really 16:9 -> 1920x1080
        if abs(shape - std) / std < 0.012:
            shape = std
            break
    short = short_side(info)
    out_s = short if size == "same" else (short * 2 if size == "x2" else int(size))
    out_s = min(4320, out_s - out_s % 2)
    out_l = int(round(out_s * shape / 2)) * 2
    return (out_s, out_l) if portrait else (out_l, out_s)


def output_path(src: str, out_h: int, folder: str | None = None, same: bool = False) -> str:
    """out_h: the new short side (for the '1080p' / '4K' label)."""
    base = os.path.splitext(os.path.basename(src))[0]
    folder = folder or os.path.dirname(src)
    label = "enhanced" if same else ("4K" if out_h >= 2160 else f"{out_h}p") + " upscaled"
    cand = os.path.join(folder, f"{base} - {label}.mp4")
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(folder, f"{base} - {label} {n}.mp4")
        n += 1
    return cand


def pre_filters(cleanup: str) -> list[str]:
    """Clean-up done at the original size (cheaper and better than after enlarging)."""
    f = ["bwdif=mode=send_frame:parity=auto:deint=interlaced"]   # only touches interlaced frames
    if cleanup == "light":
        f += ["hqdn3d=2:1.5:4:3", "gradfun=1.2:16"]
    elif cleanup == "strong":
        f += ["nlmeans=s=3:p=7:r=11", "gradfun=1.5:16"]
    return f


def sharpen_filters(sharpen: str) -> list[str]:
    return {"off": [], "light": ["cas=0.35"], "medium": ["cas=0.6"],
            "strong": ["cas=0.85", "unsharp=3:3:0.3:3:3:0"]}.get(sharpen, [])


def scale_filter(w: int, h: int) -> list[str]:
    return [f"scale={w}:{h}:flags=lanczos+accurate_rnd+full_chroma_int+full_chroma_inp", "setsar=1"]


def video_encode_args(encoders: set[str], h: int, prefer_hw: bool = False, w: int = 0) -> list[str]:
    """h: the short side. prefer_hw: Apple's hardware encoder at a generous bitrate
    (several times faster); the caller retries in software if it fails."""
    if prefer_hw:
        pixels = (w or h * 16 // 9) * h
        if h > 1080 and "hevc_videotoolbox" in encoders:
            mbps = max(16, round(30 * pixels / (3840 * 2160) + 12))
            return ["-c:v", "hevc_videotoolbox", "-b:v", f"{mbps}M", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]
        if "h264_videotoolbox" in encoders:
            mbps = max(6, round(20 * pixels / (1920 * 1080)))
            return ["-c:v", "h264_videotoolbox", "-b:v", f"{mbps}M", "-profile:v", "high",
                    "-pix_fmt", "yuv420p"]
    if h > 1080 and "libx265" in encoders:
        return ["-c:v", "libx265", "-crf", "19", "-preset", "medium", "-tag:v", "hvc1",
                "-x265-params", "log-level=error", "-pix_fmt", "yuv420p"]
    if "libx264" in encoders:
        return ["-c:v", "libx264", "-crf", "17", "-preset", "slow", "-tune", "film", "-pix_fmt", "yuv420p"]
    mbps = max(6, int(12 * (h / 1080) ** 2))
    for enc in (("hevc_videotoolbox", ["-tag:v", "hvc1"]) if h > 1080 else ("h264_videotoolbox", []),
                ("h264_videotoolbox", [])):
        if enc[0] in encoders:
            return ["-c:v", enc[0], "-b:v", f"{mbps}M", *enc[1], "-pix_fmt", "yuv420p"]
    return ["-c:v", "mpeg4", "-q:v", "2", "-pix_fmt", "yuv420p"]


def audio_args(acodec: str | None) -> list[str]:
    if not acodec:
        return []
    if acodec in AUDIO_COPY_OK:
        return ["-c:a", "copy"]
    return ["-c:a", "aac", "-b:a", "256k"]


def run_with_frames(cmd, total_frames, duration, on_progress=None, is_cancelled=None) -> tuple[bool, str]:
    """Run ffmpeg (with -progress pipe:1) and report (pct, seconds_left, frame, total, fps)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errs: list[str] = []
    t = threading.Thread(target=lambda: errs.append(proc.stderr.read()), daemon=True)
    t.start()
    start = time.time()
    frame, secs = 0, 0.0
    for line in proc.stdout:  # type: ignore[union-attr]
        if is_cancelled and is_cancelled():
            proc.kill()
            break
        key, _, val = line.strip().partition("=")
        try:
            if key == "frame":
                frame = int(val)
            elif key == "out_time_us":
                secs = int(val) / 1e6
            elif key == "progress" and on_progress:
                if total_frames:
                    pct = frame / total_frames * 100
                elif duration:
                    pct = secs / duration * 100
                else:
                    pct = 0
                el = time.time() - start
                rate = frame / el if el > 0 else 0
                left = (total_frames - frame) / rate if rate and total_frames else 0
                on_progress(min(99.9, pct), left, frame, total_frames, rate)
        except ValueError:
            pass
    proc.wait()
    t.join(timeout=5)
    return proc.returncode == 0, "".join(errs).strip()[-600:]


def standard_command(ffmpeg, src, dst, info, w, h, cleanup, sharpen, encoders, prefer_hw=False) -> list[str]:
    vf = ",".join(pre_filters(cleanup) + scale_filter(w, h) + sharpen_filters(sharpen)
                  + ["format=yuv420p"])
    return [ffmpeg, "-hide_banner", "-y", "-i", src, "-map", "0:V:0", "-map", "0:a:0?",
            "-vf", vf, *video_encode_args(encoders, min(w, h), prefer_hw, max(w, h)),
            *audio_args(info["acodec"]),
            "-movflags", "+faststart", "-progress", "pipe:1", "-stats_period", "0.5", "-nostats", dst]


# ---------------------------------------------------------------------------
# AI upscaler (Real-ESRGAN, ncnn/Vulkan build that runs on the Mac's GPU)
# ---------------------------------------------------------------------------
AI_BIN = "realesrgan-ncnn-vulkan"


def find_ai() -> tuple[str, str] | None:
    """(program, models folder) of the bundled AI upscaler, or None."""
    roots = []
    if getattr(sys, "_MEIPASS", None):
        roots.append(sys._MEIPASS)
    roots += [os.path.dirname(os.path.abspath(sys.executable)),
              os.path.dirname(os.path.abspath(__file__)), os.getcwd()]
    from media_kit.core.paths import REPO_ROOT
    roots.append(REPO_ROOT)
    for r in roots:
        for d in (os.path.join(r, "realesrgan"), r):
            exe, models = os.path.join(d, AI_BIN), os.path.join(d, "models")
            if os.path.isfile(exe) and os.path.isdir(models):
                if not os.access(exe, os.X_OK):
                    try:
                        os.chmod(exe, 0o755)
                    except OSError:
                        pass
                return exe, models
    exe = shutil.which(AI_BIN)
    if exe and os.path.isdir(os.path.join(os.path.dirname(exe), "models")):
        return exe, os.path.join(os.path.dirname(exe), "models")
    return None


def ai_model(method: str, factor: float) -> tuple[str, int]:
    if method == "ai_anime":
        s = 2 if factor <= 2 else (3 if factor <= 3 else 4)
        return "realesr-animevideov3", s
    return "realesrgan-x4plus", 4


_NATIVE = None


def native_prefix() -> list[str]:
    """When the app itself runs through Rosetta (Intel build on an Apple-chip Mac), start the
    AI tool as native Apple-chip code - its program contains both - for full GPU speed."""
    global _NATIVE
    if _NATIVE is None:
        _NATIVE = []
        if sys.platform == "darwin":
            try:
                r = subprocess.run(["sysctl", "-n", "sysctl.proc_translated"],
                                   capture_output=True, text=True, timeout=5)
                if r.stdout.strip() == "1" and os.path.exists("/usr/bin/arch"):
                    _NATIVE = ["/usr/bin/arch", "-arm64"]
            except Exception:  # noqa: BLE001
                pass
    return list(_NATIVE)


def _count_png(d: str) -> int:
    try:
        return sum(1 for f in os.listdir(d) if f.endswith(".png"))
    except OSError:
        return 0


def run_ai_dir(ai, indir, outdir, model, scale, timeout=None, on_frame=None,
               is_cancelled=None) -> tuple[bool, str]:
    """Run the AI upscaler over a folder of frames. on_frame(n) reports frames finished."""
    exe, models = ai
    cmd = [exe, "-i", indir, "-o", outdir, "-n", model, "-s", str(scale), "-m", models, "-f", "png"]
    errs: list[str] = []

    def launch(prefix):
        p = subprocess.Popen(prefix + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        t = threading.Thread(target=lambda: errs.append(p.stderr.read()), daemon=True)
        t.start()
        start, last = time.time(), -1
        while p.poll() is None:
            if is_cancelled and is_cancelled():
                p.kill()
                p.wait()
                return None
            if timeout and time.time() - start > timeout:
                p.kill()
                p.wait()
                errs.append(f"timed out after {timeout} s")
                return -9
            n = _count_png(outdir)
            if on_frame and n != last:
                on_frame(n)
                last = n
            time.sleep(0.4)
        t.join(timeout=5)
        return p.returncode

    try:
        prefix = native_prefix()
        rc = launch(prefix)
        if rc not in (0, None) and prefix and _count_png(outdir) == 0:
            errs.clear()
            rc = launch([])                       # native start refused - run it as-is
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    if rc is None:
        return False, "Cancelled."
    made, wanted = _count_png(outdir), _count_png(indir)
    if on_frame:
        on_frame(made)
    if rc != 0 or made < wanted:
        err = "".join(errs).strip().splitlines()
        return False, (err[-1] if err else f"AI upscaler stopped (code {rc})")
    return True, ""


class AIUnavailable(Exception):
    pass


def ai_upscale(ffmpeg, src, dst, info, w, h, method, cleanup, sharpen, encoders, ai,
               on_progress=None, is_cancelled=None, ai_timeout=None, prefer_hw=False) -> tuple[bool, str]:
    """Upscale a video frame-by-frame with Real-ESRGAN, in small rounds so it never needs
    much disk space. Raises AIUnavailable if the AI tool can't run at all."""
    factor = min(w, h) / max(1, short_side(info))
    model, scale = ai_model(method, factor)
    fps, fps_f = info["fps"], info["fps_f"]
    total = info["frames"] or max(1, int(math.ceil(info["duration"] * fps_f)))
    tmp = tempfile.mkdtemp(prefix="upscale-")
    indir, outdir = os.path.join(tmp, "in"), os.path.join(tmp, "out")
    pre = ",".join(pre_filters("light" if cleanup == "strong" else cleanup) + [f"fps={fps}"])
    post = ",".join(scale_filter(w, h) + sharpen_filters("light" if sharpen == "off" else sharpen)
                    + ["format=yuv420p"])
    venc = video_encode_args(encoders, min(w, h), prefer_hw, max(w, h))
    segments, done, start = [], 0, time.time()

    def report(frames_done):
        if on_progress:
            el = time.time() - start
            rate = frames_done / el if el > 0 and frames_done else 0
            left = (total - frames_done) / rate if rate else 0
            on_progress(min(99.0, frames_done / total * 100), left, frames_done, total, rate)

    report(0)
    try:
        while done < total:
            if is_cancelled and is_cancelled():
                return False, "Cancelled."
            for d in (indir, outdir):
                shutil.rmtree(d, ignore_errors=True)
                os.makedirs(d)
            t0 = done / fps_f
            r = subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{t0:.6f}", "-i", src,
                                "-map", "0:V:0", "-vf", pre, "-frames:v", str(AI_CHUNK),
                                os.path.join(indir, "%08d.png")], capture_output=True, text=True)
            n = len([f for f in os.listdir(indir) if f.endswith(".png")])
            if n == 0:
                if r.returncode != 0 and not segments:
                    return False, (r.stderr.strip().splitlines() or ["couldn't read the video"])[-1]
                break
            ok, err = run_ai_dir(ai, indir, outdir, model, scale, ai_timeout,
                                 on_frame=lambda k, base=done: report(base + k), is_cancelled=is_cancelled)
            if err == "Cancelled.":
                return False, err
            if not ok:
                if not segments:
                    raise AIUnavailable(err)
                return False, f"AI upscaler stopped part-way: {err}"
            seg = os.path.join(tmp, f"seg{len(segments):05d}.mkv")
            r = subprocess.run([ffmpeg, "-v", "error", "-y", "-framerate", fps,
                                "-i", os.path.join(outdir, "%08d.png"), "-vf", post, *venc, seg],
                               capture_output=True, text=True)
            if r.returncode != 0 and not segments and "videotoolbox" in " ".join(venc):
                venc = video_encode_args(encoders, min(w, h), False)    # hardware refused: software
                r = subprocess.run([ffmpeg, "-v", "error", "-y", "-framerate", fps,
                                    "-i", os.path.join(outdir, "%08d.png"), "-vf", post, *venc, seg],
                                   capture_output=True, text=True)
            if r.returncode != 0:
                return False, (r.stderr.strip().splitlines() or ["encoding failed"])[-1]
            segments.append(seg)
            done += n
            report(done)
            if n < AI_CHUNK:
                break
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w") as f:
            for s in segments:
                f.write(f"file '{s}'\n")
        r = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                            "-i", src, "-map", "0:v:0", "-map", "1:a:0?", "-c:v", "copy",
                            *audio_args(info["acodec"]), "-movflags", "+faststart", dst],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return False, (r.stderr.strip().splitlines() or ["joining failed"])[-1]
        return True, ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Before/after preview of one frame
# ---------------------------------------------------------------------------
PREVIEW_W, PREVIEW_H = 384, 216


def _grab_png(cmd) -> bytes:
    r = subprocess.run(cmd, capture_output=True, timeout=180)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError((r.stderr.decode("utf-8", "replace").strip().splitlines()
                            or ["couldn't read a frame"])[-1])
    return r.stdout


def preview_pair(ffmpeg, src, info, w, h, method, cleanup, sharpen, ai) -> tuple[bytes, bytes, str]:
    """PNG bytes of the same close-up: plainly enlarged vs. upscaled. Also a note."""
    at = f"{max(0.0, info['duration'] / 3):.3f}"
    cw, ch = min(w, PREVIEW_W), min(h, PREVIEW_H)
    crop = f"crop={cw}:{ch}:(iw-{cw})/2:(ih-{ch})/2"
    out = ["-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-"]
    before = _grab_png([ffmpeg, "-v", "error", "-ss", at, "-i", src, "-map", "0:V:0", "-vf",
                        f"scale={w}:{h}:flags=bicubic,setsar=1,{crop}", *out])
    note = ""
    if method.startswith("ai") and ai:
        tmp = tempfile.mkdtemp(prefix="upscale-prev-")
        try:
            indir, outdir = os.path.join(tmp, "in"), os.path.join(tmp, "out")
            os.makedirs(indir), os.makedirs(outdir)
            frame = os.path.join(indir, "00000001.png")
            pre = ",".join(pre_filters("light" if cleanup == "strong" else cleanup))
            subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", at, "-i", src, "-map", "0:V:0",
                            "-vf", pre, "-frames:v", "1", frame], capture_output=True, timeout=120)
            model, scale = ai_model(method, min(w, h) / max(1, short_side(info)))
            ok, err = run_ai_dir(ai, indir, outdir, model, scale, timeout=300)
            if ok:
                post = ",".join(scale_filter(w, h) + sharpen_filters("light" if sharpen == "off" else sharpen) + [crop])
                after = _grab_png([ffmpeg, "-v", "error", "-i", os.path.join(outdir, "00000001.png"),
                                   "-vf", post, *out])
                return before, after, note
            note = f"The AI upscaler can't run on this Mac ({err}), so this shows Standard."
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    elif method.startswith("ai"):
        note = "The AI upscaler isn't included in this build, so this shows Standard."
    vf = ",".join(pre_filters(cleanup) + scale_filter(w, h) + sharpen_filters(sharpen) + [crop])
    after = _grab_png([ffmpeg, "-v", "error", "-ss", at, "-i", src, "-map", "0:V:0", "-vf", vf, *out])
    return before, after, note


def _progress_text(verb, label, pct, left, frame, total, rate) -> str:
    t = f"{verb} {label}… {pct:4.1f}%"
    if total:
        t += f"  •  frame {frame:,} of {total:,}"
    if rate:
        t += f"  •  {rate:.1f} frames/sec" if rate < 10 else f"  •  {rate:.0f} frames/sec"
    if left:
        t += f"  •  about {_fmt_eta(left)} left"
    return t


def _fmt_eta(sec: float) -> str:
    sec = int(sec)
    if sec >= 3600:
        return f"{sec // 3600} h {sec % 3600 // 60} min"
    if sec >= 60:
        return f"{sec // 60} min"
    return f"{sec} s"


# ---------------------------------------------------------------------------
# The tab
# ---------------------------------------------------------------------------
class UpscaleTab:
    def __init__(self, parent, ffmpeg: str | None, load_setting, save_setting):
        self.parent = parent
        self.ffmpeg = ffmpeg
        self.ffprobe = find_ffprobe(ffmpeg) if ffmpeg else None
        self.load_setting, self.save_setting = load_setting, save_setting
        self.encoders = available_encoders(ffmpeg) if ffmpeg else set()
        self.ai = find_ai()
        self.msgs: "queue.Queue[tuple]" = queue.Queue()
        self.worker = None
        self.cancel = False
        self.files: dict[str, dict] = {}       # iid -> {"path", "info"}
        self._imgs = []
        self._build()
        if not ffmpeg:
            self._status("ffmpeg isn't available, so upscaling is turned off.")
            self.start_btn.config(state="disabled")
        self.parent.after(150, self._poll)

    # ----- UI -----
    def _combo(self, parent, label, choices, key, default, row, col):
        ttk.Label(parent, text=label).grid(row=row, column=col, sticky="w", padx=(0, 4), pady=3)
        names = [n for n, _ in choices]
        var = tk.StringVar(value=self.load_setting(key, default) if self.load_setting(key, default) in names else default)
        cb = ttk.Combobox(parent, textvariable=var, values=names, state="readonly", width=28)
        cb.grid(row=row, column=col + 1, sticky="w", padx=(0, 18), pady=3)
        cb.bind("<<ComboboxSelected>>", lambda e: self._changed(key, var))
        return var

    def _build(self):
        f = self.parent
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        # --- the two main buttons, always at the top ---
        act = ttk.Frame(f)
        act.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        act.columnconfigure(4, weight=1)
        ttk.Button(act, text="📂  Choose clips…", command=self._add_files, width=16).grid(row=0, column=0)
        ttk.Button(act, text="Add folder…", command=self._add_folder).grid(row=0, column=1, padx=(6, 0))
        self.start_btn = ttk.Button(act, text="▶  Start", command=self._start, width=12)
        self.start_btn.grid(row=0, column=2, padx=(8, 0))
        self.cancel_btn = ttk.Button(act, text="Cancel", command=self._cancel, state="disabled")
        self.cancel_btn.grid(row=0, column=3, padx=(6, 0))
        self.progress = ttk.Progressbar(act, maximum=100)
        self.progress.grid(row=0, column=4, sticky="ew", padx=(12, 0))
        self.status_var = tk.StringVar(value="Click 'Choose clips…' (⌘-click to pick several) or 'Add folder…', pick a size, then click Start.")
        ttk.Label(act, textvariable=self.status_var, foreground="#444").grid(
            row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        # --- chosen clips ---
        top = ttk.Frame(f)
        top.grid(row=1, column=0, sticky="nsew", padx=10, pady=4)
        top.columnconfigure(0, weight=1)
        top.rowconfigure(0, weight=1)
        cols = ("name", "now", "after", "status")
        self.tree = ttk.Treeview(top, columns=cols, show="headings", height=4, selectmode="extended")
        for c, t, w, st in (("name", "Clip", 330, True), ("now", "Now", 110, False),
                            ("after", "Will become", 140, False), ("status", "Status", 230, False)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, stretch=st, anchor="w")
        sb = ttk.Scrollbar(top, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._clear_preview())
        side = ttk.Frame(top)
        side.grid(row=0, column=2, sticky="n", padx=(8, 0))
        for text, cmd in (("Remove", self._remove), ("Clear", self._clear), ("Show in Finder", self._reveal)):
            ttk.Button(side, text=text, command=cmd, width=14).pack(fill="x", pady=2)

        # --- settings ---
        opts = ttk.LabelFrame(f, text="Settings")
        opts.grid(row=2, column=0, sticky="ew", padx=10, pady=4)
        inner = ttk.Frame(opts)
        inner.pack(fill="x", padx=8, pady=4)
        self.size_var = self._combo(inner, "Make it:", SIZES, "upscale_size", "1080p Full HD", 0, 0)
        self.method_var = self._combo(inner, "Method:", METHODS, "upscale_method", "Standard (fast)", 0, 2)
        self.clean_var = self._combo(inner, "Clean up grain:", CLEANUPS, "upscale_cleanup", "Light", 1, 0)
        self.sharp_var = self._combo(inner, "Sharpen:", SHARPENS, "upscale_sharpen", "Medium", 1, 2)
        ai_note = ("AI upscaler: ready (uses your Mac's graphics chip)." if self.ai else
                   "AI upscaler: not included in this build - AI choices use Standard.")
        self.method_hint = tk.StringVar()
        ttk.Label(inner, textvariable=self.method_hint, foreground="#666", wraplength=760,
                  justify="left").grid(row=2, column=0, columnspan=4, sticky="w", pady=(2, 0))
        self._ai_note = ai_note
        self.hw_var = tk.BooleanVar(value=bool(self.load_setting("upscale_hw", True)))
        ttk.Checkbutton(inner, text="Use the Mac's hardware encoder to save the result (much faster)",
                        variable=self.hw_var,
                        command=lambda: self.save_setting("upscale_hw", self.hw_var.get())).grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))
        self._update_hint()

        # --- before/after preview (fixed pixel size so it never pushes the rest away) ---
        prev = ttk.LabelFrame(f, text="Preview - a close-up of one frame")
        prev.grid(row=3, column=0, sticky="ew", padx=10, pady=(4, 10))
        pv = ttk.Frame(prev)
        pv.pack(fill="x", padx=8, pady=4)
        ttk.Button(pv, text="Preview selected clip", command=self._preview).grid(row=0, column=0, sticky="w")
        self.prev_note = tk.StringVar(value="Choose a clip, then click Preview to compare before and after.")
        ttk.Label(pv, textvariable=self.prev_note, foreground="#666").grid(row=0, column=1, sticky="w", padx=(10, 0))
        boxes = []
        for col, caption in ((0, "Before (just enlarged)"), (1, "After")):
            box = tk.Frame(pv, width=PREVIEW_W, height=PREVIEW_H, bg="#1d1d1d")
            box.grid(row=1, column=col, padx=(0, 8) if col == 0 else 0, pady=(6, 0), sticky="w")
            box.grid_propagate(False)
            box.pack_propagate(False)
            lbl = tk.Label(box, bg="#1d1d1d", bd=0)
            lbl.pack(fill="both", expand=True)
            ttk.Label(pv, text=caption).grid(row=2, column=col, sticky="w")
            boxes.append(lbl)
        self.before_lbl, self.after_lbl = boxes

    def _value(self, var, choices):
        return dict(choices).get(var.get(), choices[0][1])

    def _job(self) -> dict:
        return {"hw": self.hw_var.get(),
                "size": self._value(self.size_var, SIZES), "method": self._value(self.method_var, METHODS),
                "cleanup": self._value(self.clean_var, CLEANUPS),
                "sharpen": self._value(self.sharp_var, SHARPENS)}

    def _update_hint(self):
        m = self._value(self.method_var, METHODS)
        text = {
            "standard": "Standard: removes grain and blockiness, fixes interlacing lines, enlarges "
                        "smoothly and sharpens edges. Usually close to real time.",
            "ai_real": "AI (real footage): redraws every frame with Real-ESRGAN for the most detail. "
                       "Slow - plan on hours for a long video. Faces can look a little smooth; "
                       "use Preview to check.",
            "ai_anime": "AI (cartoons & animation): made for drawn video - clean lines and flat colors. "
                        "Faster than the real-footage AI.",
        }[m]
        self.method_hint.set(text + ("" if m == "standard" else "  " + self._ai_note))

    def _changed(self, key, var):
        self.save_setting(key, var.get())
        self._update_hint()
        self._refresh_rows()
        self._clear_preview()

    def _status(self, t):
        self.status_var.set(t)

    def _row_values(self, rec):
        info = rec["info"]
        w, h = target_size(info, self._job()["size"])
        now = f"{info['width']}×{info['height']}" if info["width"] else "?"
        after = f"{w}×{h}" if w else "?"
        if w and self._job()["size"] == "same":
            after += " (same)"
        elif w and min(w, h) <= short_side(info):
            after += " (not bigger)"
        return now, after

    def _refresh_rows(self):
        for iid, rec in self.files.items():
            if self.tree.exists(iid):
                now, after = self._row_values(rec)
                self.tree.set(iid, "now", now)
                self.tree.set(iid, "after", after)

    # ----- files -----
    def _add_files(self):
        # No file-type filter: on macOS a long type list can grey out every file.
        # Anything that isn't a video is skipped after choosing.
        paths = filedialog.askopenfilenames(
            title="Choose clips to upscale (⌘-click to pick several, ⌘A for all)")
        self.add_paths(paths)

    def _add_folder(self):
        """Add every video in a folder (and, if wanted, its subfolders)."""
        from media_kit.core.tools import list_media, has_media_subfolders
        folder = filedialog.askdirectory(title="Choose a folder of clips to upscale")
        if not folder:
            return
        deep = has_media_subfolders(folder, audio=False) and messagebox.askyesno(
            "Upscale", "This folder has subfolders with clips in them too.\n\nInclude the subfolders?")
        paths = list_media(folder, deep, audio=False)
        if not paths:
            messagebox.showinfo("Upscale", "No video files in that folder.")
            return
        self.add_paths(paths)

    def add_paths(self, paths):
        """Add videos (from the chooser or the Clips tab) and highlight them."""
        by_path = {r["path"]: iid for iid, r in self.files.items()}
        chosen, skipped = [], []
        for p in paths or ():
            if not p or not os.path.isfile(p):
                continue
            if p in by_path:                       # already listed - just highlight it
                chosen.append(by_path[p])
                continue
            info = probe(self.ffprobe, p) if self.ffprobe else {"width": 0, "height": 0}
            if not info.get("has_video"):
                skipped.append(os.path.basename(p))
                continue
            rec = {"path": p, "info": info}
            now, after = self._row_values(rec)
            iid = self.tree.insert("", "end", values=(os.path.basename(p), now, after, "Ready"))
            self.files[iid] = rec
            by_path[p] = iid
            chosen.append(iid)
        if chosen:
            self.tree.selection_set(tuple(chosen))
            self.tree.focus(chosen[-1])
            self.tree.see(chosen[-1])
            self._clear_preview()
            self.prev_note.set("Click 'Preview selected video' to compare before and after.")
        if skipped:
            self._status("Skipped (no video in it): " + ", ".join(skipped[:4]) + ("…" if len(skipped) > 4 else ""))
        elif chosen:
            self._status(f"Added {len(chosen)} clip{'s' if len(chosen) != 1 else ''}. Pick a size and click ▶ Start.")

    def _remove(self):
        if self.worker and self.worker.is_alive():
            return
        for iid in self.tree.selection():
            self.files.pop(iid, None)
            self.tree.delete(iid)

    def _clear(self):
        if self.worker and self.worker.is_alive():
            return
        self.files.clear()
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self._clear_preview()

    def _reveal(self):
        sel = self.tree.selection()
        rec = self.files.get(sel[0]) if sel else None
        path = (rec or {}).get("output") or (rec or {}).get("path")
        if path and os.path.exists(path):
            subprocess.Popen(["open", "-R", path])

    # ----- preview -----
    def _clear_preview(self):
        self._imgs = []
        self.before_lbl.config(image="")
        self.after_lbl.config(image="")

    def _preview(self):
        sel = [i for i in self.tree.selection() if i in self.files]
        rec = self.files[sel[-1]] if sel else (next(iter(self.files.values()), None))
        if not rec or not rec["info"].get("has_video"):
            self.prev_note.set("Add a video first, then select it.")
            return
        job = self._job()
        w, h = target_size(rec["info"], job["size"])
        slow = job["method"].startswith("ai") and self.ai
        self.prev_note.set("Making the preview… (the AI takes up to a minute)" if slow else "Making the preview…")

        def work():
            try:
                b, a, note = preview_pair(self.ffmpeg, rec["path"], rec["info"], w, h, job["method"],
                                          job["cleanup"], job["sharpen"], self.ai)
                self.msgs.put(("preview", b, a, note or f"Close-up at {w}×{h} - same spot, actual pixels."))
            except Exception as e:  # noqa: BLE001
                self.msgs.put(("preview", None, None, f"Couldn't make a preview: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def _show_preview(self, b, a, note):
        self.prev_note.set(note)
        if not b:
            return
        from PIL import Image, ImageTk
        imgs = []
        for data, lbl in ((b, self.before_lbl), (a, self.after_lbl)):
            im = Image.open(io.BytesIO(data)).convert("RGB")
            ph = ImageTk.PhotoImage(im)
            imgs.append(ph)
            lbl.config(image=ph)
        self._imgs = imgs

    # ----- running -----
    def _start(self):
        if self.worker and self.worker.is_alive():
            return
        items = [(iid, self.files[iid]) for iid in self.tree.get_children()
                 if iid in self.files and self.files[iid]["info"].get("has_video")]
        if not items:
            messagebox.showinfo("Upscale", "Click 'Choose clips…' or 'Add folder…' first to pick what to upscale.")
            return
        job = self._job()
        self.cancel = False
        self.start_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.progress["value"] = 0
        self.worker = threading.Thread(target=self._run, args=(items, job), daemon=True)
        self.worker.start()

    def _cancel(self):
        self.cancel = True
        self._status("Cancelling…")

    def _run(self, items, job):
        done = failed = 0
        for n, (iid, rec) in enumerate(items, 1):
            if self.cancel:
                break
            src, info = rec["path"], rec["info"]
            w, h = target_size(info, job["size"])
            same = job["size"] == "same"
            if not w or (not same and min(w, h) <= short_side(info)):
                self.msgs.put(("row", iid, "Skipped - already that size or bigger"))
                continue
            dst = output_path(src, min(w, h), same=same)
            label = f"{n} of {len(items)}"
            method = job["method"]
            ok, err, used_ai = False, "", False
            if method.startswith("ai") and self.ai:
                self.msgs.put(("row", iid, "AI upscaling…"))
                self.msgs.put(("progress", 0, f"AI upscaling {label}… getting the first frames ready"))

                def prog(p, left, frame, total, rate, label=label):
                    self.msgs.put(("progress", p, _progress_text("AI upscaling", label, p, left, frame, total, rate)))
                try:
                    ok, err = ai_upscale(self.ffmpeg, src, dst, info, w, h, method, job["cleanup"],
                                         job["sharpen"], self.encoders, self.ai, prog, lambda: self.cancel,
                                         prefer_hw=job["hw"])
                    used_ai = True
                except AIUnavailable as e:
                    self.msgs.put(("status", f"The AI upscaler couldn't run on this Mac ({e}) - "
                                             "using Standard instead."))
                    method = "standard"
            elif method.startswith("ai"):
                method = "standard"
            if not used_ai and not self.cancel:
                self.msgs.put(("row", iid, "Upscaling…"))
                cmd = standard_command(self.ffmpeg, src, dst, info, w, h, job["cleanup"],
                                       job["sharpen"], self.encoders, job["hw"])
                total = info["frames"] or int(info["duration"] * info["fps_f"])
                self.msgs.put(("progress", 0, f"Upscaling {label}… starting"))

                def prog2(p, left, frame, tot, rate, label=label):
                    self.msgs.put(("progress", p, _progress_text("Upscaling", label, p, left, frame, tot, rate)))
                ok, err = run_with_frames(cmd, total, info["duration"], prog2, lambda: self.cancel)
                if not ok and not self.cancel and "videotoolbox" in " ".join(cmd):
                    # hardware encoder refused: do it again in software
                    if os.path.exists(dst):
                        os.remove(dst)
                    cmd = standard_command(self.ffmpeg, src, dst, info, w, h, job["cleanup"],
                                           job["sharpen"], self.encoders, False)
                    ok, err = run_with_frames(cmd, total, info["duration"], prog2, lambda: self.cancel)
            if self.cancel:
                if os.path.exists(dst):
                    os.remove(dst)
                self.msgs.put(("row", iid, "Cancelled"))
                break
            if ok and os.path.exists(dst):
                done += 1
                rec["output"] = dst
                self.msgs.put(("row", iid, "✓ " + os.path.basename(dst)))
                self.msgs.put(("finished", dst))
            else:
                failed += 1
                if os.path.exists(dst):
                    os.remove(dst)
                self.msgs.put(("row", iid, "Failed"))
                last = err.splitlines()[-1] if err else "ffmpeg failed"
                self.msgs.put(("status", f"{os.path.basename(src)}: {last}"))
        summary = "Cancelled." if self.cancel else \
            f"Done - {done} upscaled" + (f", {failed} failed" if failed else "") + \
            (". Saved next to the originals." if done else ".")
        self.msgs.put(("done", summary, failed == 0))

    on_finished = None     # the app sets this to refresh the Clips tab

    def _poll(self):
        try:
            while True:
                m = self.msgs.get_nowait()
                if m[0] == "row":
                    if self.tree.exists(m[1]):
                        self.tree.set(m[1], "status", m[2])
                elif m[0] == "progress":
                    self.progress["value"] = m[1]
                    self._status(m[2])
                elif m[0] == "status":
                    self._status(m[1])
                elif m[0] == "preview":
                    self._show_preview(m[1], m[2], m[3])
                elif m[0] == "finished":
                    if self.on_finished:
                        try:
                            self.on_finished(m[1])
                        except Exception:  # noqa: BLE001
                            pass
                elif m[0] == "done":
                    if m[2]:
                        self.progress["value"] = 100
                        self._status(m[1])
                    else:
                        self._status(m[1] + "  " + self.status_var.get())
                    self.start_btn.config(state="normal")
                    self.cancel_btn.config(state="disabled")
        except queue.Empty:
            pass
        self.parent.after(150, self._poll)


# ---------------------------------------------------------------------------
# Self-test (used by the build)
# ---------------------------------------------------------------------------
def selftest(ffmpeg: str) -> int:
    ffprobe = find_ffprobe(ffmpeg)
    enc = available_encoders(ffmpeg)
    tmp = tempfile.mkdtemp(prefix="upscale-test-")
    fails = 0
    try:
        src = os.path.join(tmp, "old clip.avi")
        subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=2",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:v", "mpeg4", "-q:v", "8",
                        "-c:a", "mp3" if "libmp3lame" in enc else "pcm_s16le", src], check=True)
        info = probe(ffprobe, src)
        for size, cleanup, sharpen in (("same", "light", "medium"), ("x2", "light", "medium"),
                                       (720, "strong", "strong"), (1080, "off", "off")):
            w, h = target_size(info, size)
            dst = output_path(src, h, same=(size == "same"))
            ok, err = run_with_frames(standard_command(ffmpeg, src, dst, info, w, h, cleanup, sharpen, enc),
                                      info["frames"], info["duration"])
            out = probe(ffprobe, dst) if ok else {}
            good = ok and out.get("height") == h and out.get("width") == w and out.get("acodec")
            print(f"upscale standard {size} cleanup={cleanup} sharpen={sharpen}: "
                  f"{'OK ' + str(w) + 'x' + str(h) if good else 'FAILED ' + err[-200:]}")
            fails += 0 if good else 1
        w, h = target_size(info, 720)
        b, a, note = preview_pair(ffmpeg, src, info, w, h, "standard", "light", "medium", None)
        print(f"upscale preview: {'OK' if b and a else 'FAILED'} ({len(b)} / {len(a)} bytes)")
        fails += 0 if (b and a) else 1
        ai = find_ai()
        print(f"AI upscaler bundled: {'yes ' + ai[0] if ai else 'no'}")
        if ai:
            for method in ("ai_anime", "ai_real"):
                dst = os.path.join(tmp, f"ai-{method}.mp4")
                try:
                    t0 = time.time()
                    ok, err = ai_upscale(ffmpeg, src, dst, info, w, h, method, "light", "light", enc, ai,
                                         ai_timeout=300)
                    err = err + f" ({time.time() - t0:.0f} s for 50 frames)" if ok else err
                    out = probe(ffprobe, dst) if ok else {}
                    print(f"AI {method}: {'OK ' + str(out.get('width')) + 'x' + str(out.get('height')) + err if ok else 'FAILED ' + err}")
                except AIUnavailable as e:
                    print(f"AI {method}: can't run on this machine ({e}) - the app falls back to Standard")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return fails


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    print(__doc__)
