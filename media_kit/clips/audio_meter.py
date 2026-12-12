"""
Audio level meter for the Clips viewer.

LevelIndex: measures a clip's sound level every 30 ms (peak and RMS, per channel)
in the background with ffmpeg's astats filter, so the meter is driven by the
playback position and stays in sync through pauses, seeks and scrubbing.

AudioMeter: a stereo LED-style meter drawn on a Tk Canvas - green, yellow near
-18 dB, red above -6 dB - with falling bars and peak-hold marks.
"""

import bisect
import io
import re
import subprocess
import threading
import time

WINDOW = 0.03                 # seconds per measurement
FLOOR = -60.0                 # bottom of the scale, dB
PTS_RE = re.compile(r"pts_time:\s*([0-9.]+)")
VAL_RE = re.compile(r"lavfi\.astats\.(\d+)\.(Peak_level|RMS_level)=(-?[0-9.]+|-inf|inf|nan)")


def _db(v: str) -> float:
    try:
        x = float(v)
    except ValueError:
        return FLOOR
    return FLOOR if x != x or x < FLOOR else min(x, 0.0)


class LevelIndex:
    """Sound levels of one clip, filled in by a background ffmpeg pass."""

    def __init__(self, ffmpeg: str | None, path: str | None):
        self.times: list[float] = []
        self.levels: list[tuple[float, float, float, float]] = []   # Lpeak, Lrms, Rpeak, Rrms
        self.done = False
        self._stop = False
        if ffmpeg and path:
            threading.Thread(target=self._run, args=(ffmpeg, path), daemon=True).start()
        else:
            self.done = True

    def cancel(self):
        self._stop = True

    def _run(self, ffmpeg, path):
        af = ("aresample=48000,asetnsamples=n=1440:p=0,"
              "astats=metadata=1:reset=1:measure_overall=none:measure_perchannel=Peak_level+RMS_level,"
              "ametadata=mode=print")
        try:
            proc = subprocess.Popen([ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-i", path,
                                     "-map", "0:a:0", "-vn", "-sn", "-af", af, "-f", "null", "-"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
        except OSError:
            self.done = True
            return
        cur_t, vals = None, {}

        def flush():
            if cur_t is None or not vals:
                return
            lp, lr = vals.get((1, "Peak_level"), FLOOR), vals.get((1, "RMS_level"), FLOOR)
            rp, rr = vals.get((2, "Peak_level"), lp), vals.get((2, "RMS_level"), lr)   # mono: same both sides
            self.times.append(cur_t)
            self.levels.append((lp, lr, rp, rr))

        for line in io.TextIOWrapper(proc.stderr, errors="replace"):
            if self._stop:
                break
            m = PTS_RE.search(line)
            if m:
                flush()
                cur_t, vals = float(m.group(1)), {}
                continue
            m = VAL_RE.search(line)
            if m:
                vals[(int(m.group(1)), m.group(2))] = _db(m.group(3))
        else:
            flush()
        if proc.poll() is None:
            proc.kill()
        self.done = True

    def at(self, pos: float):
        """Levels at playback position `pos`, or None if not measured (yet)."""
        i = bisect.bisect_right(self.times, pos) - 1
        if i < 0 or pos - self.times[i] > WINDOW * 3:
            return None
        return self.levels[i]


class AudioMeter:
    """Stereo LED meter on a Tk Canvas. Call feed(levels or None) ~30 times a second."""
    SEG_DB = 3.0
    DECAY = 26.0          # dB per second the bars fall
    HOLD = 1.2            # seconds a peak mark stays put
    HOLD_FALL = 18.0

    def __init__(self, canvas, height: int, width: int = 46):
        self.c = canvas
        self.h, self.w = height, width
        self.nseg = int(-FLOOR / self.SEG_DB)              # 20 segments, -60..0 dB
        self.bar_top, self.bar_bottom = 6, height - 18
        seg_h = (self.bar_bottom - self.bar_top) / self.nseg
        self.lit_colors, self.dim_colors = [], []
        self.segs = [[], []]
        xs = [(7, 19), (23, 35)]
        for s in range(self.nseg):
            db_top = FLOOR + (s + 1) * self.SEG_DB
            color = "#ff453a" if db_top > -6 else ("#ffd60a" if db_top > -18 else "#30d158")
            dim = "#3b1d1b" if db_top > -6 else ("#3b3417" if db_top > -18 else "#16321e")
            self.lit_colors.append(color)
            self.dim_colors.append(dim)
            y1 = self.bar_bottom - s * seg_h
            y0 = y1 - seg_h + 1.5
            for ch, (x0, x1) in enumerate(xs):
                self.segs[ch].append(self.c.create_rectangle(x0, y0, x1, y1, fill=dim, width=0))
        self.peaks = [self.c.create_line(xs[i][0], self.bar_bottom, xs[i][1], self.bar_bottom,
                                         fill="#1c1c1e", width=2) for i in range(2)]
        self.c.create_text(13, height - 8, text="L", fill="#8e8e93", font=("TkDefaultFont", 9))
        self.c.create_text(29, height - 8, text="R", fill="#8e8e93", font=("TkDefaultFont", 9))
        for dbv in (0, -6, -18, -40):                       # small scale ticks
            y = self._y(dbv)
            self.c.create_line(37, y, 41, y, fill="#5a5a5e")
        self.level = [FLOOR, FLOOR]
        self.peak = [FLOOR, FLOOR]
        self.peak_t = [0.0, 0.0]
        self.lit = [-1, -1]
        self.last = time.monotonic()

    def _y(self, db: float) -> float:
        frac = (max(FLOOR, min(0.0, db)) - FLOOR) / -FLOOR
        return self.bar_bottom - frac * (self.bar_bottom - self.bar_top)

    def feed(self, levels):
        """levels = (Lpeak, Lrms, Rpeak, Rrms) in dB, or None for silence/paused."""
        now = time.monotonic()
        dt = min(0.2, now - self.last)
        self.last = now
        for ch in range(2):
            if levels:
                pk, rms = levels[ch * 2], levels[ch * 2 + 1]
                target = max(rms + 3.0, pk - 6.0)          # lively but not twitchy
            else:
                pk, target = FLOOR, FLOOR
            # bars jump up instantly, fall smoothly
            self.level[ch] = target if target > self.level[ch] else max(target, self.level[ch] - self.DECAY * dt)
            if pk >= self.peak[ch]:
                self.peak[ch], self.peak_t[ch] = pk, now
            elif now - self.peak_t[ch] > self.HOLD:
                self.peak[ch] = max(FLOOR, self.peak[ch] - self.HOLD_FALL * dt)
            self._draw(ch)

    def _draw(self, ch):
        n = int((self.level[ch] - FLOOR) / self.SEG_DB + 0.5)
        n = max(0, min(self.nseg, n))
        if n != self.lit[ch]:
            for s, item in enumerate(self.segs[ch]):
                self.c.itemconfigure(item, fill=self.lit_colors[s] if s < n else self.dim_colors[s])
            self.lit[ch] = n
        x0 = 7 if ch == 0 else 23
        if self.peak[ch] > FLOOR + 1:
            y = self._y(self.peak[ch])
            color = "#ff453a" if self.peak[ch] > -6 else ("#ffd60a" if self.peak[ch] > -18 else "#e5e5ea")
            self.c.coords(self.peaks[ch], x0, y, x0 + 12, y)
            self.c.itemconfigure(self.peaks[ch], fill=color)
        else:
            self.c.itemconfigure(self.peaks[ch], fill="#1c1c1e")
