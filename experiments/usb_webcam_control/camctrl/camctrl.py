#!/usr/bin/env python3
"""TUI for controlling the webcam over its CDC-ACM serial interface.

    uv run camctrl.py [/dev/ttyACM0]

The settings and their ranges come from the device (`list`), so this file
needs no change when the firmware gains a setting.

Keys: up/down = move between settings, left/right (or -/+) = step by 1,
shift+left/right (or pgup/pgdn) = big step, home/end = min/max,
(aec_value is shown and stepped as 0-100 on a log scale, with the real
value in brackets),
space = toggle on/off settings, r = re-read everything from the device,
c = capture a still, v = open/close the video window, q = quit.

camctrl owns the video stream: it runs ffmpeg on the UVC device (stream copy,
no re-encode), splits the output into JPEG frames, keeps the newest one and
feeds frames to an ffplay window. A V4L2 device streams to one program at a
time, so other programs can't open the camera while camctrl runs; instead
camctrl serves the stream as MJPEG over HTTP (default http://127.0.0.1:8090/,
--http), which several viewers can open at once:

    ffplay -fflags nobuffer -f mpjpeg http://127.0.0.1:8090/

or a browser, or cv2.VideoCapture("http://127.0.0.1:8090/"). Capture saves the newest frame
with a JSON file of every setting's value (freshly read from the device) and
range, e.g.
captures/20261214-153000.jpg + .json. After a `set`, capture waits for a few
new frames (--settle) so the image shows the new value.
"""

import argparse
import collections
import errno
import grp
import http.server
import json
import math
import os
import pwd
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, IO

import serial
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Footer, Header, RichLog, Static

# Display-only extras, keyed by setting name. Unknown names still work.
LABELS = {
    "wb_mode": ["auto", "sunny", "cloudy", "office", "home"],
    "special_effect": ["none", "negative", "grey", "red", "green", "blue", "sepia"],
}
HINTS = {
    "sharpness": "setting it disables auto sharpness",
    "denoise": "0 = auto",
    "quality": "JPEG qscale, lower = better; too low drops HD frames",
    "awb": "auto white balance",
    "awb_gain": "use wb_mode's fixed gains",
    "aec": "auto exposure",
    "aec2": "night mode",
    "ae_level": "auto exposure target",
    "aec_value": "manual exposure 0-100 (lines), needs aec off",
    "agc": "auto gain",
    "agc_gain": "manual gain, needs agc off",
    "gainceiling": "16 = 1x",
    "bpc": "black pixel correction",
    "wpc": "white pixel correction",
    "raw_gma": "gamma",
    "lenc": "lens shading correction",
    "dcw": "advanced AWB",
    "colorbar": "test pattern",
}
BAR_CELLS = 21

# Settings shown and stepped as a 0-100 position instead of the device value.
# The mapping is logarithmic (value = hi ** (pos / 100), pos 0 = value 0):
# brightness follows the ratio between exposures, so each step changes it by
# the same factor (~8% for 0..2000) instead of being huge at the dark end
# and invisible at the bright end. The device still gets and reports real
# values; captures record those.
POSITION_SCALE = {"aec_value"}
POS_MAX = 100


class SettingRow(Static, can_focus=True):
    """One setting. Shows only what the device reported, never the request."""

    BINDINGS = [
        ("left,minus", "step(-1)", "-1"),
        ("right,plus,equals_sign", "step(1)", "+1"),
        ("shift+left,pagedown", "big_step(-1)", "big -"),
        ("shift+right,pageup", "big_step(1)", "big +"),
        ("home", "goto('min')", "min"),
        ("end", "goto('max')", "max"),
        ("space", "toggle", "toggle"),
        ("up", "app.focus_previous", "prev"),
        ("down", "app.focus_next", "next"),
    ]

    def __init__(self, name: str, lo: int, hi: int) -> None:
        super().__init__(id=f"setting-{name}", classes="setting")
        self.setting = name
        self.lo, self.hi = lo, hi
        self.value: int | None = None   # None = not known yet

    @property
    def is_bool(self) -> bool:
        return (self.lo, self.hi) == (0, 1)

    @property
    def scaled(self) -> bool:
        return self.setting in POSITION_SCALE and self.lo == 0 and self.hi > 1

    def _to_value(self, pos: int) -> int:
        """Device value for a 0-100 position (scaled settings only)."""
        if pos <= 0:
            return 0
        return max(1, min(self.hi, round(self.hi ** (pos / POS_MAX))))

    def _to_pos(self, value: int) -> int:
        """Nearest 0-100 position for a device value (scaled settings only)."""
        if value <= 0:
            return 0
        return max(1, min(POS_MAX, round(POS_MAX * math.log(value) / math.log(self.hi))))

    def on_mount(self) -> None:
        self.refresh_text()

    def set_value(self, value: int) -> None:
        self.value = value
        self.refresh_text()

    def _shown(self) -> str:
        if self.value is None:
            return "?"
        if self.scaled:
            return f"{self._to_pos(self.value)} ({self.value})"
        if self.is_bool:
            return "on" if self.value else "off"
        labels = LABELS.get(self.setting)
        if labels and 0 <= self.value - self.lo < len(labels):
            return f"{self.value} {labels[self.value - self.lo]}"
        return str(self.value)

    def refresh_text(self) -> None:
        lo, hi = (0, POS_MAX) if self.scaled else (self.lo, self.hi)
        span = hi - lo
        cells = min(span + 1, BAR_CELLS)
        if self.value is None:
            filled = 0
        else:
            v = self._to_pos(self.value) if self.scaled else self.value
            frac = (min(max(v, lo), hi) - lo) / span if span else 1
            filled = 1 + round(frac * (cells - 1))
        bar = "■" * filled + "□" * (cells - filled)
        hint = HINTS.get(self.setting, "")
        self.update(Text.assemble(
            f"{self.setting:<15}{self._shown():>11}  {lo:>3} "
            f"[{bar:<{BAR_CELLS}}] {hi:<5} ",
            (hint, "dim")))

    def _step_pos(self, delta: int) -> None:
        """Move a scaled setting by delta positions. Near 0 several positions
        round to the same value; skip those so every keypress changes it."""
        if self.value is None:
            self._set(0)   # reports "unknown"
            return
        pos = self._to_pos(self.value) + delta
        step = 1 if delta > 0 else -1
        while 0 < pos < POS_MAX and self._to_value(pos) == self.value:
            pos += step
        self._set(self._to_value(max(0, min(POS_MAX, pos))))

    def _set(self, target: int) -> None:
        if self.value is None:
            self.app.log_line(f"[yellow]{self.setting} unknown[/], press r to read it")
            return
        target = max(self.lo, min(self.hi, target))
        if target != self.value:
            self.app.send(f"set {self.setting} {target}")

    def action_step(self, delta: int) -> None:
        if self.scaled:
            self._step_pos(delta)
            return
        self._set((self.value or 0) + delta)

    def action_big_step(self, direction: int) -> None:
        if self.scaled:
            self._step_pos(direction * 10)
            return
        self._set((self.value or 0) + direction * max(1, (self.hi - self.lo) // 16))

    def action_goto(self, end: str) -> None:
        self._set(self.lo if end == "min" else self.hi)

    def action_toggle(self) -> None:
        if self.is_bool and self.value is not None:
            self._set(1 - self.value)


# --- video ---

def _jpeg_end(buf: bytearray, start: int) -> int | None:
    """End offset of the JPEG whose SOI is at start, None if it's not all in
    buf yet, or -1 if it's malformed.

    Walks the marker segments to SOS, then scans the entropy-coded data, where
    a real marker is 0xFF followed by anything but 00 (stuffing), D0-D7
    (restart markers) or FF (fill). Walking the segments means an EOI inside a
    segment (e.g. an EXIF thumbnail) can't end the frame early.
    """
    n = len(buf)
    i = start + 2
    while True:
        if i + 2 > n:
            return None
        if buf[i] != 0xFF:
            return -1
        m = buf[i + 1]
        if m == 0xFF:                      # fill byte before a marker
            i += 1
            continue
        if m == 0xD9:                      # EOI
            return i + 2
        if 0xD0 <= m <= 0xD7 or m == 0x01:  # markers without a length
            i += 2
            continue
        if i + 4 > n:
            return None
        i += 2 + ((buf[i + 2] << 8) | buf[i + 3])
        if m != 0xDA:                      # not SOS: next marker follows
            continue
        while True:                        # entropy-coded data
            j = buf.find(b"\xff", i)
            if j < 0 or j + 1 >= n:
                return None
            nxt = buf[j + 1]
            if nxt == 0xFF:
                i = j + 1
            elif nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                i = j + 2
            else:
                i = j
                break


def split_jpeg(buf: bytearray) -> tuple[bytes | None, int]:
    """Take the first JPEG out of buf. Returns (frame, n): the caller drops the
    first n bytes. frame None with n 0 means wait for more data."""
    s = buf.find(b"\xff\xd8")
    if s < 0:
        return None, max(0, len(buf) - 1)   # keep a trailing 0xFF
    end = _jpeg_end(buf, s)
    if end is None:
        return None, s
    if end < 0:
        return None, s + 2                  # skip a broken frame
    return bytes(buf[s:end]), end


def _drain(pipe: IO[bytes], keep: collections.deque) -> None:
    """Read a stderr pipe so the process never blocks on it; keep the tail."""
    for line in pipe:
        keep.append(line.decode(errors="replace").strip())


class VideoStream:
    """ffmpeg reads the camera; a thread splits its stdout into JPEG frames.

    The newest frame and its number are kept for capture. An optional ffplay
    window is fed by its own thread, which always sends the newest frame and
    skips the rest, so a slow viewer can't hold up the stream or capture.
    """

    def __init__(self, device: str, size: str, log: Callable[[str], None]) -> None:
        self.device = device
        self.size = size
        self.log = log
        self.cond = threading.Condition()   # guards everything below
        self.frame: bytes | None = None
        self.frame_time = 0.0
        self.seq = 0                        # frames received so far
        self.ffmpeg: subprocess.Popen | None = None
        self.ffplay: subprocess.Popen | None = None

    @property
    def running(self) -> bool:
        return self.ffmpeg is not None and self.ffmpeg.poll() is None

    @property
    def viewing(self) -> bool:
        return self.ffplay is not None and self.ffplay.poll() is None

    def start(self) -> None:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-f", "v4l2", "-input_format", "mjpeg",
               "-video_size", self.size, "-i", self.device,
               "-c:v", "copy", "-flush_packets", "1", "-f", "mjpeg", "pipe:1"]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0)
        err: collections.deque = collections.deque(maxlen=5)
        threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True).start()
        threading.Thread(target=self._read, args=(proc, err), daemon=True).start()
        self.ffmpeg = proc

    def _read(self, proc: subprocess.Popen, err: collections.deque) -> None:
        buf = bytearray()
        while chunk := proc.stdout.read(65536):
            buf += chunk
            while True:
                frame, n = split_jpeg(buf)
                del buf[:n]
                if frame is not None:
                    with self.cond:
                        self.frame = frame
                        self.frame_time = time.time()
                        self.seq += 1
                        self.cond.notify_all()
                elif n == 0:
                    break
            if len(buf) > 4 << 20:          # no frame end in 4 MiB: resync
                buf.clear()
        code = proc.wait()
        with self.cond:
            self.cond.notify_all()          # wake a waiting capture
        if proc is self.ffmpeg:             # not a deliberate stop
            why = err[-1] if err else f"ffmpeg exit {code}"
            self.log(f"[red]video stopped:[/] {why}; press v to restart")

    def open_view(self) -> None:
        cmd = ["ffplay", "-hide_banner", "-loglevel", "error",
               "-window_title", f"camctrl {self.device}",
               # Low latency: no probing or buffering, timestamps from arrival
               # so playback runs at the camera's rate, drop late frames.
               "-fflags", "nobuffer", "-flags", "low_delay", "-framedrop",
               "-probesize", "32", "-analyzeduration", "0",
               "-use_wallclock_as_timestamps", "1",
               "-f", "mjpeg", "-i", "pipe:0"]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, bufsize=0)
        err: collections.deque = collections.deque(maxlen=5)
        threading.Thread(target=_drain, args=(proc.stderr, err), daemon=True).start()
        threading.Thread(target=self._feed, args=(proc, err), daemon=True).start()
        self.ffplay = proc

    def _feed(self, proc: subprocess.Popen, err: collections.deque) -> None:
        sent = self.seq
        try:
            while proc.poll() is None:
                with self.cond:
                    self.cond.wait_for(lambda: self.seq > sent or proc.poll() is not None,
                                       timeout=0.5)
                    if self.seq == sent:
                        continue
                    frame, sent = self.frame, self.seq
                proc.stdin.write(frame)
        except (BrokenPipeError, OSError):
            pass
        proc.wait()
        if proc is self.ffplay:             # closed from its window, or crashed
            self.ffplay = None
            why = f": {err[-1]}" if err else ""
            self.log(f"video window closed{why}; press v to reopen")

    def close_view(self) -> None:
        proc, self.ffplay = self.ffplay, None
        if proc is not None:
            proc.terminate()

    def stop(self) -> None:
        self.close_view()
        proc, self.ffmpeg = self.ffmpeg, None
        if proc is not None:
            proc.terminate()

    def wait_frame(self, min_seq: int, timeout: float) -> tuple[bytes, int, float] | None:
        """Newest frame once frame number min_seq has arrived, else None."""
        with self.cond:
            ok = self.cond.wait_for(
                lambda: self.seq >= min_seq and self.frame is not None or not self.running,
                timeout=timeout)
            if not ok or self.frame is None or self.seq < min_seq:
                return None
            return self.frame, self.seq, self.frame_time


BOUNDARY = "camctrlframe"


class StreamServer(http.server.ThreadingHTTPServer):
    """Serves the newest frames as multipart MJPEG, one thread per client.

    Like the ffplay feed, each client always gets the newest frame and skips
    the rest, so a slow client only slows itself. Clients stay connected
    across a stream restart (v after a replug).
    """
    daemon_threads = True

    def __init__(self, addr: tuple[str, int], video: "VideoStream",
                 log: Callable[[str], None]) -> None:
        self.video = video
        self.log = log
        self.closing = False
        super().__init__(addr, StreamHandler)

    def close(self) -> None:
        self.closing = True
        with self.video.cond:
            self.video.cond.notify_all()    # wake clients waiting for a frame
        self.shutdown()
        self.server_close()


class StreamHandler(http.server.BaseHTTPRequestHandler):
    server: StreamServer

    def do_GET(self) -> None:
        if self.path not in ("/", "/stream", "/stream.mjpg"):
            self.send_error(404)
            return
        v, srv = self.server.video, self.server
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        who = f"{self.client_address[0]}:{self.client_address[1]}"
        srv.log(f"stream client {who} connected")
        sent = v.seq - 1 if v.frame is not None else v.seq   # send the newest at once
        try:
            while not srv.closing:
                with v.cond:
                    v.cond.wait_for(lambda: v.seq > sent or srv.closing, timeout=0.5)
                    if v.seq == sent or v.frame is None or srv.closing:
                        continue
                    frame, sent = v.frame, v.seq
                self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                                 f"Content-Length: {len(frame)}\r\n\r\n".encode())
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
        except OSError:                     # client went away
            pass
        srv.log(f"stream client {who} disconnected")

    def log_message(self, format: str, *args) -> None:
        pass    # stderr would scribble over the TUI


class CamCtrl(App):
    TITLE = "camctrl"
    CSS = """
    #settings { height: 1fr; }
    .setting { padding: 0 2; }
    .setting:focus { background: $boost; text-style: bold; }
    RichLog { height: 10; border: round $accent; }
    """
    BINDINGS = [
        ("r", "reread", "Re-read"),
        ("c", "capture", "Capture"),
        ("v", "view", "Video"),
        ("q", "quit", "Quit"),
    ]

    def __init__(self, port: str, timeout: float, video: str, size: str,
                 settle: int, out_dir: Path, view: bool,
                 http_addr: tuple[str, int] | None) -> None:
        super().__init__()
        self.port = port
        self.timeout = timeout
        self.video = VideoStream(video, size, self._log_from_thread)
        self.settle = settle
        self.out_dir = out_dir
        self.view = view
        self.http_addr = http_addr
        self.http: StreamServer | None = None
        # Capture waits for this frame number: `settle` frames after the last set.
        self.settled_seq = 0
        self._fps_seq = 0
        self.ser: serial.Serial | None = None
        # (name, min, max) from the device's `list` reply.
        self.settings: list[tuple[str, int, int]] = []
        # Thread workers can overlap; this keeps one request/reply on the
        # port at a time (and guards self.ser).
        self.port_lock = threading.Lock()

    def compose(self) -> ComposeResult:
        yield Header()
        yield VerticalScroll(id="settings")
        yield RichLog(id="log", markup=True)
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = self.port
        self.log_line(f"port {self.port}, timeout {self.timeout:.1f} s")
        self.action_reread()
        self.start_video()
        self.start_http()
        self.set_interval(1.0, self._show_fps)

    def log_line(self, msg: str) -> None:
        self.query_one(RichLog).write(f"{time.strftime('%H:%M:%S')}  {msg}")

    def _log_from_thread(self, msg: str) -> None:
        try:
            self.call_from_thread(self.log_line, msg)
        except RuntimeError:
            pass    # app already shutting down

    def _show_fps(self) -> None:
        v = self.video
        fps = f"{v.seq - self._fps_seq} fps" if v.running else "no video"
        self._fps_seq = v.seq
        self.sub_title = f"{self.port}  {v.device} {v.size} {fps}"

    def start_video(self) -> None:
        if shutil.which("ffmpeg") is None:
            self.log_line("[red]video needs ffmpeg[/] on the PATH")
            return
        self.video.stop()
        self.video.start()
        self.log_line(f"video {self.video.device} ({self.video.size})")
        if self.view:
            self.open_view()

    def start_http(self) -> None:
        if self.http_addr is None:
            return
        host, port = self.http_addr
        try:
            self.http = StreamServer(self.http_addr, self.video, self._log_from_thread)
        except OSError as e:
            self.log_line(f"[red]can't serve the stream on {host}:{port}:[/] {e.strerror}")
            return
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.log_line(f"stream at http://{host}:{port}/  "
                      f"(ffplay -fflags nobuffer -f mpjpeg http://{host}:{port}/)")

    def open_view(self) -> None:
        if shutil.which("ffplay") is None:
            self.log_line("[red]video window needs ffplay[/] on the PATH")
            return
        self.video.open_view()

    def action_view(self) -> None:
        if not self.video.running:
            self.view = True
            self.start_video()
        elif self.video.viewing:
            self.video.close_view()
            self.log_line("video window closed; capture still works")
        else:
            self.open_view()

    def action_reread(self) -> None:
        self.send(sync=True)

    def action_capture(self) -> None:
        if not self.video.running:
            self.log_line("[red]no video[/], press v to start it")
            return
        self.capture()

    # --- serial, runs in worker threads ---

    def _log_access_hint(self, e: OSError) -> None:
        # Worker thread. pyserial copies errno onto SerialException.
        if e.errno == errno.EACCES and (hint := port_access_hint(self.port)):
            self.call_from_thread(self.log_line, f"[yellow]{hint}[/]")

    def _open(self) -> serial.Serial:
        ser = serial.Serial(self.port, timeout=self.timeout)
        time.sleep(0.05)
        ser.reset_input_buffer()
        return ser

    def _request(self, cmd: str) -> tuple[str | None, float]:
        """Send one line, return (reply without newline or None on timeout, rtt ms)."""
        assert self.ser is not None
        self.ser.reset_input_buffer()   # drop a late reply to an earlier timeout
        t0 = time.perf_counter()
        self.ser.write(cmd.encode() + b"\n")
        self.ser.flush()
        reply = self.ser.read_until(b"\n")
        rtt = (time.perf_counter() - t0) * 1000.0
        if not reply.endswith(b"\n"):
            return None, rtt
        return reply.decode(errors="replace").strip(), rtt

    def _sync(self) -> None:
        """Fetch the setting list, rebuild the rows, then read every value."""
        reply, rtt = self._request("list")
        self.call_from_thread(self._on_list, reply, rtt)
        for name, _, _ in self.settings:
            cmd = f"get {name}"
            reply, rtt = self._request(cmd)
            self.call_from_thread(self._on_reply, cmd, reply, rtt)

    def _read_settings(self) -> dict[str, int | None]:
        """Fresh `get` of every setting; also updates the rows."""
        values: dict[str, int | None] = {}
        for name, _, _ in self.settings:
            cmd = f"get {name}"
            reply, rtt = self._request(cmd)
            self.call_from_thread(self._on_reply, cmd, reply, rtt)
            words = (reply or "").split()
            try:
                ok = len(words) == 2 and words[0] == name
                values[name] = int(words[1]) if ok else None
            except ValueError:
                values[name] = None
        return values

    @work(thread=True)
    def capture(self) -> None:
        # Hold the port lock throughout so no set lands between the frame and
        # the settings read.
        with self.port_lock:
            try:
                if self.ser is None:
                    self.ser = self._open()
                    self._sync()
                got = self.video.wait_frame(max(self.settled_seq, self.video.seq),
                                            timeout=2.0)
                if got is None:
                    self.call_from_thread(self.log_line,
                                          "capture [red]failed:[/] no frame from the camera")
                    return
                frame, seq, frame_time = got
                stamp = datetime.fromtimestamp(frame_time)
                self.out_dir.mkdir(parents=True, exist_ok=True)
                base = self.out_dir / stamp.strftime("%Y%m%d-%H%M%S")
                n = 1
                while base.with_suffix(".jpg").exists():
                    n += 1
                    base = self.out_dir / f"{stamp:%Y%m%d-%H%M%S}-{n}"
                img = base.with_suffix(".jpg")
                img.write_bytes(frame)
                settings = self._read_settings()
                meta = {
                    "image": img.name,
                    "time": stamp.isoformat(timespec="milliseconds"),
                    "frame": seq,
                    "video_device": self.video.device,
                    "video_size": self.video.size,
                    "settle_frames": self.settle,
                    "serial_port": self.port,
                    "settings": {
                        name: {"value": settings.get(name), "min": lo, "max": hi}
                        for name, lo, hi in self.settings
                    },
                }
                base.with_suffix(".json").write_text(json.dumps(meta, indent=2) + "\n")
                missing = [k for k, v in settings.items() if v is None]
                note = f", [yellow]no value for {' '.join(missing)}[/]" if missing else ""
                self.call_from_thread(self.log_line,
                                      f"saved [green]{img}[/] + .json{note}")
            except (serial.SerialException, OSError) as e:
                if self.ser is not None:
                    self.ser.close()
                self.ser = None
                self.call_from_thread(self.log_line, f"[red]capture error:[/] {e}")
                self._log_access_hint(e)

    @work(thread=True)
    def send(self, *cmds: str, sync: bool = False) -> None:
        with self.port_lock:
            try:
                if self.ser is None:
                    self.ser = self._open()
                    sync = True   # fresh port (start-up or after replug)
                if sync:
                    self._sync()
                for cmd in cmds:
                    reply, rtt = self._request(cmd)
                    self.call_from_thread(self._on_reply, cmd, reply, rtt)
            except (serial.SerialException, OSError) as e:
                # Drop the handle so the next request reopens (e.g. after replug).
                if self.ser is not None:
                    self.ser.close()
                self.ser = None
                self.call_from_thread(self.log_line, f"[red]serial error:[/] {e}")
                self._log_access_hint(e)

    # --- back on the UI thread ---

    async def _on_list(self, reply: str | None, rtt: float) -> None:
        words = (reply or "").split()
        if not words or words[0] != "list":
            self.log_line(f"list → [red]{reply or 'no reply'}[/] ({rtt:.0f} ms)")
            return
        settings = []
        for item in words[1:]:
            try:
                name, lo, hi = item.split(":")
                settings.append((name, int(lo), int(hi)))
            except ValueError:
                self.log_line(f"list: [red]bad item[/] {item!r}")
        self.log_line(f"list → [green]{len(settings)} settings[/] ({rtt:.2f} ms)")
        if settings == self.settings:
            return
        self.settings = settings
        container = self.query_one("#settings", VerticalScroll)
        await container.remove_children()
        # Awaited so the rows exist before the worker's get replies arrive.
        await container.mount_all(SettingRow(n, lo, hi) for n, lo, hi in settings)
        if settings:
            self.query(SettingRow).first().focus()

    def _on_reply(self, cmd: str, reply: str | None, rtt: float) -> None:
        if reply is None:
            self.log_line(f"{cmd} → [red]no reply[/] after {rtt:.0f} ms")
            return
        words = reply.split()
        if words and words[0] == "err":
            self.log_line(f"{cmd} → [red]{reply}[/] ({rtt:.2f} ms)")
            return
        if len(words) == 2:
            row = next(self.query(f"#setting-{words[0]}").results(SettingRow), None)
            try:
                value = int(words[1])
            except ValueError:
                value = None
            if row is not None and value is not None:
                row.set_value(value)
                if cmd.startswith("set "):
                    self.settled_seq = self.video.seq + self.settle
                # Gets are routine (startup/re-read); only log changes.
                if not cmd.startswith("get "):
                    self.log_line(f"{cmd} → [green]{reply}[/] ({rtt:.2f} ms)")
                return
        self.log_line(f"{cmd} → [red]unexpected reply[/] {reply!r} ({rtt:.2f} ms)")

    def on_unmount(self) -> None:
        if self.http is not None:
            self.http.close()
        self.video.stop()
        if self.ser is not None:
            self.ser.close()


def port_access_hint(port: str) -> str | None:
    """If we can't read/write `port`, say which group grants access and how to join it."""
    try:
        gid = os.stat(port).st_gid
    except OSError:
        return None   # missing: not a permission problem (may be unplugged)
    if os.access(port, os.R_OK | os.W_OK):
        return None
    try:
        g = grp.getgrgid(gid)
        group, members = g.gr_name, g.gr_mem
    except KeyError:
        group, members = str(gid), []
    me = pwd.getpwuid(os.getuid())
    user = me.pw_name
    msg = f"permission denied on {port} (group '{group}')."
    if gid in os.getgroups():
        return msg + "\nYou are already in that group; check the device's mode (ls -l)."
    if gid == me.pw_gid or user in members:
        return (msg + f"\nYou are in '{group}' but this login session started before you were"
                f" added: log out and back in (or run 'newgrp {group}').")
    return (msg + f"\nAdd yourself to '{group}', then log out and back in:"
            f"\n    sudo usermod -aG {group} {user}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port", nargs="?", default="/dev/ttyACM0")
    ap.add_argument("--timeout", type=float, default=1.0,
                    help="seconds to wait for a reply (default 1)")
    ap.add_argument("--video", default="/dev/video0",
                    help="UVC video device (default /dev/video0)")
    ap.add_argument("--size", default="320x240",
                    help="video resolution, one the device offers")
    ap.add_argument("--settle", type=int, default=5,
                    help="frames capture waits for after a setting change (default 5)")
    ap.add_argument("--out", type=Path, default=Path("captures"),
                    help="directory for captures (default ./captures)")
    ap.add_argument("--no-view", action="store_true",
                    help="start without the video window (v opens it)")
    ap.add_argument("--http", default="127.0.0.1:8090", metavar="[HOST:]PORT",
                    help="serve the video as MJPEG over HTTP for other programs"
                         " (default 127.0.0.1:8090; 0.0.0.0:PORT for other machines;"
                         " 'off' to disable)")
    args = ap.parse_args()
    http_addr = None
    if args.http != "off":
        host, _, port = args.http.rpartition(":")
        try:
            http_addr = (host or "127.0.0.1", int(port))
        except ValueError:
            ap.error(f"--http: expected [HOST:]PORT or off, got {args.http!r}")
    hint = port_access_hint(args.port)
    if hint:
        sys.exit(f"error: {hint}")
    CamCtrl(args.port, args.timeout, args.video, args.size, args.settle,
            args.out, not args.no_view, http_addr).run()


if __name__ == "__main__":
    main()
