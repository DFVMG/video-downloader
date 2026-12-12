"""
A small video player that plays inside a Tk widget (the Clips tab's viewer).

Video: ffmpeg decodes frames at the viewer's size and pipes them in; frames are
shown on a wall-clock schedule (late frames are dropped, so it never falls behind).
Audio: a hidden ffplay (-nodisp) plays the sound, paused/resumed with the video.
Full screen hands the clip, at the current position, to ffplay's own window.
"""

import bisect
import io
import os
import queue
import re
import signal
import subprocess
import threading
import time

try:
    from PIL import Image, ImageTk
except Exception:  # noqa: BLE001
    Image = ImageTk = None

FPS = 30


class InlinePlayer:
    def __init__(self, widget, ffmpeg: str | None, ffplay: str | None, size: tuple[int, int],
                 on_time=None, on_state=None):
        self.widget = widget
        self.ffmpeg, self.ffplay = ffmpeg, ffplay
        self.W, self.H = size
        self.on_time = on_time or (lambda pos, dur: None)
        self.on_state = on_state or (lambda state: None)
        self.photo = None
        self.path = None
        self.duration = 0.0
        self.has_video = self.has_audio = False
        self.state = "stopped"          # stopped | playing | paused
        self.pos = 0.0
        self.vproc = self.aproc = None
        self.frames: "queue.Queue[bytes]" = queue.Queue(maxsize=8)
        self.gen = 0
        self.reader_done = True
        self.t0 = 0.0
        self.start_pos = 0.0
        self.frame_idx = 0
        self.paused_at = 0.0

    # ---------- public ----------
    def load(self, path: str, duration: float, has_video: bool, has_audio: bool):
        self.stop()
        self.path, self.duration = path, float(duration or 0)
        self.has_video, self.has_audio = bool(has_video), bool(has_audio)
        self.pos = 0.0
        self.on_time(0.0, self.duration)
        self._kf_times, self._kf_jpegs = [], []
        self._index_gen = getattr(self, "_index_gen", 0) + 1
        if self.has_video and self.ffmpeg:
            threading.Thread(target=self._build_index, args=(self._index_gen, path), daemon=True).start()

    def _build_index(self, gen, path):
        """Collect the clip's keyframes (pictures stored every few seconds) as small JPEGs,
        so scrubbing can show something instantly. Only keyframes are decoded, so it's quick."""
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "info", "-skip_frame", "nokey", "-i", path,
               "-map", "0:v:0", "-an", "-sn", "-vf", self._vf().replace(f"fps={FPS},", "") + ",showinfo",
               "-fps_mode", "passthrough", "-c:v", "mjpeg", "-q:v", "6", "-f", "image2pipe", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE)
        except OSError:
            return
        times: list[float] = []

        def read_times():
            for line in io.TextIOWrapper(proc.stderr, errors="replace"):
                m = re.search(r"pts_time:\s*([0-9.]+)", line)
                if m:
                    times.append(float(m.group(1)))
        t = threading.Thread(target=read_times, daemon=True)
        t.start()
        buf = b""
        n = 0
        while gen == self._index_gen:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:                                  # split the JPEG stream into pictures
                start = buf.find(b"\xff\xd8")
                end = buf.find(b"\xff\xd9", start + 2)
                if start < 0 or end < 0:
                    break
                jpg, buf = buf[start:end + 2], buf[end + 2:]
                for _ in range(50):                      # wait for this picture's timestamp
                    if len(times) > n:
                        break
                    time.sleep(0.01)
                if len(times) > n and gen == self._index_gen:
                    i = bisect.bisect(self._kf_times, times[n])
                    self._kf_times.insert(i, times[n])
                    self._kf_jpegs.insert(i, jpg)
                n += 1
        if proc.poll() is None:
            proc.kill()

    def _cached_frame(self, pos: float):
        """The keyframe picture nearest `pos` (or None if none collected yet)."""
        times = self._kf_times
        if not times:
            return None
        i = bisect.bisect_right(times, pos) - 1
        if i < 0:
            i = 0
        if i + 1 < len(times) and abs(times[i + 1] - pos) < abs(times[i] - pos):
            i += 1
        return i

    def toggle(self):
        if self.state == "playing":
            self.pause()
        else:
            self.play()

    def play(self):
        if not self.path:
            return
        if self.state == "paused" and (self.vproc or self.aproc):
            self._resume()
            return
        if self.duration and self.pos >= self.duration - 0.25:
            self.pos = 0.0
        self._start(self.pos)

    def pause(self):
        if self.state != "playing":
            return
        self._signal(signal.SIGSTOP)
        self.paused_at = time.monotonic()
        self._set_state("paused")

    def stop(self):
        self._kill()
        self._set_state("stopped")

    def seek(self, pos: float):
        if not self.path:
            return
        pos = max(0.0, min(pos, max(self.duration - 0.1, 0.0))) if self.duration else max(0.0, pos)
        was_playing = self.state == "playing"
        self.pos = pos
        self.on_time(pos, self.duration)
        if was_playing:
            self._start(pos)
        else:
            self._kill()
            self._set_state("stopped")
            self._show_still(pos)

    def skip(self, delta: float):
        self.seek(self.pos + delta)

    # ---------- scrubbing (dragging the slider) ----------
    def scrub_start(self):
        """Call when the user grabs the slider."""
        if not self.path:
            return
        self._was_playing = self.state == "playing"
        self.pause()
        self._scrubbing = True
        self._last_kf = None
        self._scrub_pos = None
        self._scrub_out = None
        self._scrub_evt = threading.Event()
        threading.Thread(target=self._scrub_worker, daemon=True).start()
        self.widget.after(30, self._scrub_poll)

    def scrub_to(self, pos: float):
        """Call while the slider moves: shows the picture at `pos` as fast as possible."""
        if not getattr(self, "_scrubbing", False):
            return
        self.pos = pos
        i = self._cached_frame(pos)
        if i is not None and i != getattr(self, "_last_kf", None) and Image:
            self._last_kf = i
            try:
                img = Image.open(io.BytesIO(self._kf_jpegs[i])).convert("RGB")
                if img.size == (self.W, self.H):
                    self._show(img.tobytes())
            except Exception:  # noqa: BLE001
                pass
        self._scrub_pos = pos                 # the exact frame follows when ready
        self._scrub_evt.set()

    def scrub_end(self, pos: float):
        """Call when the slider is let go: lands exactly on `pos`, resumes if it was playing."""
        if not getattr(self, "_scrubbing", False):
            self.seek(pos)
            return
        self._scrubbing = False
        self._scrub_evt.set()
        was_playing = self._was_playing
        self.seek(pos)                      # paused -> exact frame at pos
        if was_playing:
            self.play()

    def _scrub_worker(self):
        while getattr(self, "_scrubbing", False):
            self._scrub_evt.wait(0.25)
            self._scrub_evt.clear()
            pos = self._scrub_pos
            if pos is None or not (self.has_video and self.ffmpeg):
                continue
            self._scrub_pos = None
            try:
                r = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error",
                                    "-ss", f"{pos:.2f}", "-i", self.path,
                                    "-map", "0:v:0", "-frames:v", "1", "-vf", self._vf(),
                                    "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                                   capture_output=True, timeout=10)
                if len(r.stdout) >= self.W * self.H * 3:
                    self._scrub_out = r.stdout[:self.W * self.H * 3]
            except Exception:  # noqa: BLE001
                pass

    def _scrub_poll(self):
        out, self._scrub_out = getattr(self, "_scrub_out", None), None
        if out is not None and getattr(self, "_scrubbing", False):
            self._show(out)
        if getattr(self, "_scrubbing", False):
            self.widget.after(30, self._scrub_poll)

    def fullscreen(self):
        """Continue the clip in a full-screen window from the current position."""
        if not self.path or not self.ffplay:
            return False
        pos = self.pos
        self.pause()
        subprocess.Popen([self.ffplay, "-hide_banner", "-loglevel", "error", "-fs", "-autoexit",
                          "-ss", f"{pos:.2f}", "-window_title", os.path.basename(self.path), self.path],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True

    def close(self):
        self._kill()

    # ---------- internals ----------
    def _set_state(self, s):
        self.state = s
        self.on_state(s)

    def _signal(self, sig):
        if self.aproc and self.aproc.poll() is None:
            try:
                os.kill(self.aproc.pid, sig)
            except OSError:
                pass

    def _kill(self):
        self.gen += 1
        for p in (self.vproc, self.aproc):
            if p and p.poll() is None:
                try:
                    if p is self.aproc:
                        os.kill(p.pid, signal.SIGCONT)   # a stopped process must be resumed to die cleanly
                    p.kill()
                except OSError:
                    pass
        self.vproc = self.aproc = None
        self.frames = queue.Queue(maxsize=8)
        self.reader_done = True

    def _vf(self):
        W, H = self.W, self.H
        return (f"fps={FPS},scale={W}:{H}:force_original_aspect_ratio=decrease,"
                f"crop='min(iw,{W})':'min(ih,{H})',pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=black")

    def _start(self, pos: float):
        self._kill()
        gen = self.gen
        self.start_pos, self.pos, self.frame_idx = pos, pos, 0
        if self.has_audio and self.ffplay:
            self.aproc = subprocess.Popen(
                [self.ffplay, "-nodisp", "-autoexit", "-hide_banner", "-loglevel", "quiet",
                 "-ss", f"{pos:.2f}", self.path],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self.has_video and self.ffmpeg:
            self.vproc = subprocess.Popen(
                [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{pos:.2f}", "-i", self.path,
                 "-map", "0:v:0", "-an", "-sn", "-vf", self._vf(), "-f", "rawvideo", "-pix_fmt", "rgb24",
                 "pipe:1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.reader_done = False
            threading.Thread(target=self._reader, args=(gen, self.vproc, self.frames), daemon=True).start()
        self.t0 = time.monotonic() + (0.12 if self.aproc else 0.0)   # give the sound a moment to start
        self._set_state("playing")
        self.widget.after(5, lambda: self._tick(gen))

    def _reader(self, gen, proc, frames):
        size = self.W * self.H * 3
        try:
            while gen == self.gen:
                data = proc.stdout.read(size)
                if not data or len(data) < size:
                    break
                while gen == self.gen:
                    try:
                        frames.put(data, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except (OSError, ValueError):
            pass
        if gen == self.gen:
            self.reader_done = True

    def _resume(self):
        self._signal(signal.SIGCONT)
        self.t0 += time.monotonic() - self.paused_at
        self._set_state("playing")
        gen = self.gen
        self.widget.after(5, lambda: self._tick(gen))

    def _tick(self, gen):
        if gen != self.gen or self.state != "playing":
            return
        elapsed = time.monotonic() - self.t0
        ended = False
        if self.has_video and self.vproc:
            frame = None
            while self.frame_idx / FPS <= elapsed:
                try:
                    frame = self.frames.get_nowait()
                except queue.Empty:
                    break
                self.frame_idx += 1                # skip frames we're late for
            if frame is not None:
                self._show(frame)
            ended = self.reader_done and self.frames.empty()
        elif self.aproc:
            ended = self.aproc.poll() is not None and elapsed > 0.3
        else:
            ended = True
        self.pos = self.start_pos + max(0.0, elapsed)
        if self.duration:
            self.pos = min(self.pos, self.duration)
        self.on_time(self.pos, self.duration)
        if ended:
            self._kill()
            self.pos = 0.0
            self._set_state("stopped")
            self.on_time(self.duration, self.duration)
            return
        self.widget.after(10, lambda: self._tick(gen))

    def _show(self, data: bytes):
        if not Image:
            return
        img = Image.frombytes("RGB", (self.W, self.H), data)
        if self.photo is None:
            self.photo = ImageTk.PhotoImage(img)
        else:
            self.photo.paste(img)
        self.widget.config(image=self.photo)

    def _show_still(self, pos: float):
        """Show the single frame at `pos` (after seeking while paused)."""
        if not (self.has_video and self.ffmpeg):
            return
        try:
            r = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", f"{pos:.2f}",
                                "-i", self.path, "-map", "0:v:0", "-frames:v", "1", "-vf", self._vf(),
                                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                               capture_output=True, timeout=15)
            if len(r.stdout) >= self.W * self.H * 3:
                self._show(r.stdout[:self.W * self.H * 3])
        except Exception:  # noqa: BLE001
            pass
