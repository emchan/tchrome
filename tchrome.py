#!/usr/bin/env python3
"""
tchrome - text-based Chromium browser for sixel terminals.

Renders a headless Chromium session into the terminal using sixel graphics.
Input (keyboard/mouse) is forwarded over CDP.

Inspired by https://github.com/emchan/vnt (VNC->sixel) and brow6el.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import ctypes.util
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import traceback
import tty
import threading
import queue
from collections import deque
from dataclasses import dataclass
from typing import Optional


_PROFILE_DIR = os.path.expanduser("~/.tchrome")
_FAULTHANDLER_FILE = None


def set_profile_dir(path: str) -> None:
    global _PROFILE_DIR
    _PROFILE_DIR = path
    os.makedirs(_PROFILE_DIR, exist_ok=True)


def profile_path(*parts: str) -> str:
    os.makedirs(_PROFILE_DIR, exist_ok=True)
    return os.path.join(_PROFILE_DIR, *parts)


def tlog(msg: str) -> None:
    try:
        with open(profile_path("tchrome.log"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

from PIL import Image, ImageChops, ImageDraw
import websockets


# --- ANSI / terminal control -------------------------------------------------

ESC = "\x1b"
BEL = "\x07"


def esc(seq: str) -> bytes:
    return (ESC + seq).encode("ascii")


@dataclass
class TermSize:
    rows: int
    cols: int
    pixel_w: int
    pixel_h: int
    cell_w: int
    cell_h: int


def query_terminal_size(
    fd: int,
    cell_override: Optional[tuple[int, int]] = None,
    last_raw: Optional[tuple[int, int, int, int]] = None,
    last_good_cell: Optional[tuple[int, int]] = None,
    stale_axes: tuple[bool, bool] = (False, False),
    reported_pixel_size: Optional[tuple[int, int]] = None,
) -> tuple[TermSize, tuple[int, int, int, int]]:
    # TIOCGWINSZ: rows, cols, xpixel, ypixel
    try:
        rows, cols, xpix, ypix = struct.unpack("HHHH", fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8))
    except Exception:
        sz = shutil.get_terminal_size((80, 24))
        rows, cols, xpix, ypix = sz.lines, sz.columns, 0, 0

    if rows <= 0:
        rows = 24
    if cols <= 0:
        cols = 80

    raw = (rows, cols, xpix, ypix)

    # Some terminals report stale pixel dimensions on resize; ignore an axis that
    # didn't change while its cell count did. Once an axis is known stale, keep
    # treating the same reported value as stale until it changes.
    stale_x, stale_y = stale_axes
    if last_raw is not None:
        lrows, lcols, lxpix, lypix = last_raw
        if xpix > 0 and lxpix > 0 and xpix == lxpix and cols != lcols:
            stale_x = True
        if ypix > 0 and lypix > 0 and ypix == lypix and rows != lrows:
            stale_y = True
        if xpix > 0 and lxpix > 0 and xpix != lxpix:
            stale_x = False
        if ypix > 0 and lypix > 0 and ypix != lypix:
            stale_y = False
    if stale_x:
        xpix = 0
    if stale_y:
        ypix = 0

    # Prefer terminal-reported pixel size (e.g. CSI 14t) over ioctl pixels.
    # ioctl xpixel/ypixel is often stale/fake (e.g. constant 640x480).
    if reported_pixel_size:
        rw, rh = reported_pixel_size
        if rw > 0:
            xpix = rw
        if rh > 0:
            ypix = rh

    if cell_override:
        cw, ch = cell_override
        pixel_w = xpix if xpix > 0 else cols * cw
        pixel_h = ypix if ypix > 0 else rows * ch
    else:
        cw = max(1, xpix // cols) if xpix > 0 and cols > 0 else None
        ch = max(1, ypix // rows) if ypix > 0 and rows > 0 else None
        if cw is None and last_good_cell and last_good_cell[0] > 0:
            cw = last_good_cell[0]
        if ch is None and last_good_cell and last_good_cell[1] > 0:
            ch = last_good_cell[1]
        if cw is None and ch is None:
            # Fallback when terminal reports no pixel size; override via --cell-size.
            cw, ch = 10, 20
        elif cw is None:
            cw = max(1, ch // 2)
        elif ch is None:
            ch = max(1, cw * 2)
        pixel_w = xpix if xpix > 0 else cols * cw
        pixel_h = ypix if ypix > 0 else rows * ch

    # Ensure consistency
    cw = max(1, pixel_w // cols)
    ch = max(1, pixel_h // rows)
    return TermSize(rows=rows, cols=cols, pixel_w=pixel_w, pixel_h=pixel_h, cell_w=cw, cell_h=ch), raw


class Terminal:
    def __init__(self, fd: int = 0, out_fd: int = 1, cell_override=None):
        self.fd = fd
        self.out_fd = out_fd
        self.cell_override = cell_override
        self.orig_termios = None
        self._last_raw: Optional[tuple[int, int, int, int]] = None
        self._last_good_cell: Optional[tuple[int, int]] = None
        self._stale_axes: tuple[bool, bool] = (False, False)
        self._reported_pixel_size: Optional[tuple[int, int]] = None
        self._sixel_supported: Optional[bool] = None
        self.size, self._last_raw = query_terminal_size(
            fd, cell_override, self._last_raw, self._last_good_cell, self._stale_axes, self._reported_pixel_size
        )
        self._stale_axes = self._compute_stale_axes(self._last_raw, None, self._stale_axes)
        self._update_last_good_cell(self._last_raw)

    def write(self, data: bytes) -> None:
        os.write(self.out_fd, data)

    def write_str(self, s: str) -> None:
        self.write(s.encode("utf-8", errors="replace"))

    def enter(self) -> None:
        self.orig_termios = termios.tcgetattr(self.fd)
        tty.setraw(self.fd)
        # Alternate screen, hide cursor, enable mouse (SGR + button events + motion/hover),
        # DECSDM reset (sixel display mode: image at cursor position, no scroll),
        # shared palette (DEC mode 1070 reset = shared), clear screen.
        self.write(
            esc("[?1049h")  # alt screen
            + esc("[?25l")  # hide cursor
            + esc("[?1000h")  # mouse button
            + esc("[?1002h")  # button-event motion
            + esc("[?1003h")  # any-event motion (hover)
            + esc("[?1006h")  # SGR mouse
            + esc("[?80l")   # DECSDM reset: sixel display mode (no scroll)
            + esc("[?1070l") # shared sixel palette
            + esc("[2J")
            + esc("[H")
        )
        self.request_pixel_size()
        self.request_device_attributes()
        self.flush()

    def leave(self) -> None:
        try:
            self.write(
                esc("[?1006l")
                + esc("[?1003l")
                + esc("[?1002l")
                + esc("[?1000l")
                + esc("[?25h")
                + esc("[?1049l")
                + esc("[0m")
            )
            self.flush()
        finally:
            if self.orig_termios is not None:
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.orig_termios)

    def flush(self) -> None:
        try:
            os.fsync(self.out_fd)
        except OSError:
            pass

    def refresh_size(self) -> TermSize:
        prev_raw = self._last_raw
        self.size, raw = query_terminal_size(
            self.fd, self.cell_override, self._last_raw, self._last_good_cell, self._stale_axes, self._reported_pixel_size
        )
        new_stale = self._compute_stale_axes(raw, prev_raw, self._stale_axes)
        if self._last_good_cell and (new_stale[0] and not self._stale_axes[0] or new_stale[1] and not self._stale_axes[1]):
            gcw, gch = self._last_good_cell
            if new_stale[0] and not self._stale_axes[0]:
                gcw = 0
            if new_stale[1] and not self._stale_axes[1]:
                gch = 0
            self._last_good_cell = (gcw, gch) if (gcw > 0 or gch > 0) else None
        self._stale_axes = new_stale
        self._last_raw = raw
        self._update_last_good_cell(raw, prev_raw)
        return self.size

    def _compute_stale_axes(
        self,
        raw: tuple[int, int, int, int],
        prev_raw: Optional[tuple[int, int, int, int]],
        stale_axes: tuple[bool, bool],
    ) -> tuple[bool, bool]:
        rows, cols, xpix, ypix = raw
        stale_x, stale_y = stale_axes
        if prev_raw is not None:
            lrows, lcols, lxpix, lypix = prev_raw
            if xpix > 0 and lxpix > 0 and xpix == lxpix and cols != lcols:
                stale_x = True
            if ypix > 0 and lypix > 0 and ypix == lypix and rows != lrows:
                stale_y = True
            if xpix > 0 and lxpix > 0 and xpix != lxpix:
                stale_x = False
            if ypix > 0 and lypix > 0 and ypix != lypix:
                stale_y = False
        return (stale_x, stale_y)

    def _update_last_good_cell(
        self,
        raw: tuple[int, int, int, int],
        prev_raw: Optional[tuple[int, int, int, int]] = None,
    ) -> None:
        rows, cols, xpix, ypix = raw
        stale_x, stale_y = self._stale_axes
        good_w = xpix > 0 and cols > 0 and not stale_x and not (prev_raw and xpix == prev_raw[2] and cols != prev_raw[1])
        good_h = ypix > 0 and rows > 0 and not stale_y and not (prev_raw and ypix == prev_raw[3] and rows != prev_raw[0])
        if good_w or good_h:
            gcw = self._last_good_cell[0] if self._last_good_cell and self._last_good_cell[0] > 0 else max(1, self.size.cell_w)
            gch = self._last_good_cell[1] if self._last_good_cell and self._last_good_cell[1] > 0 else max(1, self.size.cell_h)
            cw = max(1, xpix // cols) if good_w else gcw
            ch = max(1, ypix // rows) if good_h else gch
            self._last_good_cell = (cw, ch)

    def request_pixel_size(self) -> None:
        # CSI 14t requests terminal window size in pixels; response is CSI 4 ; h ; w t
        try:
            self.write(esc("[14t"))
        except Exception:
            pass

    def set_reported_pixel_size(self, pixel_w: int, pixel_h: int) -> None:
        if pixel_w > 0 and pixel_h > 0:
            self._reported_pixel_size = (pixel_w, pixel_h)

    def request_device_attributes(self) -> None:
        try:
            self.write(esc("[c"))
        except Exception:
            pass

    def set_sixel_supported(self, supported: bool) -> None:
        self._sixel_supported = supported

    def move_to(self, row1: int, col1: int) -> None:
        self.write(esc(f"[{max(1,row1)};{max(1,col1)}H"))

    def clear(self) -> None:
        self.write(esc("[2J") + esc("[H"))


# --- Sixel encoding ----------------------------------------------------------

_LIBSIXEL = None
_LIBSIXEL_TRIED = False
_SIXEL_DIFFUSE = {
    "auto": 0,
    "none": 1,
    "atkinson": 2,
    "fs": 3,
    "jajuni": 4,
    "stucki": 5,
    "burkes": 6,
    "a_dither": 7,
    "x_dither": 8,
}


def _load_libsixel():
    global _LIBSIXEL, _LIBSIXEL_TRIED
    if _LIBSIXEL_TRIED:
        return _LIBSIXEL
    _LIBSIXEL_TRIED = True
    name = ctypes.util.find_library("sixel")
    if not name:
        return None
    try:
        lib = ctypes.CDLL(name)
        SIXELSTATUS = ctypes.c_int
        write_cb_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_char), ctypes.c_int, ctypes.c_void_p)
        lib.sixel_output_new.argtypes = [ctypes.POINTER(ctypes.c_void_p), write_cb_t, ctypes.c_void_p, ctypes.c_void_p]
        lib.sixel_output_new.restype = SIXELSTATUS
        lib.sixel_output_unref.argtypes = [ctypes.c_void_p]
        lib.sixel_output_unref.restype = None
        lib.sixel_dither_new.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_void_p]
        lib.sixel_dither_new.restype = SIXELSTATUS
        lib.sixel_dither_initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        lib.sixel_dither_initialize.restype = SIXELSTATUS
        lib.sixel_dither_set_diffusion_type.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.sixel_dither_set_diffusion_type.restype = None
        lib.sixel_dither_unref.argtypes = [ctypes.c_void_p]
        lib.sixel_dither_unref.restype = None
        lib.sixel_encode.argtypes = [ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
        lib.sixel_encode.restype = SIXELSTATUS
        lib._sixel_write_cb_t = write_cb_t
        _LIBSIXEL = lib
    except Exception:
        _LIBSIXEL = None
    return _LIBSIXEL


def libsixel_available() -> bool:
    return _load_libsixel() is not None


def _encode_sixel_libsixel(rgb_bytes: bytes, width: int, height: int, colors: int = 256, dither: str = "auto") -> bytes:
    lib = _load_libsixel()
    if lib is None:
        raise RuntimeError("libsixel not available")
    buf = bytearray()

    @lib._sixel_write_cb_t
    def write_cb(data, size, priv):
        buf.extend(ctypes.string_at(data, size))
        return size

    out = ctypes.c_void_p()
    rc = lib.sixel_output_new(ctypes.byref(out), write_cb, None, None)
    if rc != 0:
        raise RuntimeError(f"sixel_output_new failed: {rc}")
    dither_ctx = ctypes.c_void_p()
    try:
        ncolors = max(2, min(256, int(colors or 256)))
        rc = lib.sixel_dither_new(ctypes.byref(dither_ctx), ncolors, None)
        if rc != 0:
            raise RuntimeError(f"sixel_dither_new failed: {rc}")
        pixels = (ctypes.c_ubyte * len(rgb_bytes)).from_buffer_copy(rgb_bytes)
        SIXEL_PIXELFORMAT_RGB888 = 3
        SIXEL_LARGE_AUTO = 0
        SIXEL_REP_AUTO = 0
        SIXEL_QUALITY_AUTO = 0
        rc = lib.sixel_dither_initialize(dither_ctx, pixels, width, height, SIXEL_PIXELFORMAT_RGB888, SIXEL_LARGE_AUTO, SIXEL_REP_AUTO, SIXEL_QUALITY_AUTO)
        if rc != 0:
            raise RuntimeError(f"sixel_dither_initialize failed: {rc}")
        diffuse = _SIXEL_DIFFUSE.get(str(dither).lower(), 0)
        lib.sixel_dither_set_diffusion_type(dither_ctx, diffuse)
        rc = lib.sixel_encode(pixels, width, height, 3, dither_ctx, out)
        if rc != 0:
            raise RuntimeError(f"sixel_encode failed: {rc}")
    finally:
        if dither_ctx:
            lib.sixel_dither_unref(dither_ctx)
        if out:
            lib.sixel_output_unref(out)
    return bytes(buf)


def _encode_sixel_img2sixel(image_bytes: bytes, colors: int = 256, dither: str = "auto") -> bytes:
    cmd = ["img2sixel", "-"]
    if colors and colors != 256:
        cmd.extend(["-p", str(colors)])
    if dither and dither != "auto":
        cmd.extend(["-d", dither])
    p = subprocess.run(
        cmd,
        input=image_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if p.returncode != 0:
        raise RuntimeError(f"img2sixel failed: {p.stderr.decode('utf-8', 'replace')[:200]}")
    return p.stdout


def encode_sixel(rgb_bytes: bytes, width: int, height: int, colors: int = 256, dither: str = "auto", method: str = "auto") -> bytes:
    """Encode raw RGB pixels to a sixel DCS sequence. Uses libsixel when available/requested, else img2sixel."""
    if method == "libsixel":
        return _encode_sixel_libsixel(rgb_bytes, width, height, colors, dither)
    if method == "img2sixel":
        buf = __import__("io").BytesIO()
        Image.frombytes("RGB", (width, height), rgb_bytes).save(buf, format="JPEG", quality=95)
        return _encode_sixel_img2sixel(buf.getvalue(), colors, dither)
    # auto
    lib = _load_libsixel()
    if lib is not None:
        try:
            return _encode_sixel_libsixel(rgb_bytes, width, height, colors, dither)
        except Exception:
            pass
    buf = __import__("io").BytesIO()
    Image.frombytes("RGB", (width, height), rgb_bytes).save(buf, format="JPEG", quality=95)
    return _encode_sixel_img2sixel(buf.getvalue(), colors, dither)


def apply_retro_mode(img: Image.Image, mode: str, phase: int = 0, scan_thickness: int = 1) -> Image.Image:
    if mode == "none":
        return img
    gray = img.convert("L")
    if mode == "mono":
        return Image.merge("RGB", (gray, gray, gray))
    if mode in ("green", "green_flicker"):
        img = Image.merge("RGB", (Image.new("L", img.size, 0), gray, Image.new("L", img.size, 0)))
    elif mode in ("amber", "amber_flicker"):
        amber_g = gray.point(lambda p: int(p * 176 / 255))
        img = Image.merge("RGB", (gray, amber_g, Image.new("L", img.size, 0)))
    else:
        return img
    if mode in ("green_flicker", "amber_flicker"):
        w, h = img.size
        dark = 60
        t = max(1, int(scan_thickness))
        scan = Image.new("L", (1, h))
        scan.putdata([255 if (((y + phase) // t) % 2) == 0 else dark for y in range(h)])
        scan = scan.resize((w, h), Image.NEAREST)
        mask = Image.merge("RGB", (scan, scan, scan))
        img = ImageChops.multiply(img, mask)
    return img


def _draw_hover_x(img: Image.Image, hover_pos: Optional[tuple[int, int]]) -> Image.Image:
    if not hover_pos:
        return img
    x, y = hover_pos
    if x < 0 or y < 0 or x >= img.size[0] or y >= img.size[1]:
        return img
    img = img.copy()
    draw = ImageDraw.Draw(img)
    size = 8
    color = (80, 255, 120)
    outline = (0, 0, 0)
    # outline for visibility
    for dx, dy in ((1,0),(-1,0),(0,1),(0,-1)):
        draw.line((x - size + dx, y - size + dy, x + size + dx, y + size + dy), fill=outline, width=3)
        draw.line((x - size + dx, y + size + dy, x + size + dx, y - size + dy), fill=outline, width=3)
    draw.line((x - size, y - size, x + size, y + size), fill=color, width=2)
    draw.line((x - size, y + size, x + size, y - size), fill=color, width=2)
    return img


def process_frame_cpu(raw: bytes, img_w: int, img_h: int, retro_mode: str, flicker_phase: int,
                      skip_unchanged: bool, last_hash: Optional[bytes],
                      sixel_colors: int, sixel_dither: str, sixel_encoder: str,
                      hover_pos: Optional[tuple[int, int]] = None):
    img = Image.open(__import__("io").BytesIO(raw)).convert("RGB")
    if img.size != (img_w, img_h):
        scale = min(img_w / img.size[0], img_h / img.size[1])
        new_w = max(1, int(img.size[0] * scale))
        new_h = max(1, int(img.size[1] * scale))
        resized = img.resize((new_w, new_h), Image.LANCZOS)
        off_x = (img_w - new_w) // 2
        off_y = (img_h - new_h) // 2
        canvas = Image.new("RGB", (img_w, img_h), (0, 0, 0))
        canvas.paste(resized, (off_x, off_y))
        img = canvas
        content_rect = (off_x, off_y, new_w, new_h)
    else:
        content_rect = (0, 0, img_w, img_h)
    last_img = img
    img = apply_retro_mode(img, retro_mode, flicker_phase)
    img = _draw_hover_x(img, hover_pos)
    frame_hash = None
    if skip_unchanged:
        frame_hash = hashlib.blake2b(img.tobytes(), digest_size=16).digest()
        if frame_hash == last_hash:
            return None
    sixel = encode_sixel(
        img.tobytes(), img.size[0], img.size[1],
        colors=sixel_colors, dither=sixel_dither, method=sixel_encoder,
    )
    return sixel, frame_hash, last_img, content_rect


# --- CDP client --------------------------------------------------------------

class CDP:
    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self.ws = None
        self._id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._listeners: list = []
        self._recv_task: Optional[asyncio.Task] = None

    async def connect(self) -> None:
        self.ws = await websockets.connect(self.ws_url, max_size=32 * 1024 * 1024)
        tlog(f"cdp connected: {self.ws_url}")
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def close(self) -> None:
        tlog("cdp close requested")
        if self._recv_task:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except Exception:
                pass
        if self.ws:
            await self.ws.close()

    async def _recv_loop(self) -> None:
        assert self.ws
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        if "error" in msg:
                            fut.set_exception(RuntimeError(str(msg["error"])))
                        else:
                            fut.set_result(msg.get("result", {}))
                else:
                    for cb in list(self._listeners):
                        try:
                            r = cb(msg)
                            if asyncio.iscoroutine(r):
                                asyncio.create_task(r)
                        except Exception:
                            pass
        except asyncio.CancelledError:
            tlog("cdp recv loop cancelled")
            pass
        except Exception as e:
            tlog(f"cdp recv loop ended: {e}")
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(e)
        else:
            tlog("cdp recv loop ended: websocket closed")

    def on_event(self, cb) -> None:
        self._listeners.append(cb)

    async def send(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        if not self.ws:
            raise RuntimeError("CDP not connected")
        self._id += 1
        msg_id = self._id
        fut = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = fut
        payload = {"id": msg_id, "method": method}
        if params is not None:
            payload["params"] = params
        payload_json = json.dumps(payload)
        # Never wait forever on a wedged page target: a lost response would
        # otherwise freeze input handling and the UI permanently.
        if timeout is None:
            timeout = 30.0
        async def _roundtrip():
            await self.ws.send(payload_json)
            return await fut
        try:
            return await asyncio.wait_for(_roundtrip(), timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(msg_id, None)
            if not fut.done():
                fut.cancel()
            raise


# --- Chromium launcher -------------------------------------------------------

def _cleanup_stale_chrome_lock(user_data_dir: str) -> None:
    # If there's an active reusable browser session, don't kill it.
    session_pid = None
    try:
        sp = os.path.join(user_data_dir, "browser-session.json")
        with open(sp, "r", encoding="utf-8") as f:
            sd = json.load(f)
        if isinstance(sd, dict) and sd.get("pid"):
            session_pid = int(sd["pid"])
    except Exception:
        session_pid = None

    lock = os.path.join(user_data_dir, "SingletonLock")
    cookie = os.path.join(user_data_dir, "SingletonCookie")
    sock = os.path.join(user_data_dir, "SingletonSocket")
    target = None
    if os.path.islink(lock):
        try:
            target = os.readlink(lock)
        except Exception:
            target = None
    # target format is usually "hostname-pid"
    pid = None
    host = None
    if target and "-" in target:
        host_part, pid_part = target.rsplit("-", 1)
        if pid_part.isdigit():
            host = host_part
            pid = int(pid_part)

    should_kill = False
    if pid and session_pid and pid == session_pid:
        # Keep alive: this is the reusable browser session.
        return

    if pid and host:
        try:
            local_host = __import__("socket").gethostname()
        except Exception:
            local_host = ""
        if host == local_host:
            cmdline = ""
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            except Exception:
                cmdline = ""
            # Only kill if it looks like a browser using this profile dir.
            if cmdline and user_data_dir in cmdline and ("chrome" in cmdline.lower() or "chromium" in cmdline.lower()):
                should_kill = True
            elif not cmdline:
                # Process not running; stale lock.
                should_kill = False
    if should_kill and pid:
        try:
            tlog(f"killing stale chrome pid={pid} for profile {user_data_dir}")
            os.kill(pid, 15)
        except Exception:
            pass
        # give it a moment
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except Exception:
                pid = None
                break
            time.sleep(0.1)
        if pid:
            try:
                os.kill(pid, 9)
            except Exception:
                pass

    # Remove stale singleton files only when safe.
    stale = False
    if pid is None:
        stale = True
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except Exception:
            alive = False
        stale = (not alive)
    if stale or should_kill:
        for p in (lock, cookie, sock):
            try:
                if os.path.lexists(p):
                    os.unlink(p)
            except Exception:
                pass
        sock_target = None
        if isinstance(target, str) and target.startswith("/tmp/"):
            sock_target = target
        if os.path.islink(sock):
            try:
                st = os.readlink(sock)
                if st.startswith("/tmp/"):
                    sock_target = st
            except Exception:
                pass
        if sock_target and os.path.exists(sock_target):
            try:
                os.unlink(sock_target)
            except Exception:
                pass


async def launch_chromium(chrome: str, url: str, user_data_dir: str, no_sandbox: bool = False) -> tuple[subprocess.Popen, str]:
    _cleanup_stale_chrome_lock(user_data_dir)
    args = [
        chrome,
        "--headless=new",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-media-suspend",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-breakpad",
        "--disable-crash-reporter",
        "--disable-extensions",
    ]
    if no_sandbox:
        args += ["--no-sandbox", "--disable-dev-shm-usage"]
    args += [f"--user-data-dir={user_data_dir}", "about:blank"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    ws_url = None
    stderr_lines = []
    # Read stderr lines until we find DevTools endpoint
    import time
    deadline = time.time() + 15
    while time.time() < deadline:
        line = proc.stderr.readline()
        if not line:
            if proc.poll() is not None:
                out = proc.stdout.read().decode("utf-8", "replace")
                err = "".join(stderr_lines)
                raise RuntimeError(
                    f"Chromium exited early (code {proc.returncode}).\nstdout:\n{out}\nstderr:\n{err}"
                )
            await asyncio.sleep(0.05)
            continue
        text = line.decode("utf-8", "replace")
        stderr_lines.append(text)
        s = text.strip()
        if "DevTools listening on" in s:
            ws_url = s.split("DevTools listening on", 1)[1].strip()
            break
    if not ws_url:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
        err = "".join(stderr_lines)
        raise RuntimeError(f"Could not find DevTools websocket URL. Chromium stderr:\n{err}")
    return proc, ws_url


# --- Input decoding ----------------------------------------------------------

# Minimal terminal key parser -> (cdp_key, cdp_text, cdp_code) or special actions
SPECIAL_KEYS = {
    "\r": ("Enter", "\r", "Enter"),
    "\n": ("Enter", "\r", "Enter"),
    "\x7f": ("Backspace", "", "Backspace"),
    "\b": ("Backspace", "", "Backspace"),
    "\t": ("Tab", "\t", "Tab"),
    "\x1b[A": ("ArrowUp", "", "ArrowUp"),
    "\x1b[B": ("ArrowDown", "", "ArrowDown"),
    "\x1b[C": ("ArrowRight", "", "ArrowRight"),
    "\x1b[D": ("ArrowLeft", "", "ArrowLeft"),
    "\x1b[H": ("Home", "", "Home"),
    "\x1b[F": ("End", "", "End"),
    "\x1b[5~": ("PageUp", "", "PageUp"),
    "\x1b[6~": ("PageDown", "", "PageDown"),
    "\x1b[3~": ("Delete", "", "Delete"),
    "\x1b[2~": ("Insert", "", "Insert"),
}


def decode_sgr_mouse(seq: str):
    # seq like 'ESC[<0;col;rowM' or 'm'
    # returns (button, col, row, pressed, motion, wheel)
    if not seq.startswith("\x1b[<"):
        return None
    body = seq[3:]
    if not body:
        return None
    final = body[-1]
    if final not in "Mm":
        return None
    parts = body[:-1].split(";")
    if len(parts) != 3:
        return None
    try:
        cb = int(parts[0])
        col = int(parts[1])
        row = int(parts[2])
    except ValueError:
        return None
    pressed = final == "M"
    motion = bool(cb & 32)
    wheel = bool(cb & 64)
    btn = cb & 3
    # SGR: 0=left,1=middle,2=right,3=release/move-no-btn; wheel adds 64
    return {"cb": cb, "btn": btn, "col": col, "row": row, "pressed": pressed, "motion": motion, "wheel": wheel}


# --- Main browser app --------------------------------------------------------

class BrowserApp:
    def __init__(self, args):
        self.args = args
        self.term = Terminal(cell_override=args.cell_size)
        self.cdp: Optional[CDP] = None
        self.chrome_proc: Optional[subprocess.Popen] = None
        self.viewport_w = 800
        self.viewport_h = 600
        self.img_origin_x = 0  # pixels, top-left of image in terminal
        self.img_origin_y = 0
        self.img_w = 800
        self.img_h = 600
        self._content_rect = (0, 0, 800, 600)  # x_off, y_off, w, h within img area
        self.status_rows = 0 if args.no_status else 1
        self.running = True
        self._shutdown: Optional[asyncio.Event] = None  # created in run() for loop compatibility
        self.frame_lock = asyncio.Lock()
        # threaded GUI mode
        self._gui_thread_mode = False
        self._out_q = __import__('queue').Queue()
        self._in_q = __import__('queue').Queue()
        self._worker_error = None
        self._reused_browser = False
        self._hover_img_pos = None
        self._hover_css_pos = None
        self.last_frame_bytes: Optional[bytes] = None
        self._last_frame_hash: Optional[bytes] = None
        self._last_img: Optional[Image.Image] = None
        self._flicker_phase = 0
        self._last_frame_draw = 0.0
        self._min_frame_interval = 1.0 / 30.0
        # Adaptive frame pacing: measure how long a frame takes to encode+send
        # and only acknowledge screencast frames at that achievable rate.
        self._frame_cost_ema = 0.0
        self._write_cost_ema = 0.0
        self._achievable_fps = 0.0
        self._frame_backlog: deque = deque()
        self._frame_consumer_task: Optional[asyncio.Task] = None
        self._frames_skipped = 0
        # Output rate limit (bytes/sec) enforced by dropping frames.
        try:
            self._rate_limit_bps = max(0.0, float(getattr(args, "max_kbps", 0.0))) * 1024.0
        except Exception:
            self._rate_limit_bps = 0.0
        self._rate_tokens = self._rate_limit_bps
        self._rate_last = time.monotonic()
        self._pending_redraw = False
        self.needs_redraw = True
        self.url = args.url
        self.title = ""
        self.mouse_btn_down = False
        self.debug_mouse = args.debug_mouse
        self.status_msg = ""
        self.video_urls = []
        self._last_video_detect = 0.0
        self.download_progress = ""
        self._download_task = None
        self._download_proc: Optional[asyncio.subprocess.Process] = None
        self._download_prefer_any = False
        self._xfer_samples: deque[tuple[float, int]] = deque()
        self._frame_times: deque[float] = deque()
        self._exit_message = ""
        self._menu: Optional[dict] = None
        self._history: list[str] = []
        self._last_find_query = ""
        self._scroll_positions: dict[str, tuple[float, float, str]] = {}
        self.tabs: list[dict] = []
        self.active_tab: int = 0

    def _out_write(self, data: bytes) -> None:
        if not data:
            return
        if getattr(self, "_gui_thread_mode", False):
            try:
                self._out_q.put_nowait(data)
            except Exception:
                pass
        else:
            self.term.write(data)

    def compute_layout(self) -> None:
        ts = self.term.size
        avail_pixel_h = ts.pixel_h - (self.status_rows * ts.cell_h)
        avail_pixel_w = ts.pixel_w
        if avail_pixel_h < 64:
            avail_pixel_h = ts.pixel_h
            self.status_rows = 0
        avail_pixel_w = max(64, avail_pixel_w)
        avail_pixel_h = max(64, avail_pixel_h)
        # Display area: the SIXEL image fills the terminal.
        self.img_w = avail_pixel_w
        self.img_h = avail_pixel_h
        self.img_origin_x = 0
        self.img_origin_y = 0
        self._content_rect = (0, 0, self.img_w, self.img_h)
        # Render resolution: always 1080p tall; x recalculated from the
        # terminal aspect ratio so the image scales without letterboxing.
        target_h = 1080
        target_w = int(round(target_h * avail_pixel_w / avail_pixel_h))
        self.viewport_w = max(64, min(7680, target_w))
        self.viewport_h = target_h


    def _prepare_nav_url(self, url: str) -> str:
        """Render local markdown files to HTML for display."""
        import urllib.parse, html
        if not url.lower().startswith("file://"):
            return url
        path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
        if not os.path.isfile(path):
            return url
        lower = path.lower()
        if not (lower.endswith(".md") or lower.endswith(".markdown")):
            return url
        try:
            import markdown
            src = open(path, "r", encoding="utf-8", errors="replace").read()
            body = markdown.markdown(
                src,
                extensions=["extra", "tables", "fenced_code", "toc", "sane_lists"],
            )
        except Exception:
            try:
                src = open(path, "r", encoding="utf-8", errors="replace").read()
            except Exception:
                return url
            body = "<pre>" + html.escape(src) + "</pre>"
        base_dir = os.path.dirname(os.path.abspath(path))
        doc = f"""<!doctype html>
<html><head><meta charset="utf-8">
<base href="{html.escape('file://' + base_dir + '/')}">
<title>{html.escape(os.path.basename(path))}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;line-height:1.6;color:#222;background:#fff}}
pre{{background:#f6f8fa;padding:1rem;overflow:auto;border-radius:6px}}
code{{background:#f6f8fa;padding:0.15rem 0.3rem;border-radius:4px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}}
pre code{{background:transparent;padding:0}}
table{{border-collapse:collapse}} th,td{{border:1px solid #ddd;padding:0.4rem 0.6rem}}
blockquote{{margin:0;padding-left:1rem;border-left:4px solid #ddd;color:#555}}
img{{max-width:100%}} h1,h2{{border-bottom:1px solid #eee;padding-bottom:.3em}}
</style></head><body>{body}</body></html>"""
        out = os.path.join(self._profile_dir, "rendered-markdown.html")
        with open(out, "w", encoding="utf-8") as f:
            f.write(doc)
        return "file://" + out
    async def _idle_browser_for_reuse(self) -> None:
        if not self.cdp:
            return
        # Close extra page targets, keep one.
        keep_id = None
        try:
            targets = (await self.send("Target.getTargets", {}, timeout=2)).get("targetInfos", [])
            pages = [t for t in targets if t.get("type") == "page" and t.get("targetId")]
            if pages:
                keep_id = pages[0].get("targetId")
            for t in pages[1:]:
                try:
                    await self.send("Target.closeTarget", {"targetId": t["targetId"]}, timeout=2)
                except Exception:
                    pass
        except Exception:
            pass
        # Navigate remaining page to about:blank to release page resources.
        try:
            await self.send("Page.navigate", {"url": "about:blank"}, timeout=2)
        except Exception:
            pass
        # JS GC / memory purge.
        try:
            await self.send("HeapProfiler.enable", {}, timeout=2)
        except Exception:
            pass
        try:
            await self.send("HeapProfiler.collectGarbage", {}, timeout=2)
        except Exception:
            pass
        try:
            await self.send("Memory.forciblyPurgeJavaScriptMemory", {}, timeout=2)
        except Exception:
            pass
        # Clear browser cache but not cookies.
        try:
            await self.send("Network.enable", {}, timeout=2)
        except Exception:
            pass
        try:
            await self.send("Network.clearBrowserCache", {}, timeout=2)
        except Exception:
            pass

    async def _resolve_page_ws_url(self, json_url: str, browser_ws_url: str) -> Optional[str]:
        import urllib.request, urllib.parse, json as _json
        u = urllib.parse.urlparse(browser_ws_url)
        page_ws_url = None
        for _ in range(50):
            try:
                with urllib.request.urlopen(json_url, timeout=2) as resp:
                    targets = _json.loads(resp.read().decode("utf-8"))
                for t in targets:
                    if t.get("type") == "page":
                        page_ws_url = t.get("webSocketDebuggerUrl")
                        break
                if page_ws_url:
                    return page_ws_url
            except Exception:
                pass
            await asyncio.sleep(0.1)

        # Fallback: create a target via browser endpoint
        try:
            browser_cdp = CDP(browser_ws_url)
            await browser_cdp.connect()
            try:
                created = await browser_cdp.send("Target.createTarget", {"url": "about:blank"})
                target_id = created.get("targetId")
                with urllib.request.urlopen(json_url, timeout=2) as resp:
                    targets = _json.loads(resp.read().decode("utf-8"))
                for t in targets:
                    if t.get("id") == target_id:
                        page_ws_url = t.get("webSocketDebuggerUrl")
                        break
                if not page_ws_url and target_id:
                    page_ws_url = f"ws://{u.hostname}:{u.port}/devtools/page/{target_id}"
            finally:
                await browser_cdp.close()
        except Exception as e:
            tlog(f"resolve page target failed: {e}")
        return page_ws_url

    async def _recover_cdp_page(self, reason: str) -> bool:
        """Try to recover when page target is gone / not attached."""
        json_url = getattr(self, "_browser_json_url", None)
        browser_ws_url = getattr(self, "_browser_ws_url", None)
        pid = getattr(self, "_browser_pid", None) or (self.chrome_proc.pid if getattr(self, "chrome_proc", None) else None)
        if pid:
            try:
                os.kill(int(pid), 0)
            except Exception:
                self.status_msg = f"CDP: browser process died ({reason})"
                self._refresh_status()
                tlog(f"cdp recovery: browser pid dead pid={pid} reason={reason}")
                return False
        if not json_url or not browser_ws_url:
            self.status_msg = f"CDP: {reason}"
            self._refresh_status()
            return False
        tlog(f"cdp recovery: {reason}")
        self.status_msg = f"CDP: recovering ({reason})"
        self._refresh_status()
        try:
            page_ws_url = await self._resolve_page_ws_url(json_url, browser_ws_url)
            if not page_ws_url:
                self.status_msg = f"CDP: no page target ({reason})"
                self._refresh_status()
                return False
            try:
                if self.cdp:
                    await self.cdp.close()
            except Exception:
                pass
            self.cdp = CDP(page_ws_url)
            await self.cdp.connect()
            self.session_id = None
            tlog(f"cdp recovered: {page_ws_url}")
            self.cdp.on_event(self._on_cdp_event)
            await self.send("Page.enable")
            await self.send("Runtime.enable")
            try:
                await self.send("Network.enable")
            except Exception:
                pass
            try:
                await self.send("Page.bringToFront")
            except Exception:
                pass
            self.compute_layout()
            try:
                await self.send("Emulation.setDeviceMetricsOverride", {
                    "width": self.viewport_w,
                    "height": self.viewport_h,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                    "screenWidth": self.viewport_w,
                    "screenHeight": self.viewport_h,
                })
            except Exception:
                pass
            # restore current URL
            nav = getattr(self, "url", None) or getattr(self, "_nav_url", None) or self.args.url
            nav_url = self._prepare_nav_url(nav)
            self._nav_url = nav_url
            await self.send("Page.navigate", {"url": nav_url})
            self.status_msg = f"CDP: recovered ({reason})"
            self._refresh_status()
            return True
        except Exception as e:
            tlog(f"cdp recovery failed: {e}")
            self.status_msg = f"CDP: recovery failed"
            self._refresh_status()
            return False

    async def setup_browser(self) -> None:
        import tempfile, urllib.request, urllib.parse
        self._profile_dir = getattr(self.args, "profile_dir", None) or os.path.expanduser("~/.tchrome")
        os.makedirs(self._profile_dir, exist_ok=True)
        chrome = self.args.chrome
        if not chrome:
            for candidate in [
                "google-chrome-stable", "google-chrome", "chromium-browser",
                "chromium", "chrome", "google-chrome-unstable", "google-chrome-beta",
            ]:
                found = shutil.which(candidate)
                if found:
                    chrome = found
                    break
        if not chrome:
            raise RuntimeError(
                "No Chromium/Chrome binary found. Install one and/or pass --chrome /path/to/browser.\n"
                "Examples:\n"
                "  Debian/Ubuntu: sudo apt-get install -y chromium google-chrome-stable\n"
                "  Fedora:        sudo dnf install -y chromium\n"
                "  Arch:          sudo pacman -S chromium\n"
                "  macOS:         brew install --cask google-chrome\n"
                "Or download Google Chrome: https://www.google.com/chrome/"
            )
        browser_ws_url = None
        reused = False
        sess = self._load_browser_session()
        if sess and sess.get("ws_url") and sess.get("pid"):
            try:
                pid = int(sess["pid"])
                os.kill(pid, 0)
                c = CDP(sess["ws_url"])
                await c.connect()
                try:
                    await c.send("Browser.getVersion", {}, timeout=2)
                finally:
                    await c.close()
                browser_ws_url = sess["ws_url"]
                self.chrome_proc = None
                self._reused_browser = True
                self._browser_ws_url = browser_ws_url
                self._browser_pid = pid
                reused = True
                tlog(f"reusing browser devtools: {browser_ws_url} pid={pid}")
                try:
                    self._save_browser_session(browser_ws_url, pid)
                    self._touch_browser_session()
                except Exception:
                    pass
            except Exception:
                browser_ws_url = None
                self._reused_browser = False
                try:
                    self._clear_browser_session()
                except Exception:
                    pass
        if not browser_ws_url:
            tlog(f"launching browser: {chrome} url={self.args.url}")
            self.chrome_proc, browser_ws_url = await launch_chromium(chrome, self.args.url, self._profile_dir, no_sandbox=self.args.no_sandbox)
            self._reused_browser = False
            self._browser_ws_url = browser_ws_url
            self._browser_pid = self.chrome_proc.pid if self.chrome_proc else None
            try:
                self._save_browser_session(browser_ws_url, self.chrome_proc.pid if self.chrome_proc else None)
            except Exception:
                pass
            tlog(f"browser devtools: {browser_ws_url}")

        # Discover page target via HTTP /json/list endpoint
        u = urllib.parse.urlparse(browser_ws_url)
        json_url = f"http://{u.hostname}:{u.port}/json/list"
        self._browser_json_url = json_url
        self._browser_ws_url = browser_ws_url
        page_ws_url = await self._resolve_page_ws_url(json_url, browser_ws_url)

        if not page_ws_url:
            self.status_msg = "CDP: failed to attach page"
            self._refresh_status()
            raise RuntimeError("Could not find page webSocketDebuggerUrl")

        self.cdp = CDP(page_ws_url)
        await self.cdp.connect()
        self.session_id = None
        tlog(f"cdp page connected: {page_ws_url}")

        async def send(method, params=None, timeout=None):
            return await self.cdp.send(method, params, timeout=timeout)
        self.send = send

        self.cdp.on_event(self._on_cdp_event)
        await self.send("Page.enable")
        await self.send("Runtime.enable")
        try:
            await self.send("Network.enable")
        except Exception:
            pass
        await self.send("Page.bringToFront")
        self.compute_layout()
        await self.send("Emulation.setDeviceMetricsOverride", {
            "width": self.viewport_w,
            "height": self.viewport_h,
            "deviceScaleFactor": 1,
            "mobile": False,
            "screenWidth": self.viewport_w,
            "screenHeight": self.viewport_h,
        })
        nav_url = self._prepare_nav_url(self.args.url)
        self._nav_url = nav_url
        self.url = self.args.url
        tlog(f"navigate: {nav_url} reused={getattr(self,'_reused_browser',False)}")
        await self.send("Page.navigate", {"url": nav_url})
        if getattr(self, "_reused_browser", False):
            async def _re_nav():
                for delay in (0.5, 1.5, 3.0):
                    await asyncio.sleep(delay)
                    if not self.running or not self.cdp:
                        return
                    try:
                        # Only force if still on about:blank
                        cur = ""
                        try:
                            r = await self.send("Runtime.evaluate", {"expression": "location.href", "returnByValue": True}, timeout=2)
                            cur = str(r.get("result", {}).get("value") or "")
                        except Exception:
                            cur = ""
                        if cur.startswith("about:blank") or not cur:
                            await self.send("Page.navigate", {"url": nav_url}, timeout=3)
                    except Exception:
                        pass
            asyncio.create_task(_re_nav())
        self._screencast = False
        async def _start_screencast():
            await self.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": self.args.quality,
                "maxWidth": self.viewport_w,
                "maxHeight": self.viewport_h,
                "everyNthFrame": 1,
            })
        try:
            await _start_screencast()
            self._screencast = True
            tlog("screencast started")
        except Exception as e:
            err = str(e)
            if "Not attached to an active page" in err or "not attached" in err.lower():
                self.status_msg = "CDP: not attached (retrying)"
                self._refresh_status()
                recovered = await self._recover_cdp_page("not attached")
                if recovered:
                    try:
                        await _start_screencast()
                        self._screencast = True
                        tlog("screencast started after recovery")
                        return
                    except Exception as e2:
                        err = str(e2)
                        e = e2
            sys.stderr.write(f"Screencast unavailable ({err}), falling back to screenshot polling\n")
            sys.stderr.flush()
            tlog(f"screencast unavailable, screenshot fallback: {err}")
            self.status_msg = "CDP: screencast unavailable, using screenshots"
            self._refresh_status()
            asyncio.create_task(self._screenshot_loop())

    async def _on_cdp_event(self, msg: dict) -> None:
        # With flatten, events come with sessionId and method
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Page.screencastFrame":
            data = params.get("data")
            sid = params.get("sessionId")
            if data:
                # Do not ack here: a frame is acked only after it has been
                # handled, so Chromium sends new frames at the achievable rate
                # instead of flooding us with frames we would drop.
                self._frame_backlog.append((sid, data))
                # Safety bound in case acks are not gating (older Chromium):
                # drop oldest queued frames and ack them so we never grow.
                while len(self._frame_backlog) > 2:
                    old_sid, _ = self._frame_backlog.popleft()
                    self._frames_skipped += 1
                    self._ack_screencast_frame(old_sid)
                if self._frame_consumer_task is None or self._frame_consumer_task.done():
                    self._frame_consumer_task = asyncio.create_task(self._frame_consumer())
        elif method == "Page.frameNavigated":
            frame = params.get("frame", {})
            if frame.get("parentId") is None:
                url = frame.get("url", self.url)
                # Keep original URL visible when we render markdown to a temp HTML file
                if getattr(self, "_nav_url", None) and url == self._nav_url and self._nav_url != self.args.url:
                    self.url = self.args.url
                else:
                    self.url = url
                # Reset title on navigation; _record_history_entry/load event will refresh it.
                self.title = ""
                try:
                    self._sync_active_tab_state()
                except Exception:
                    pass
                if (self.url or "").startswith("about:blank"):
                    # Don't persist idle/blank page as last visited URL.
                    pass
                else:
                    if not self._history or self._history[-1] != self.url:
                        self._history.append(self.url)
                        if len(self._history) > 100:
                            self._history = self._history[-100:]
                    self._save_state()
                    asyncio.create_task(self._record_history_entry())
        elif method == "Runtime.executionContextCreated":
            pass
        elif method == "Page.loadEventFired":
            asyncio.create_task(self._restore_scroll_position(self.url))
            asyncio.create_task(self._record_history_entry())

    def _ack_screencast_frame(self, sid) -> None:
        if sid is None:
            return
        async def _ack():
            try:
                await self.send("Page.screencastFrameAck", {"sessionId": sid})
            except Exception:
                pass
        asyncio.create_task(_ack())

    def _rate_refill(self) -> None:
        now = time.monotonic()
        dt = now - self._rate_last
        self._rate_last = now
        if self._rate_limit_bps > 0 and dt > 0:
            self._rate_tokens = min(self._rate_limit_bps, self._rate_tokens + dt * self._rate_limit_bps)

    def _rate_check(self, nbytes: int, consume: bool = False) -> bool:
        # Token bucket over terminal output; frames are dropped when empty.
        if self._rate_limit_bps <= 0:
            return True
        self._rate_refill()
        # A single frame can exceed the whole bucket; never block it forever.
        need = min(nbytes, self._rate_limit_bps)
        if need <= self._rate_tokens:
            if consume:
                self._rate_tokens -= need
            return True
        return False

    def _cycle_rate_limit(self) -> None:
        levels = [0.0, 2048.0, 1024.0, 500.0]  # kB/s: uncapped, 2M, 1M, 500K
        cur = self._rate_limit_bps / 1024.0
        idx = 0
        for i, lv in enumerate(levels):
            if abs(lv - cur) < 1.0:
                idx = i
                break
        nxt = levels[(idx + 1) % len(levels)]
        self._rate_limit_bps = nxt * 1024.0
        self._rate_tokens = self._rate_limit_bps
        self._rate_last = time.monotonic()
        label = "uncapped" if nxt <= 0 else (f"{nxt:.0f} kB/s")
        self.status_msg = f"rate limit: {label}"
        tlog(f"rate limit toggled: {label}")
        self._refresh_status()

    def _update_achievable_rate(self) -> None:
        cost = self._frame_cost_ema
        if getattr(self, "_gui_thread_mode", False):
            cost += self._write_cost_ema
        if cost <= 0:
            return
        self._achievable_fps = 1.0 / cost
        self._min_frame_interval = max(cost, 1.0 / 60.0)

    async def _frame_consumer(self) -> None:
        # Handle queued screencast frames one at a time, acking each afterwards.
        # The ack releases Chromium to send exactly one more frame, so the
        # stream is paced by our real processing speed.
        while self._frame_backlog and self.running:
            sid, data = self._frame_backlog.popleft()
            try:
                await self._handle_frame(data)
            finally:
                if sid is not None:
                    try:
                        await self.send("Page.screencastFrameAck", {"sessionId": sid})
                    except Exception:
                        pass

    async def _handle_frame(self, b64: str, force: bool = False) -> None:
        if self.frame_lock.locked():
            self._pending_redraw = True
            return  # drop frame if busy
        # If terminal output is backed up, skip: the achievable rate is
        # limited by the slowest stage (encode or terminal write).
        if not force and getattr(self, "_gui_thread_mode", False) and self._out_q.qsize() >= 2:
            self._frames_skipped += 1
            self._pending_redraw = True
            return
        async with self.frame_lock:
            t_frame_start = time.monotonic()
            # Rate limit: estimate with the previous frame size before paying
            # the encode cost; drop the frame if the budget is exhausted.
            est = len(self.last_frame_bytes or b"") or 65536
            if not force and not self._rate_check(est):
                self._frames_skipped += 1
                self._pending_redraw = True
                return
            try:
                raw = base64.b64decode(b64)
                old_layout = (self.img_w, self.img_h)
                self.term.refresh_size()
                self.compute_layout()
                if (self.img_w, self.img_h) != old_layout:
                    self._last_frame_hash = None
                    self.term.clear()
                    if self.cdp:
                        try:
                            await self.send("Emulation.setDeviceMetricsOverride", {
                                "width": self.viewport_w,
                                "height": self.viewport_h,
                                "deviceScaleFactor": 1,
                                "mobile": False,
                                "screenWidth": self.viewport_w,
                                "screenHeight": self.viewport_h,
                            })
                            if self._screencast:
                                try:
                                    await self.send("Page.stopScreencast")
                                except Exception:
                                    pass
                                try:
                                    await self.send("Page.startScreencast", {
                                        "format": "jpeg",
                                        "quality": self.args.quality,
                                        "maxWidth": self.viewport_w,
                                        "maxHeight": self.viewport_h,
                                        "everyNthFrame": 1,
                                    })
                                except Exception:
                                    pass
                        except Exception:
                            pass
                self._flicker_phase = (getattr(self, "_flicker_phase", 0) + 1) % 1000000
                result = await asyncio.to_thread(
                    process_frame_cpu,
                    raw,
                    self.img_w,
                    self.img_h,
                    getattr(self.args, "retro_mode", "none"),
                    self._flicker_phase,
                    bool(self.args.skip_unchanged),
                    self._last_frame_hash,
                    self.args.sixel_colors,
                    self.args.sixel_dither,
                    self.args.sixel_encoder,
                    self._hover_img_pos,
                )
                if result is None:
                    return
                sixel, frame_hash, last_img, content_rect = result
                self._last_img = last_img
                self._content_rect = content_rect
                if frame_hash is not None:
                    self._last_frame_hash = frame_hash
                if not force and not self._rate_check(len(sixel), consume=True):
                    self._frames_skipped += 1
                    self._pending_redraw = True
                    return
                self.last_frame_bytes = sixel
                self._draw_frame(sixel)
                self._last_frame_draw = time.monotonic()
                cost = self._last_frame_draw - t_frame_start
                if cost > 0:
                    if self._frame_cost_ema <= 0:
                        self._frame_cost_ema = cost
                    else:
                        self._frame_cost_ema = self._frame_cost_ema * 0.8 + cost * 0.2
                    self._update_achievable_rate()
            except Exception as e:
                self._log_status(f"frame err: {e}")

    async def _screenshot_loop(self) -> None:
        """Fallback when Page.startScreencast is unavailable."""
        attach_errs = 0
        timeouts = 0
        while self.running and self.cdp:
            try:
                r = await self.send("Page.captureScreenshot", {
                    "format": "jpeg",
                    "quality": self.args.quality,
                }, timeout=10)
                data = r.get("data")
                if data:
                    await asyncio.wait_for(self._handle_frame(data), timeout=20)
                attach_errs = 0
                timeouts = 0
            except asyncio.TimeoutError:
                timeouts += 1
                tlog("screenshot/frame timeout")
                sys.stderr.write("screenshot/frame timeout\n")
                sys.stderr.flush()
                self.status_msg = f"CDP: screenshot timeout ({timeouts})"
                self._refresh_status()
                if timeouts >= 2:
                    ok = await self._recover_cdp_page("screenshot timeout")
                    if ok:
                        timeouts = 0
                        attach_errs = 0
                    else:
                        await asyncio.sleep(0.5)
                else:
                    await asyncio.sleep(0.5)
            except Exception as e:
                err = str(e)
                sys.stderr.write(f"screenshot err: {e}\n")
                sys.stderr.flush()
                tlog(f"screenshot err: {e}")
                if "Not attached to an active page" in err or "not attached" in err.lower():
                    attach_errs += 1
                    self.status_msg = f"CDP: not attached ({attach_errs})"
                    self._refresh_status()
                    ok = await self._recover_cdp_page("not attached")
                    if not ok:
                        await asyncio.sleep(0.5)
                elif "WebSocket" in err or "Connection" in err or "closed" in err.lower():
                    self.status_msg = "CDP: disconnected"
                    self._refresh_status()
                    ok = await self._recover_cdp_page("disconnected")
                    if not ok:
                        await asyncio.sleep(0.5)
                else:
                    self.status_msg = f"CDP: error ({err[:60]})"
                    self._refresh_status()
                    await asyncio.sleep(0.5)
            await asyncio.sleep(0.1)

    def _record_xfer(self, nbytes: int) -> None:
        now = time.monotonic()
        self._xfer_samples.append((now, nbytes))
        cutoff = now - 5.0
        while self._xfer_samples and self._xfer_samples[0][0] < cutoff:
            self._xfer_samples.popleft()

    def _xfer_rate_str(self) -> str:
        if not self._xfer_samples:
            return f"{'0':>5} kB/s"
        now = time.monotonic()
        cutoff = now - 5.0
        while self._xfer_samples and self._xfer_samples[0][0] < cutoff:
            self._xfer_samples.popleft()
        if len(self._xfer_samples) < 2:
            # single sample - show instantaneous-ish estimate
            total = sum(b for _, b in self._xfer_samples)
            return f"{total / 1024:>5.0f} kB/s"
        total = sum(b for _, b in self._xfer_samples)
        elapsed = now - self._xfer_samples[0][0]
        if elapsed <= 0:
            return f"{'0':>5} kB/s"
        return f"{total / elapsed / 1024:>5.0f} kB/s"

    def _record_frame(self) -> None:
        now = time.monotonic()
        self._frame_times.append(now)
        cutoff = now - 5.0
        while self._frame_times and self._frame_times[0] < cutoff:
            self._frame_times.popleft()

    def _fps_str(self) -> str:
        now = time.monotonic()
        cutoff = now - 5.0
        while self._frame_times and self._frame_times[0] < cutoff:
            self._frame_times.popleft()
        if len(self._frame_times) < 2:
            return f"{'0.0':>5} fps"
        elapsed = now - self._frame_times[0]
        if elapsed <= 0:
            return f"{'0.0':>5} fps"
        return f"{(len(self._frame_times) - 1) / elapsed:>5.1f} fps"

    def _latency_str(self) -> str:
        cost = self._frame_cost_ema
        if getattr(self, "_gui_thread_mode", False):
            cost += self._write_cost_ema
        return f"{cost * 1000:>5.0f} ms"

    def _draw_frame(self, sixel: bytes, record_stats: bool = True, redraw_menu: bool = True) -> None:
        ts = self.term.size
        # Move to image origin (1-based rows/cols)
        row1 = (self.img_origin_y // ts.cell_h) + 1
        col1 = (self.img_origin_x // ts.cell_w) + 1
        # Clear image area? Sixel overwrites pixels; safer to clear on resize.
        out = bytearray()
        out += esc(f"[{row1};{col1}H")
        out += sixel
        # Draw status bar
        if self.status_rows > 0:
            self._draw_status(out)
        data = bytes(out)
        if record_stats:
            self._record_xfer(len(data))
            self._record_frame()
        self._out_write(data)
        if redraw_menu and self._menu:
            self._draw_menu()

    def _draw_status(self, out: bytearray) -> None:
        ts = self.term.size
        status_row = ts.rows
        url = self.url
        status_msg = getattr(self, "status_msg", "") or ""
        extra = f" | {status_msg}" if status_msg and not (status_msg.startswith("DL videos:") or status_msg.startswith("DL image:")) else ""
        dl = f"{status_msg} | " if (status_msg.startswith("DL videos:") or status_msg.startswith("DL image:")) else ""
        rate = self._xfer_rate_str()
        fps = self._fps_str()
        display_url = url
        mode = getattr(self.args, "retro_mode", "none")
        brand_map = {
            "green": " tchrome[G]",
            "amber": " tchrome[A]",
            "green_flicker": " tchrome[GF]",
            "amber_flicker": " tchrome[AF]",
            "mono": " tchrome[BW]",
        }
        brand = brand_map.get(mode, " tchrome")
        res = "{0}x{1}".format(self.viewport_w, self.viewport_h)
        lat = self._latency_str()
        cycle = [res, fps, rate, lat]
        metric_w = max(len(s) for s in cycle)
        metric = cycle[int(time.monotonic()) % len(cycle)].rjust(metric_w)
        right = f"{dl}{metric} | Quit (q) "
        width = max(1, ts.cols - 1)  # avoid last-column autowrap

        def _tab_label(i: int, t: dict, max_label: int) -> str:
            label = str(t.get("title") or t.get("url") or f"Tab {i+1}")
            label = re.sub(r"^https?://(www\.)?", "", label).rstrip("/")
            if max_label <= 1:
                label = "…"
            elif len(label) > max_label:
                label = label[: max_label - 1] + "…"
            return label

        def _build_tabs(tabs_list: list[dict], max_label_cap: int) -> tuple[list[str], str]:
            parts = []
            for i, t in enumerate(tabs_list):
                mark = "*" if i == self.active_tab else ""
                label = _tab_label(i, t, max_label_cap)
                parts.append(f"[{i+1}:{label}{mark} X]")
            return parts, "".join(parts)

        tab_parts = []
        tabs = list(self.tabs[:4])
        if tabs:
            # Reserve space for tabs first; URL gets remaining space (so tabs never hidden).
            # First pass: compact tabs so URL can have some room.
            min_label = 6
            max_label = min_label
            tab_parts, tabs_str = _build_tabs(tabs, max_label)
            fixed_no_url = len(brand) + 3 + len(tabs_str) + 3 + len(extra) + 1 + len(right)
            avail_url = width - fixed_no_url
            # If there's lots of room, let tabs grow (but keep URL visible).
            if avail_url > 24:
                extra_room = avail_url - 24
                grow = extra_room // max(1, len(tabs))
                max_label = min(24, min_label + grow)
                tab_parts, tabs_str = _build_tabs(tabs, max_label)
                fixed_no_url = len(brand) + 3 + len(tabs_str) + 3 + len(extra) + 1 + len(right)
                avail_url = width - fixed_no_url
            # Trim URL to fit.
            if avail_url < 0:
                # shrink tabs to minimum labels
                tab_parts, tabs_str = _build_tabs(tabs, 3)
                fixed_no_url = len(brand) + 3 + len(tabs_str) + 3 + len(extra) + 1 + len(right)
                avail_url = width - fixed_no_url
            if avail_url <= 0:
                display_url = ""
            elif len(display_url) > avail_url:
                if avail_url > 3:
                    display_url = url[: max(0, avail_url - 3)] + "..."
                else:
                    display_url = url[:avail]
            left = f"{brand} | {tabs_str} | {display_url}{extra} " if display_url or extra else f"{brand} | {tabs_str} "
            # Final safety: if still too wide, drop URL entirely.
            if len(left) + len(right) > width:
                display_url = ""
                left = f"{brand} | {tabs_str} |{extra} " if extra else f"{brand} | {tabs_str} "
        else:
            tabs_str = ""
            left = f"{brand} | {display_url}{extra} "
            if len(left) + len(right) > width:
                avail = width - (len(brand) + 3 + 3 + len(extra) + 1 + len(right))
                if avail > 10:
                    display_url = url[:avail] + "..."
                else:
                    display_url = ""
                left = f"{brand} | {display_url}{extra} " if display_url or extra else f"{brand} | "

        space = width - len(left) - len(right)
        if space >= 0:
            msg = left + (" " * space) + right
        else:
            msg = (left + right)[:width]
        msg = msg[:width].ljust(width)
        # record clickable regions (1-based cols)
        bidx = msg.find(brand)
        self._status_brand_range = (bidx + 1, bidx + len(brand)) if bidx >= 0 else None
        marker = f" | {display_url}"
        uidx = msg.find(marker) if display_url else -1
        if uidx >= 0 and display_url:
            ustart = uidx + len(" | ")
            uend = ustart + len(display_url)
            self._status_url_range = (ustart + 1, uend)
        else:
            self._status_url_range = None
        idx = msg.find("DL videos:")
        if idx < 0:
            idx = msg.find("DL image:")
        if idx >= 0 and (status_msg.startswith("DL videos:") or status_msg.startswith("DL image:")):
            self._status_yt_range = (idx + 1, idx + len(status_msg))
        else:
            self._status_yt_range = None
        quit_label = "Quit (q)"
        qidx = msg.find(quit_label)
        self._status_quit_range = (qidx + 1, qidx + len(quit_label)) if qidx >= 0 else None
        # Metric slot (resolution/fps/kB/s/latency) is clickable: toggles rate limit.
        if qidx >= 0:
            mend = qidx - len(" | ")
            mstart = mend - len(metric)
            if mstart >= 0:
                self._status_metric_range = (mstart + 1, mend)
            else:
                self._status_metric_range = None
        else:
            self._status_metric_range = None
        self._status_tab_ranges = []
        self._status_tab_close_ranges = []
        if tabs_str:
            search_from = 0
            for i, part in enumerate(tab_parts):
                idxp = msg.find(part, search_from)
                if idxp >= 0:
                    self._status_tab_ranges.append((idxp + 1, idxp + len(part), i))
                    # 'X' is 2 chars before end (space + X + ])
                    x_col = idxp + len(part) - 1  # 1-based col of 'X'
                    self._status_tab_close_ranges.append((x_col, x_col, i))
                    search_from = idxp + len(part)
        out += esc("[?7l")  # disable autowrap
        out += esc(f"[{status_row};1H")
        out += esc("[2K")
        # build colored spans (0-based indexes)
        spans = []
        if bidx >= 0:
            spans.append((bidx, bidx + len(brand), "brand", None))
        for start1, end1, tidx in getattr(self, "_status_tab_ranges", []):
            spans.append((start1 - 1, end1, "tab", tidx))
        if extra:
            eidx = msg.find(extra)
            if eidx >= 0:
                spans.append((eidx, eidx + len(extra), "status", None))
        if dl and status_msg:
            didx = msg.find(status_msg)
            if didx >= 0:
                spans.append((didx, didx + len(status_msg), "status", None))
        spans.sort()

        def _emit_brand(s: str) -> bytes:
            prefix_space = ""
            rest = s
            if rest.startswith(" "):
                prefix_space = " "
                rest = rest[1:]
            name = "tchrome"
            if rest.startswith(name):
                suffix = rest[len(name):]
                return (
                    esc("[0m") + prefix_space.encode("ascii") +
                    esc("[32m") + b"tch" +
                    esc("[37m") + b"ro" +
                    esc("[33m") + b"me" +
                    esc("[0m") + esc("[7m") + suffix.encode("utf-8", errors="replace")
                )
            return s.encode("utf-8", errors="replace")

        def _emit_tab(s: str, tab_index: int) -> bytes:
            def _with_bold_x(text: str, color: Optional[str]) -> bytes:
                # bold the trailing ' X' before ']'
                if text.endswith(" X]"):
                    prefix = text[:-2]
                    xch = "X"
                    suffix = "]"
                    if color:
                        return (esc("[0m") + esc(f"[{color}m") + prefix.encode("utf-8", errors="replace") +
                                b" " + esc("[1m") + xch.encode("ascii") + esc("[22m") + suffix.encode("utf-8", errors="replace") +
                                esc("[0m") + esc("[7m"))
                    return (esc("[7m") + prefix.encode("utf-8", errors="replace") +
                            b" " + esc("[1m") + xch.encode("ascii") + esc("[22m") + suffix.encode("utf-8", errors="replace") +
                            esc("[0m") + esc("[7m"))
                if color:
                    return esc("[0m") + esc(f"[{color}m") + text.encode("utf-8", errors="replace") + esc("[0m") + esc("[7m")
                return text.encode("utf-8", errors="replace")
            if tab_index == self.active_tab:
                return _with_bold_x(s, "32")
            return _with_bold_x(s, None)

        def _emit_status(s: str) -> bytes:
            color = "33" if ("DL videos:" in s or "DL image:" in s) else "31"
            return esc("[0m") + esc(f"[{color}m") + s.encode("utf-8", errors="replace") + esc("[0m") + esc("[7m")

        out += esc("[7m")
        pos = 0
        for start, end, kind, tidx in spans:
            if start < pos or start > len(msg):
                continue
            if start > pos:
                out += msg[pos:start].encode("utf-8", errors="replace")
            chunk = msg[start:end]
            if kind == "brand":
                out += _emit_brand(chunk)
            elif kind == "tab":
                out += _emit_tab(chunk, tidx)
            elif kind == "status":
                out += _emit_status(chunk)
            else:
                out += chunk.encode("utf-8", errors="replace")
            pos = end
        if pos < len(msg):
            out += msg[pos:].encode("utf-8", errors="replace")
        out += esc("[0m")
        out += esc("[?7h")  # re-enable autowrap

    def _apply_retro_mode(self, img: Image.Image) -> Image.Image:
        return apply_retro_mode(img, getattr(self.args, "retro_mode", "none"), getattr(self, "_flicker_phase", 0))

    def _cycle_retro_mode(self) -> None:
        modes = ["none", "green_flicker", "amber_flicker", "green", "amber", "mono"]
        cur = getattr(self.args, "retro_mode", "none")
        nxt = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "green_flicker"
        self.args.retro_mode = nxt
        self._last_frame_hash = None
        self.status_msg = f"retro: {nxt}"
        if self._last_img is not None:
            try:
                img = self._apply_retro_mode(self._last_img)
                if self.args.skip_unchanged:
                    self._last_frame_hash = hashlib.blake2b(img.tobytes(), digest_size=16).digest()
                sixel = encode_sixel(
                    img.tobytes(), img.size[0], img.size[1],
                    colors=self.args.sixel_colors,
                    dither=self.args.sixel_dither,
                    method=self.args.sixel_encoder,
                )
                self.last_frame_bytes = sixel
                self._draw_frame(sixel)
                return
            except Exception:
                pass
        self._refresh_status()

    def _log_status(self, text: str) -> None:
        # Write to stderr to avoid corrupting sixel stream
        sys.stderr.write(text + "\n")
        sys.stderr.flush()

    def _main_menu_items(self) -> list[str]:
        return ["Go to URL... (o)", "Search web (s)", "Back ([ / Backspace)", "Forward (])", "Bookmarks (Ctrl-B)", "Add Bookmark (a)", "History (h)", "Search History (H)", "Help (?)", "Cycle Color Mode (c)", "Quit (q/Q)", "Close"]

    async def _open_nav_menu(self) -> None:
        self._menu = {"mode": "main", "selected": 0, "items": self._main_menu_items(), "input": ""}
        self._draw_menu()

    async def _open_find_prompt(self) -> None:
        self._menu = {"mode": "find", "selected": 0, "items": [], "input": ""}
        self._draw_menu()

    async def _open_search_prompt(self) -> None:
        if self._menu:
            self._close_menu()
        self._menu = {"mode": "search", "selected": 0, "items": [], "input": ""}
        self._draw_menu()

    def _refresh_history_search_results(self) -> None:
        menu = self._menu
        if not menu or menu.get("mode") != "history_search":
            return
        q = menu.get("input", "")
        if not q.strip():
            menu["items"] = []
            menu["selected"] = 0
            return
        try:
            menu["items"] = self._search_history_pages(q, limit=10)
        except Exception:
            menu["items"] = []
        menu["selected"] = min(menu.get("selected", 0), max(0, len(menu.get("items", [])) - 1))

    async def _open_history_search(self) -> None:
        if self._menu:
            self._close_menu()
        self._menu = {"mode": "history_search", "selected": 0, "items": [], "input": "", "title": "History search"}
        self._refresh_history_search_results()
        self._draw_menu()

    def _close_menu(self) -> None:
        self._menu = None
        if self.last_frame_bytes:
            self._draw_frame(self.last_frame_bytes)
        else:
            out = bytearray()
            self._draw_status(out)
            self._out_write(bytes(out))

    def _help_lines(self) -> list[str]:
        return [
            "q quit   Q debug-quit   Ctrl-L refresh",
            "j/k scroll  Space/b page  g/G top/bottom",
            "o open URL  s web search  r reload  / find  n next",
            "[ back  ] forward  ? help  h history  H search history",
            "t new tab  x close tab  1-4 switch tab",
            "a add bookmark  Ctrl-B bookmarks  d download  D save page",
            "c cycle color  Click brand: menu  Click URL: open",
        ]

    async def _open_help(self) -> None:
        # Close any existing menu before showing help.
        if self._menu:
            self._close_menu()
        self._menu = {"mode": "help", "selected": 0, "items": [], "input": ""}
        self._draw_menu()

    def _menu_lines(self) -> list[str]:
        menu = self._menu
        if not menu:
            return []
        if menu["mode"] == "url":
            return [f"Go to: {menu.get('input','')}", "Enter=go  Esc=cancel"]
        if menu["mode"] == "find":
            return [f"Find: {menu.get('input','')}", "Enter=find  Esc=cancel"]
        if menu["mode"] == "search":
            return [f"Search (DuckDuckGo): {menu.get('input','')}", "Enter=search  Esc=cancel"]
        if menu["mode"] == "history_search":
            q = menu.get("input", "")
            items = menu.get("items", [])
            lines = [f"History search: {q}", "Enter=open  Esc=cancel  Up/Down=select"]
            for i, it in enumerate(items[:10]):
                prefix = "> " if i == menu.get("selected", 0) else "  "
                label = it.get("label", it) if isinstance(it, dict) else str(it)
                lines.append(f"{prefix}{label}")
            if q.strip() and not items:
                lines.append("  (no matches)")
            elif not q.strip():
                lines.append("  (type to search url/title/content)")
            # preview box for highlighted item
            if items:
                sel = max(0, min(menu.get("selected", 0), len(items) - 1))
                item = items[sel] if isinstance(items[sel], dict) else {}
                terms = item.get("terms") or []
                preview = str(item.get("preview") or "").strip()
                lines.append("─" * 20)
                lines.append(f"Preview (matched: {', '.join(terms)})")
                if preview:
                    # show snippet as a single line (already windowed around match)
                    lines.append(preview[:220])
                else:
                    lines.append("(no preview)")
            return lines
        if menu["mode"] == "help":
            return ["Help (Esc/Enter close)"] + self._help_lines()
        if menu["mode"] == "history":
            items = menu.get("items", [])
            title = menu.get("title", "History")
            lines = [f"{title} (Enter=open, Esc=back)"]
            for i, it in enumerate(items[:8]):
                prefix = "> " if i == menu.get("selected", 0) else "  "
                label = it.get("label", it) if isinstance(it, dict) else str(it)
                lines.append(f"{prefix}{label}")
            if not items:
                lines.append("  (no history)")
            return lines
        # main
        lines = ["Navigation"]
        for i, it in enumerate(menu.get("items", [])):
            prefix = "> " if i == menu.get("selected", 0) else "  "
            lines.append(f"{prefix}{it}")
        lines.append("Up/Down Enter Esc")
        return lines

    def _menu_line_segments(self, menu: dict, line_index: int, text: str) -> list[tuple[str, str]]:
        """Return [(segment_text, style)] where style is 'normal' or 'match'."""
        if menu.get("mode") != "history_search":
            return [(text, "normal")]
        items = menu.get("items", [])
        # preview starts at: prompt, hint, items, separator, preview header
        preview_start = 2 + min(len(items), 10) + 1
        if line_index < preview_start:
            return [(text, "normal")]
        sel = max(0, min(menu.get("selected", 0), len(items) - 1)) if items else 0
        item = items[sel] if items and isinstance(items[sel], dict) else {}
        terms = [t for t in (item.get("terms") or []) if t]
        if not terms:
            return [(text, "normal")]
        lower = text.lower()
        spans = []
        for t in terms:
            tl = str(t).lower()
            if not tl:
                continue
            start = 0
            while True:
                p = lower.find(tl, start)
                if p == -1:
                    break
                spans.append((p, p + len(tl)))
                start = p + len(tl)
        if not spans:
            return [(text, "normal")]
        spans.sort()
        merged = []
        for a, b in spans:
            if not merged or a > merged[-1][1]:
                merged.append([a, b])
            else:
                merged[-1][1] = max(merged[-1][1], b)
        segs: list[tuple[str, str]] = []
        pos = 0
        for a, b in merged:
            if a > pos:
                segs.append((text[pos:a], "normal"))
            segs.append((text[a:b], "match"))
            pos = b
        if pos < len(text):
            segs.append((text[pos:], "normal"))
        return segs or [(text, "normal")]

    def _draw_menu(self) -> None:
        menu = self._menu
        if not menu:
            return
        ts = self.term.size
        old_rect = menu.get("rect")
        lines = self._menu_lines()
        width = min(ts.cols, max((len(l) for l in lines), default=20) + 2)
        height = min(len(lines), max(2, ts.rows - 1))
        top = max(1, ts.rows - self.status_rows - height)
        new_rect = (top, 1, width, height)

        out = bytearray()
        # Clear stale area from previous menu rect (size/position can change).
        if old_rect and old_rect != new_rect:
            otop, oleft, owidth, oheight = old_rect
            ntop, nleft, nwidth, nheight = new_rect
            needs_clear = (otop != ntop or oleft != nleft or owidth > nwidth or oheight > nheight)
            if needs_clear and self.last_frame_bytes:
                # Redraw underlying frame+status without stats/menu recursion.
                self._draw_frame(self.last_frame_bytes, record_stats=False, redraw_menu=False)
                ts = self.term.size
                lines = self._menu_lines()
                width = min(ts.cols, max((len(l) for l in lines), default=20) + 2)
                height = min(len(lines), max(2, ts.rows - 1))
                top = max(1, ts.rows - self.status_rows - height)
                new_rect = (top, 1, width, height)
            elif needs_clear:
                old_rows = set(range(otop, otop + oheight))
                new_rows = set(range(ntop, ntop + nheight))
                for row in sorted(old_rows - new_rows):
                    out += esc(f"[{row};{oleft}H")
                    out += esc("[0m")
                    out += b" " * max(0, owidth)
                if owidth > nwidth:
                    for row in sorted(old_rows & new_rows):
                        out += esc(f"[{row};{oleft + nwidth}H")
                        out += esc("[0m")
                        out += b" " * (owidth - nwidth)

        menu["rect"] = new_rect
        for i in range(height):
            row = top + i
            text = lines[i] if i < len(lines) else ""
            text = " " + text[: max(0, width - 2)] + " "
            text = text.ljust(width)[:width]
            out += esc(f"[{row};1H")
            out += esc("[0m")
            out += esc("[7m")
            segs = self._menu_line_segments(menu, i, text)
            for seg_text, style in segs:
                if style == "match":
                    out += esc("[0m") + esc("[1;31m") + seg_text.encode("utf-8", errors="replace") + esc("[0m") + esc("[7m")
                else:
                    out += seg_text.encode("utf-8", errors="replace")
            out += esc("[0m")
        self._out_write(bytes(out))

    async def _handle_menu_key(self, key: str) -> None:
        menu = self._menu
        if not menu:
            return
        mode = menu.get("mode", "main")
        if key == "\x1b":
            if mode in ("main", "find", "help", "history_search"):
                self._close_menu()
            else:
                menu["mode"] = "main"
                menu["selected"] = 0
                menu["items"] = self._main_menu_items()
                self._draw_menu()
            return

        if mode == "url":
            if key in ("\r", "\n"):
                url = menu.get("input", "").strip()
                self._close_menu()
                if url:
                    await self._navigate_to(url)
                return
            if key in ("\x7f", "\b"):
                menu["input"] = menu.get("input", "")[:-1]
                self._draw_menu()
                return
            if len(key) == 1 and 32 <= ord(key) < 127:
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
                return
            if key.startswith("\x1b"):
                return
            # allow basic utf8 paste/char
            if key and not key.startswith("\x1b"):
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
            return

        if mode == "find":
            if key in ("\r", "\n"):
                query = menu.get("input", "")
                self._close_menu()
                if query:
                    await self._find_in_page(query)
                return
            if key in ("\x7f", "\b"):
                menu["input"] = menu.get("input", "")[:-1]
                self._draw_menu()
                return
            if len(key) == 1 and 32 <= ord(key) < 127:
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
                return
            if key.startswith("\x1b"):
                return
            if key and not key.startswith("\x1b"):
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
            return

        if mode == "search":
            if key in ("\r", "\n"):
                query = (menu.get("input", "") or "").strip()
                self._close_menu()
                if query:
                    import urllib.parse
                    url = "https://duckduckgo.com/?q=" + urllib.parse.quote_plus(query)
                    await self._navigate_to(url)
                return
            if key in ("\x7f", "\b"):
                menu["input"] = menu.get("input", "")[:-1]
                self._draw_menu()
                return
            if len(key) == 1 and 32 <= ord(key) < 127:
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
                return
            if key.startswith("\x1b"):
                return
            if key and not key.startswith("\x1b"):
                menu["input"] = menu.get("input", "") + key
                self._draw_menu()
            return

        if mode == "history_search":
            items = menu.get("items", [])
            if key == "\x1b[A":
                menu["selected"] = max(0, menu.get("selected", 0) - 1)
                self._draw_menu()
                return
            if key == "\x1b[B":
                menu["selected"] = min(max(0, len(items) - 1), menu.get("selected", 0) + 1)
                self._draw_menu()
                return
            if key in ("\r", "\n"):
                if items:
                    sel = max(0, min(menu.get("selected", 0), len(items) - 1))
                    item = items[sel]
                    url = item.get("url", item) if isinstance(item, dict) else item
                    url = str(url or "").strip()
                    self._close_menu()
                    if url:
                        await self._navigate_to(url)
                return
            if key in ("\x7f", "\b"):
                menu["input"] = menu.get("input", "")[:-1]
                self._refresh_history_search_results()
                self._draw_menu()
                return
            if len(key) == 1 and 32 <= ord(key) < 127:
                menu["input"] = menu.get("input", "") + key
                self._refresh_history_search_results()
                self._draw_menu()
                return
            if key.startswith("\x1b"):
                return
            if key and not key.startswith("\x1b"):
                menu["input"] = menu.get("input", "") + key
                self._refresh_history_search_results()
                self._draw_menu()
            return

        if mode == "help":
            if key in ("\r", "\n", "q", "?", "\x1b"):
                self._close_menu()
            return

        if mode == "history":
            items = menu.get("items", [])
            if key == "\x1b[A":
                menu["selected"] = max(0, menu.get("selected", 0) - 1)
                self._draw_menu()
                return
            if key == "\x1b[B":
                menu["selected"] = min(max(0, len(items) - 1), menu.get("selected", 0) + 1)
                self._draw_menu()
                return
            if key in ("\r", "\n"):
                if items:
                    sel = max(0, min(menu.get("selected", 0), len(items) - 1))
                    item = items[sel]
                    self._close_menu()
                    if isinstance(item, dict) and item.get("entryId") is not None and self.cdp:
                        try:
                            await self.send("Page.navigateToHistoryEntry", {"entryId": item["entryId"]})
                        except Exception:
                            url = item.get("url", "")
                            if url:
                                await self._navigate_to(url)
                    else:
                        url = item.get("url", item) if isinstance(item, dict) else item
                        url = str(url)
                        if url:
                            await self._navigate_to(url)
                return
            return

        # main menu
        items = menu.get("items", [])
        if key == "s":
            await self._open_search_prompt()
            return
        if key == "\x1b[A":
            menu["selected"] = (menu.get("selected", 0) - 1) % len(items)
            self._draw_menu()
            return
        if key == "\x1b[B":
            menu["selected"] = (menu.get("selected", 0) + 1) % len(items)
            self._draw_menu()
            return
        if key in ("\r", "\n"):
            sel = menu.get("selected", 0)
            choice = items[sel] if 0 <= sel < len(items) else ""
            if choice == "Go to URL... (o)":
                self._close_menu()
                self._menu = {"mode": "url", "selected": 0, "items": [], "input": ""}
                self._draw_menu()
                return
            if choice == "Back ([ / Backspace)":
                self._close_menu()
                await self._nav_back_forward("back")
                return
            if choice == "Forward (])":
                self._close_menu()
                await self._nav_back_forward("forward")
                return
            if choice == "Bookmarks (Ctrl-B)":
                items = await self._get_bookmark_items()
                self._close_menu()
                self._menu = {"mode": "history", "title": "Bookmarks", "selected": 0, "items": items, "input": ""}
                self._draw_menu()
                return
            if choice == "Add Bookmark (a)":
                self._close_menu()
                await self._add_bookmark()
                return
            if choice == "Search web (s)":
                await self._open_search_prompt()
                return
            if choice == "History (h)":
                items = await self._get_browser_history_items()
                self._close_menu()
                self._menu = {"mode": "history", "title": "History", "selected": 0, "items": items, "input": ""}
                self._draw_menu()
                return
            if choice == "Search History (H)":
                await self._open_history_search()
                return
            if choice == "Help (?)":
                await self._open_help()
                return
            if choice == "Cycle Color Mode (c)":
                self._cycle_retro_mode()
                self._draw_menu()
                return
            if choice == "Quit (q/Q)":
                self._request_quit()
                return
            if choice == "Close":
                self._close_menu()
                return
        return

    def _ensure_tabs(self) -> None:
        if not self.tabs:
            self.tabs = [{"url": self.url, "title": self.title or self.url}]
            self.active_tab = 0
        self.active_tab = max(0, min(self.active_tab, len(self.tabs) - 1))

    def _save_active_tab_state(self) -> None:
        self._ensure_tabs()
        tab = self.tabs[self.active_tab]
        tab["url"] = self.url
        tab["title"] = self.title or self.url
        tab["last_frame_bytes"] = self.last_frame_bytes
        sp = self._scroll_positions.get(self.url)
        if sp:
            tab["scroll"] = {"x": sp[0], "y": sp[1], "sig": sp[2]}

    async def _switch_tab(self, index: int) -> None:
        self._ensure_tabs()
        if index < 0 or index >= len(self.tabs) or index == self.active_tab:
            return
        await self._save_scroll_position()
        self._save_active_tab_state()
        self.active_tab = index
        tab = self.tabs[self.active_tab]
        # preload saved scroll for restore on load
        sc = tab.get("scroll")
        if isinstance(sc, dict) and tab.get("url"):
            try:
                self._scroll_positions[tab["url"]] = (float(sc.get("x", 0)), float(sc.get("y", 0)), str(sc.get("sig", "")))
            except Exception:
                pass
        # show cached frame immediately if any
        if tab.get("last_frame_bytes"):
            self.last_frame_bytes = tab["last_frame_bytes"]
            self._last_frame_hash = None
            try:
                self._draw_frame(self.last_frame_bytes)
            except Exception:
                pass
        await self._navigate_to(tab.get("url") or "about:blank", record_tab=False)

    async def _new_tab(self, url: Optional[str] = None) -> None:
        self._ensure_tabs()
        if len(self.tabs) >= 4:
            self.status_msg = "max 4 tabs reached; close an existing tab to open a new one"
            self._refresh_status()
            return
        await self._save_scroll_position()
        self._save_active_tab_state()
        url = normalize_url(url or "https://wikipedia.org")
        self.tabs.append({"url": url, "title": url})
        self.active_tab = len(self.tabs) - 1
        await self._navigate_to(url, record_tab=False)

    async def _close_tab(self, index: Optional[int] = None) -> None:
        self._ensure_tabs()
        if index is None:
            index = self.active_tab
        if index < 0 or index >= len(self.tabs):
            return
        if len(self.tabs) == 1:
            # keep one tab, just go home
            self.tabs[0] = {"url": "https://wikipedia.org", "title": "https://wikipedia.org"}
            self.active_tab = 0
            await self._navigate_to(self.tabs[0]["url"], record_tab=False)
            return
        was_active = index == self.active_tab
        del self.tabs[index]
        if self.active_tab > index:
            self.active_tab -= 1
        if self.active_tab >= len(self.tabs):
            self.active_tab = len(self.tabs) - 1
        if was_active:
            tab = self.tabs[self.active_tab]
            sc = tab.get("scroll")
            if isinstance(sc, dict) and tab.get("url"):
                try:
                    self._scroll_positions[tab["url"]] = (float(sc.get("x", 0)), float(sc.get("y", 0)), str(sc.get("sig", "")))
                except Exception:
                    pass
            if tab.get("last_frame_bytes"):
                self.last_frame_bytes = tab["last_frame_bytes"]
                self._last_frame_hash = None
                try:
                    self._draw_frame(self.last_frame_bytes)
                except Exception:
                    pass
            await self._navigate_to(tab.get("url") or "about:blank", record_tab=False)
        else:
            self._refresh_status()

    async def _navigate_to(self, url: str, record_tab: bool = True) -> None:
        await self._save_scroll_position()
        url = normalize_url(url)
        self.args.url = url
        nav_url = self._prepare_nav_url(url)
        self._nav_url = nav_url
        self.url = url
        if record_tab:
            self._sync_active_tab_state()
        self._save_state()
        try:
            await self.send("Page.navigate", {"url": nav_url})
        except Exception as e:
            self.status_msg = f"nav err: {e}"
            out = bytearray()
            self._draw_status(out)
            self._out_write(bytes(out))

    async def _nav_back_forward(self, direction: str) -> None:
        if not self.cdp:
            return
        await self._save_scroll_position()
        try:
            hist = await self.send("Page.getNavigationHistory")
            entries = hist.get("entries", [])
            idx = hist.get("currentIndex", 0)
            target = idx - 1 if direction == "back" else idx + 1
            if 0 <= target < len(entries):
                await self.send("Page.navigateToHistoryEntry", {"entryId": entries[target]["id"]})
                # History restore may not repaint via screencast; make sure a
                # final screenshot is drawn once the page settles.
                self._pending_redraw = True
            else:
                self.status_msg = f"No {direction}"
                out = bytearray()
                self._draw_status(out)
                self._out_write(bytes(out))
        except Exception as e:
            self.status_msg = f"{direction} err: {e}"
            out = bytearray()
            self._draw_status(out)
            self._out_write(bytes(out))

    def _chrome_profile_base(self) -> str:
        return getattr(self, "_profile_dir", None) or getattr(self.args, "profile_dir", None) or os.path.expanduser("~/.tchrome")

    def _browser_session_path(self) -> str:
        return os.path.join(self._chrome_profile_base(), "browser-session.json")

    def _load_browser_session(self) -> Optional[dict]:
        p = self._browser_session_path()
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _save_browser_session(self, ws_url: str, pid: Optional[int]) -> None:
        p = self._browser_session_path()
        d = {
            "pid": pid,
            "ws_url": ws_url,
            "profile_dir": self._chrome_profile_base(),
            "created_at": time.time(),
            "last_used": time.time(),
            "tchrome_pid": os.getpid(),
        }
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(d, f)
        except Exception:
            pass

    def _touch_browser_session(self) -> None:
        d = self._load_browser_session() or {}
        if not d:
            return
        d["last_used"] = time.time()
        d["tchrome_pid"] = os.getpid()
        p = self._browser_session_path()
        try:
            with open(p, "w", encoding="utf-8") as f:
                json.dump(d, f)
        except Exception:
            pass

    def _clear_browser_session(self) -> None:
        try:
            os.unlink(self._browser_session_path())
        except Exception:
            pass

    def _spawn_browser_reaper(self, pid: int, ws_url: str, session_path: str, delay: int = 30) -> None:
        tty_path = ""
        try:
            tty_path = os.ttyname(sys.stdout.fileno())
        except Exception:
            tty_path = ""
        code = r'''
import json, os, time, sys
pid=int(sys.argv[1]); delay=int(sys.argv[2]); session_path=sys.argv[3]; ws_url=sys.argv[4]; tty_path=sys.argv[5] if len(sys.argv) > 5 else ""
log_path=os.path.join(os.path.dirname(session_path), "tchrome.log")
def log(msg):
    try:
        with open(log_path,'a',encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S') + ' ' + msg + '\n')
    except Exception:
        pass
def print_tty(msg):
    if not tty_path:
        return
    try:
        with open(tty_path,'w',encoding='utf-8',errors='replace') as f:
            f.write(msg + '\n')
    except Exception:
        pass
log(f"reaper: scheduled pid={pid} delay={delay}s")
time.sleep(delay)
checked_at = time.time()
try:
    with open(session_path,'r',encoding='utf-8') as f:
        d=json.load(f)
except Exception:
    d={}
if not isinstance(d, dict):
    d={}
# if session changed, don't kill
if d.get('pid') != pid or d.get('ws_url') != ws_url:
    log(f"reaper: skip pid={pid} (session changed)")
    sys.exit(0)
# if owning tchrome is still alive, don't kill
try:
    tpid = int(d.get('tchrome_pid') or 0)
except Exception:
    tpid = 0
if tpid > 0:
    try:
        os.kill(tpid, 0)
        tchrome_alive = True
    except Exception:
        tchrome_alive = False
    if tchrome_alive:
        log(f"reaper: skip pid={pid} (tchrome still alive tchrome_pid={tpid})")
        sys.exit(0)
# if recently used, don't kill
try:
    lu=float(d.get('last_used') or d.get('created_at') or 0)
except Exception:
    lu=0
if time.time() - lu < delay - 5:
    log(f"reaper: skip pid={pid} (session recently used)")
    sys.exit(0)
log(f"reaper: terminating tchrome browser backend pid={pid}")
try:
    os.kill(pid, 15)
except Exception as e:
    log(f"reaper: term failed pid={pid} err={e}")
time.sleep(1)
elapsed = time.time() - checked_at
try:
    os.kill(pid, 0)
    alive = True
except Exception:
    alive = False
if alive:
    try:
        os.kill(pid, 9)
        msg = f"reaper: tchrome browser backend exited after SIGKILL pid={pid} elapsed_since_liveness_check={elapsed:.1f}s"
        log(msg)
        print_tty(msg)
    except Exception as e:
        msg = f"reaper: kill -9 failed pid={pid} err={e} elapsed_since_liveness_check={elapsed:.1f}s"
        log(msg)
        print_tty(msg)
else:
    msg = f"reaper: tchrome browser backend exited after SIGTERM pid={pid} elapsed_since_liveness_check={elapsed:.1f}s"
    log(msg)
    print_tty(msg)
try:
    if os.path.exists(session_path):
        with open(session_path,'r',encoding='utf-8') as f:
            d2=json.load(f)
        if isinstance(d2, dict) and d2.get('pid') == pid:
            os.unlink(session_path)
            log(f"reaper: removed session file pid={pid}")
except Exception:
    pass
'''
        try:
            subprocess.Popen(
                [sys.executable, "-c", code, str(int(pid)), str(int(delay)), str(session_path), str(ws_url), str(tty_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
        except Exception:
            pass

    def _read_bookmarks(self) -> list[dict]:
        import glob
        base = self._chrome_profile_base()
        candidates = [
            os.path.join(base, "Default", "Bookmarks"),
            os.path.join(base, "Bookmarks"),
        ]
        for p in glob.glob(os.path.join(base, "Profile *", "Bookmarks")):
            if p not in candidates:
                candidates.append(p)
        items = []
        seen = set()
        for path in candidates:
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            roots = data.get("roots", {})
            stack = list(roots.values())
            while stack:
                node = stack.pop()
                if not isinstance(node, dict):
                    continue
                ntype = node.get("type")
                if ntype == "url":
                    url = (node.get("url") or "").strip()
                    name = (node.get("name") or "").strip()
                    if url and url not in seen:
                        seen.add(url)
                        label = f"{name} - {url}" if name and name != url else url
                        items.append({"label": label, "url": url, "entryId": None})
                for child in node.get("children", []) or []:
                    stack.append(child)
        return items[:50]

    async def _get_bookmark_items(self) -> list[dict]:
        items = await asyncio.to_thread(self._read_bookmarks)
        return items or [{"label": "(no bookmarks found)", "url": "", "entryId": None}]

    def _write_bookmark(self, url: str, title: str) -> tuple[bool, str]:
        import glob
        base = self._chrome_profile_base()
        path = os.path.join(base, "Default", "Bookmarks")
        if not os.path.isfile(path):
            for p in glob.glob(os.path.join(base, "Profile *", "Bookmarks")):
                path = p
                break
        if not os.path.isfile(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = {
                "roots": {
                    "bookmark_bar": {"children": [], "date_added": "0", "date_modified": "0", "id": "1", "name": "Bookmarks bar", "type": "folder"},
                    "other": {"children": [], "date_added": "0", "date_modified": "0", "id": "2", "name": "Other bookmarks", "type": "folder"},
                    "synced": {"children": [], "date_added": "0", "date_modified": "0", "id": "3", "name": "Mobile bookmarks", "type": "folder"},
                },
                "version": 1,
            }
        else:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                return False, f"bookmark read err: {e}"
        roots = data.setdefault("roots", {})
        bar = roots.setdefault("bookmark_bar", {"children": [], "type": "folder", "name": "Bookmarks bar", "id": "1", "date_added": "0", "date_modified": "0"})
        children = bar.setdefault("children", [])
        # avoid duplicates
        for c in children:
            if isinstance(c, dict) and c.get("type") == "url" and c.get("url") == url:
                return False, "bookmark already exists"
        # Chrome uses microseconds since 1601-01-01
        epoch_1601 = 11644473600
        now_us = str(int((time.time() + epoch_1601) * 1_000_000))
        # pick next id
        max_id = 0
        stack = list(roots.values())
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                try:
                    max_id = max(max_id, int(node.get("id", "0")))
                except Exception:
                    pass
                for ch in node.get("children", []) or []:
                    stack.append(ch)
        node = {
            "date_added": now_us,
            "id": str(max_id + 1),
            "name": title or url,
            "type": "url",
            "url": url,
        }
        children.append(node)
        bar["date_modified"] = now_us
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            return True, "bookmark added"
        except Exception as e:
            return False, f"bookmark write err: {e}"

    async def _add_bookmark(self) -> None:
        url = (self.url or "").strip()
        if not url:
            self.status_msg = "bookmark: no url"
            self._refresh_status()
            return
        title = (self.title or "").strip()
        if not title and self.cdp:
            try:
                r = await self.send("Runtime.evaluate", {"expression": "document.title || ''", "returnByValue": True})
                title = str(r.get("result", {}).get("value") or "").strip()
            except Exception:
                pass
        ok, msg = await asyncio.to_thread(self._write_bookmark, url, title)
        self.status_msg = msg
        self._refresh_status()

    async def _record_history_entry(self) -> None:
        if not self.cdp:
            return
        url = (self.url or "").strip()
        if not url or url.startswith("about:"):
            return
        js = """
(() => {
  const title = document.title || '';
  const body = document.body;
  let text = '';
  try { text = body ? (body.innerText || '') : ''; } catch (e) { text = ''; }
  return {title, text: String(text).slice(0, 20000)};
})()
"""
        title = getattr(self, "title", "") or ""
        content = ""
        try:
            r = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
            v = r.get("result", {}).get("value") or {}
            title = str(v.get("title") or title or "").strip()
            content = str(v.get("text") or "").strip()
        except Exception:
            pass
        if title:
            self.title = title
            try:
                self._sync_active_tab_state()
            except Exception:
                pass
        try:
            await asyncio.to_thread(self._upsert_history_page, url, title, content)
        except Exception:
            pass

    def _history_db_path(self) -> str:
        return profile_path("history.sqlite3")

    def _init_history_db(self, con) -> None:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS pages (
                url TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                url_lc TEXT NOT NULL DEFAULT '',
                title_lc TEXT NOT NULL DEFAULT '',
                content_lc TEXT NOT NULL DEFAULT '',
                last_visited REAL NOT NULL DEFAULT 0,
                visit_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_pages_last_visited ON pages(last_visited DESC)")

    def _upsert_history_page(self, url: str, title: str, content: str) -> None:
        import sqlite3
        url = (url or "").strip()
        if not url or url.startswith("about:") or url.startswith("file:///tmp/tchrome-md-"):
            return
        title = (title or "").strip()
        content = (content or "").strip()
        if len(content) > 20000:
            content = content[:20000]
        url_lc = url.lower()
        title_lc = title.lower()
        content_lc = content.lower()
        now = time.time()
        con = sqlite3.connect(self._history_db_path(), timeout=1)
        try:
            self._init_history_db(con)
            con.execute(
                """
                INSERT INTO pages(url, title, content, url_lc, title_lc, content_lc, last_visited, visit_count)
                VALUES(?, ?, ?, ?, ?, ?, ?, 1)
                ON CONFLICT(url) DO UPDATE SET
                    title=excluded.title,
                    content=CASE WHEN excluded.content != '' THEN excluded.content ELSE pages.content END,
                    url_lc=excluded.url_lc,
                    title_lc=excluded.title_lc,
                    content_lc=CASE WHEN excluded.content_lc != '' THEN excluded.content_lc ELSE pages.content_lc END,
                    last_visited=excluded.last_visited,
                    visit_count=pages.visit_count + 1
                """,
                (url, title, content, url_lc, title_lc, content_lc, now),
            )
            con.commit()
        finally:
            con.close()

    def _search_history_pages(self, query: str, limit: int = 10) -> list[dict]:
        import sqlite3
        q = (query or "").strip().lower()
        if not q:
            return []
        terms = [t for t in re.split(r"\s+", q) if t]
        if not terms:
            return []
        con = sqlite3.connect(self._history_db_path(), timeout=1)
        try:
            self._init_history_db(con)
            # coarse filter: any term appears in any field
            where = " OR ".join(["(url_lc LIKE ? OR title_lc LIKE ? OR content_lc LIKE ?)"] * len(terms))
            params = []
            for t in terms:
                like = f"%{t}%"
                params.extend([like, like, like])
            rows = con.execute(
                f"SELECT url, title, content, url_lc, title_lc, content_lc, last_visited, visit_count FROM pages WHERE {where} ORDER BY last_visited DESC LIMIT 500",
                params,
            ).fetchall()
        finally:
            con.close()

        def _snippet(text: str, text_lc: str, terms_list: list[str], width: int = 50) -> str:
            text = re.sub(r"\s+", " ", (text or "")).strip()
            text_lc = text_lc or text.lower()
            if not text:
                return ""
            pos = -1
            for t in terms_list:
                p = text_lc.find(t)
                if p != -1 and (pos == -1 or p < pos):
                    pos = p
            if pos == -1:
                return text[:width]
            before = max(8, width // 4)
            start = max(0, pos - before)
            end = min(len(text), start + width)
            start = max(0, end - width)
            s = text[start:end]
            if start > 0:
                s = "..." + s
            if end < len(text):
                s = s + "..."
            # Ensure matched text is actually visible; fallback to lowercased window if indices mismatch.
            if not any(t.lower() in s.lower() for t in terms_list):
                tl = text.lower()
                for t in terms_list:
                    p = tl.find(t.lower())
                    if p != -1:
                        start2 = max(0, p - before)
                        end2 = min(len(tl), start2 + width)
                        start2 = max(0, end2 - width)
                        s2 = tl[start2:end2]
                        if start2 > 0:
                            s2 = "..." + s2
                        if end2 < len(tl):
                            s2 = s2 + "..."
                        return s2
            return s

        scored = []
        for url, title, content, url_lc, title_lc, content_lc, last_visited, visit_count in rows:
            score = 0
            for t in terms:
                score += (url_lc or "").count(t)
                score += (title_lc or "").count(t)
                score += (content_lc or "").count(t)
            if score <= 0:
                continue
            # Prefer a snippet from a field that actually contains a match.
            preview = ""
            candidates = [
                (content or "", content_lc or ""),
                (title or "", title_lc or ""),
                (url or "", url_lc or ""),
            ]
            for text, text_lc in candidates:
                if not text:
                    continue
                tl = text_lc or text.lower()
                if any(t in tl for t in terms):
                    preview = _snippet(text, tl, terms, width=50)
                    if preview:
                        break
            if not preview:
                # no direct match found in stored fields; show content/title fallback
                for text, text_lc in candidates:
                    if text:
                        preview = _snippet(text, text_lc or text.lower(), terms, width=50)
                        if preview:
                            break
            scored.append({
                "url": url,
                "title": title or "",
                "score": score,
                "last_visited": last_visited or 0,
                "visit_count": visit_count or 0,
                "preview": preview,
                "terms": terms,
            })
        scored.sort(key=lambda x: (-x["score"], -x["last_visited"], -x["visit_count"]))
        items = []
        for it in scored[:limit]:
            title = it["title"] or it["url"]
            label = f"[{it['score']}] {title} - {it['url']}" if title != it["url"] else f"[{it['score']}] {it['url']}"
            items.append({
                "label": label,
                "url": it["url"],
                "entryId": None,
                "score": it["score"],
                "preview": it.get("preview", ""),
                "terms": it.get("terms", []),
            })
        return items

    def _read_browser_history(self) -> list[dict]:
        import glob
        import sqlite3
        import tempfile
        base = self._chrome_profile_base()
        candidates = [
            os.path.join(base, "Default", "History"),
            os.path.join(base, "History"),
        ]
        for p in glob.glob(os.path.join(base, "Profile *", "History")):
            if p not in candidates:
                candidates.append(p)
        items = []
        seen = set()
        for path in candidates:
            if not os.path.isfile(path):
                continue
            rows = []
            # Try immutable read-only first (works while Chrome is running)
            for uri in (f"file:{path}?mode=ro&immutable=1",):
                try:
                    con = sqlite3.connect(uri, uri=True, timeout=1)
                    try:
                        cur = con.execute(
                            "SELECT url, title, last_visit_time FROM urls ORDER BY last_visit_time DESC LIMIT 50"
                        )
                        rows = cur.fetchall()
                    finally:
                        con.close()
                    if rows:
                        break
                except Exception:
                    rows = []
            if not rows:
                # fallback: copy to temp
                try:
                    os.makedirs(profile_path("tmp"), exist_ok=True)
                    fd, tmp = tempfile.mkstemp(prefix="tchrome-hist-", suffix=".db", dir=profile_path("tmp"))
                    os.close(fd)
                    shutil.copy2(path, tmp)
                    try:
                        con = sqlite3.connect(tmp, timeout=1)
                        try:
                            cur = con.execute(
                                "SELECT url, title, last_visit_time FROM urls ORDER BY last_visit_time DESC LIMIT 50"
                            )
                            rows = cur.fetchall()
                        finally:
                            con.close()
                    finally:
                        try:
                            os.unlink(tmp)
                        except Exception:
                            pass
                except Exception:
                    rows = []
            for url, title, _ts in rows:
                url = (url or "").strip()
                title = (title or "").strip()
                if not url or url in seen:
                    continue
                seen.add(url)
                label = f"{title} - {url}" if title and title != url else url
                items.append({"label": label, "url": url, "entryId": None})
        return items[:50]

    async def _get_browser_history_items(self) -> list[dict]:
        items = await asyncio.to_thread(self._read_browser_history)
        return items or [{"label": "(no browser history found)", "url": "", "entryId": None}]

    async def _get_history_items(self) -> list[dict]:
        if not self.cdp:
            return [{"label": u, "url": u, "entryId": None} for u in reversed(self._history[-20:])]
        try:
            hist = await self.send("Page.getNavigationHistory")
            entries = hist.get("entries", [])
            current = hist.get("currentIndex", 0)
            items = []
            for i, e in enumerate(entries):
                url = e.get("url", "")
                title = e.get("title", "")
                label = url
                if title and title != url:
                    label = f"{title} - {url}"
                if i == current:
                    label = f"* {label}"
                items.append({"label": label, "url": url, "entryId": e.get("id")})
            items = list(reversed(items[-20:]))
            return items or [{"label": u, "url": u, "entryId": None} for u in reversed(self._history[-20:])]
        except Exception:
            return [{"label": u, "url": u, "entryId": None} for u in reversed(self._history[-20:])]

    async def _handle_menu_mouse(self, col: int, row: int) -> bool:
        menu = self._menu
        if not menu:
            return False
        rect = menu.get("rect")
        if not rect:
            return False
        top, left, width, height = rect
        if not (top <= row < top + height and left <= col < left + width):
            return False
        mode = menu.get("mode", "main")
        idx = row - top
        lines = self._menu_lines()
        if mode == "main":
            # lines: [title, item0, item1, ..., hint]
            items = menu.get("items", [])
            item_idx = idx - 1
            if 0 <= item_idx < len(items):
                menu["selected"] = item_idx
                choice = items[item_idx]
                if choice == "Go to URL... (o)":
                    self._close_menu()
                    self._menu = {"mode": "url", "selected": 0, "items": [], "input": ""}
                    self._draw_menu()
                elif choice == "Back ([ / Backspace)":
                    self._close_menu()
                    await self._nav_back_forward("back")
                elif choice == "Forward (])":
                    self._close_menu()
                    await self._nav_back_forward("forward")
                elif choice == "Bookmarks (Ctrl-B)":
                    items = await self._get_bookmark_items()
                    self._close_menu()
                    self._menu = {"mode": "history", "title": "Bookmarks", "selected": 0, "items": items, "input": ""}
                    self._draw_menu()
                elif choice == "Add Bookmark (a)":
                    self._close_menu()
                    await self._add_bookmark()
                elif choice == "Search web (s)":
                    await self._open_search_prompt()
                elif choice == "History (h)":
                    items = await self._get_browser_history_items()
                    self._close_menu()
                    self._menu = {"mode": "history", "title": "History", "selected": 0, "items": items, "input": ""}
                    self._draw_menu()
                elif choice == "Search History (H)":
                    await self._open_history_search()
                elif choice == "Help (?)":
                    await self._open_help()
                elif choice == "Cycle Color Mode (c)":
                    self._cycle_retro_mode()
                    self._draw_menu()
                elif choice == "Quit (q/Q)":
                    self._request_quit()
                elif choice == "Close":
                    self._close_menu()
                else:
                    self._draw_menu()
            else:
                self._draw_menu()
            return True
        if mode == "history":
            # lines: [title, items...]
            items = menu.get("items", [])
            item_idx = idx - 1
            if 0 <= item_idx < len(items):
                menu["selected"] = item_idx
                item = items[item_idx]
                self._close_menu()
                if isinstance(item, dict) and item.get("entryId") is not None and self.cdp:
                    try:
                        await self.send("Page.navigateToHistoryEntry", {"entryId": item["entryId"]})
                    except Exception:
                        url = item.get("url", "")
                        if url:
                            await self._navigate_to(url)
                else:
                    url = item.get("url", item) if isinstance(item, dict) else item
                    url = str(url)
                    if url:
                        await self._navigate_to(url)
            else:
                self._draw_menu()
            return True
        if mode == "history_search":
            # lines: [prompt, hint, items...]
            items = menu.get("items", [])
            item_idx = idx - 2
            if 0 <= item_idx < len(items):
                menu["selected"] = item_idx
                item = items[item_idx]
                url = item.get("url", item) if isinstance(item, dict) else item
                url = str(url or "").strip()
                self._close_menu()
                if url:
                    await self._navigate_to(url)
            else:
                self._draw_menu()
            return True
        if mode == "url":
            self._draw_menu()
            return True
        if mode == "find":
            self._draw_menu()
            return True
        return True

    async def _find_in_page(self, query: str) -> None:
        if not self.cdp:
            return
        self._last_find_query = query
        js = """
(q) => {
  try {
    const found = window.find(q, false, false, true, false, false, false);
    return !!found;
  } catch (e) {
    return false;
  }
}
"""
        try:
            r = await self.send("Runtime.evaluate", {
                "expression": f"({js})({json.dumps(query)})",
                "returnByValue": True,
            })
            found = bool(r.get("result", {}).get("value"))
            self.status_msg = f"find: '{query}'" + ("" if found else " (not found)")
        except Exception as e:
            self.status_msg = f"find err: {e}"
        if self.status_rows > 0:
            out = bytearray()
            self._draw_status(out)
            self._out_write(bytes(out))

    async def _scroll(self, action: str) -> None:
        if not self.cdp:
            return
        js_map = {
            "down": "window.scrollBy({top: 60, left: 0, behavior: 'instant'})",
            "up": "window.scrollBy({top: -60, left: 0, behavior: 'instant'})",
            "pagedown": "window.scrollBy({top: window.innerHeight, left: 0, behavior: 'instant'})",
            "pageup": "window.scrollBy({top: -window.innerHeight, left: 0, behavior: 'instant'})",
            "top": "window.scrollTo({top: 0, left: 0, behavior: 'instant'})",
            "bottom": "window.scrollTo({top: Math.max(document.body.scrollHeight, document.documentElement.scrollHeight), left: 0, behavior: 'instant'})",
        }
        expr = js_map.get(action)
        if not expr:
            return
        try:
            await self.send("Runtime.evaluate", {"expression": expr})
        except Exception:
            pass

    async def _save_scroll_position(self) -> None:
        if not self.cdp or not self.url:
            return
        js = """
(() => {
  const b = document.body;
  const e = document.documentElement;
  const sig = ((b ? b.innerText.length : 0) + ":" + (e ? e.scrollHeight : 0) + ":" + (document.title || ""));
  return {x: window.scrollX || 0, y: window.scrollY || 0, sig};
})()
"""
        try:
            r = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
            v = r.get("result", {}).get("value") or {}
            self._scroll_positions[self.url] = (float(v.get("x", 0)), float(v.get("y", 0)), str(v.get("sig", "")))
        except Exception:
            pass

    async def _restore_scroll_position(self, url: str) -> None:
        if not self.cdp:
            return
        entry = self._scroll_positions.get(url)
        if not entry:
            return
        x, y, old_sig = entry
        if y <= 0 and x <= 0:
            return
        js_sig = """
(() => {
  const b = document.body;
  const e = document.documentElement;
  return ((b ? b.innerText.length : 0) + ":" + (e ? e.scrollHeight : 0) + ":" + (document.title || ""));
})()
"""
        try:
            # best-effort restore even if page content changed slightly (e.g. restart)
            await self.send("Runtime.evaluate", {"expression": f"window.scrollTo({{top:{int(y)},left:{int(x)},behavior:'instant'}})"})
        except Exception:
            pass

    def _state_path(self) -> str:
        base = self._chrome_profile_base()
        return os.path.join(base, "tchrome-state.json")

    def _sync_active_tab_state(self) -> None:
        if not self.tabs:
            self.tabs = [{"url": self.url, "title": self.title or self.url}]
            self.active_tab = 0
        if 0 <= self.active_tab < len(self.tabs):
            tab = self.tabs[self.active_tab]
            # Don't overwrite real tab with idle about:blank.
            if not (self.url or "").startswith("about:blank"):
                tab["url"] = self.url
                tab["title"] = self.title or self.url
                sp = self._scroll_positions.get(self.url)
                if sp:
                    tab["scroll"] = {"x": sp[0], "y": sp[1], "sig": sp[2]}

    def _save_state(self) -> None:
        try:
            self._sync_active_tab_state()
            os.makedirs(os.path.dirname(self._state_path()), exist_ok=True)
            last_url = self.url
            if (last_url or "").startswith("about:blank"):
                # Preserve previous real URL when idling browser.
                try:
                    with open(self._state_path(), "r", encoding="utf-8") as f:
                        old = json.load(f)
                    if isinstance(old, dict) and old.get("last_url") and not str(old.get("last_url")).startswith("about:blank"):
                        last_url = old["last_url"]
                except Exception:
                    pass
            tabs = []
            for t in self.tabs[:4]:
                u = t.get("url", "")
                tabs.append({"url": u, "title": t.get("title",""), "scroll": t.get("scroll")})
            data = {
                "last_url": last_url,
                "active_tab": self.active_tab,
                "tabs": tabs,
            }
            with open(self._state_path(), "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception:
            pass

    async def _scroll_save_loop(self) -> None:
        while self.running:
            try:
                await self._save_scroll_position()
                self._save_state()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass

    async def detect_videos(self) -> list[str]:
        """Detect video URLs on the current page that yt-dlp may be able to download."""
        if not self.cdp:
            return []
        js = r"""
(() => {
  const out = new Set();
  const add = (v) => { if (v && typeof v === 'string') { v = v.trim(); if (v) out.add(v); } };
  add(location.href);
  document.querySelectorAll('video').forEach(v => {
    add(v.currentSrc); add(v.src);
    v.querySelectorAll('source').forEach(s => add(s.src));
  });
  document.querySelectorAll('audio').forEach(a => {
    add(a.currentSrc); add(a.src);
    a.querySelectorAll('source').forEach(s => add(s.src));
  });
  document.querySelectorAll('iframe').forEach(f => add(f.src));
  document.querySelectorAll('meta[property="og:video"], meta[property="og:video:url"], meta[property="og:video:secure_url"]').forEach(m => add(m.content));
  document.querySelectorAll('a[href]').forEach(a => add(a.href));
  return Array.from(out);
})()
"""
        try:
            r = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
            candidates = r.get("result", {}).get("value", []) or []
        except Exception:
            candidates = [self.url]

        # Filter to likely yt-dlp-downloadable URLs
        patterns = [
            r"youtube\.com/watch", r"youtu\.be/", r"youtube\.com/shorts/",
            r"youtube\.com/embed/", r"vimeo\.com/", r"dailymotion\.com/",
            r"twitch\.tv/videos/", r"twitch\.tv/.+/clip/", r"twitter\.com/.+/status/",
            r"x\.com/.+/status/", r"soundcloud\.com/", r"tiktok\.com/",
        ]
        media_ext = (".mp4",".m3u8",".webm",".mp3",".m4a",".ogg",".wav",".flv",".mkv",".mov",".gif",".gifv")
        seen = set()
        found = []
        for u in candidates:
            if not isinstance(u, str):
                continue
            u = u.strip()
            if not u or u in seen:
                continue
            seen.add(u)
            lu = u.lower()
            if any(re.search(p, lu) for p in patterns) or any(ext in lu for ext in media_ext):
                found.append(u)
        # Always include current page URL as first candidate if it looks like a video page
        cur = self.url.strip()
        if cur and cur not in found and any(re.search(p, cur.lower()) for p in patterns):
            found.insert(0, cur)
        self.video_urls = found
        downloading = getattr(self, "_download_task", None) and not self._download_task.done()
        if not downloading:
            if found:
                self.status_msg = f"DL videos: {len(found)}"
            else:
                self.status_msg = ""
        try:
            with open("/tmp/tchrome-videos.txt", "w", encoding="utf-8") as f:
                f.write("\n".join(found))
        except Exception:
            pass
        tlog(f"video detect: {len(found)} url={self.url}")
        for u in found[:10]:
            tlog(f"  video: {u}")
        return found

    # --- input handling ------------------------------------------------------

    def _map_mouse(self, col: int, row: int) -> Optional[tuple[float, float]]:
        ts = self.term.size
        # col,row are 1-based terminal cells
        px = (col - 1) * ts.cell_w + ts.cell_w // 2
        py = (row - 1) * ts.cell_h + ts.cell_h // 2
        img_x = px - self.img_origin_x
        img_y = py - self.img_origin_y
        off_x, off_y, cw, ch = self._content_rect
        cx = img_x - off_x
        cy = img_y - off_y
        if cx < 0 or cy < 0 or cx >= cw or cy >= ch:
            return None
        css_x = cx * self.viewport_w / cw
        css_y = cy * self.viewport_h / ch
        if self.debug_mouse:
            sys.stderr.write(f"mouse cell={col},{row} px={px},{py} img={img_x},{img_y} css={css_x:.1f},{css_y:.1f}\n")
            sys.stderr.flush()
        return float(css_x), float(css_y)

    def _img_pos_from_css(self, x: float, y: float) -> Optional[tuple[int, int]]:
        off_x, off_y, cw, ch = self._content_rect
        if cw <= 0 or ch <= 0 or self.viewport_w <= 0 or self.viewport_h <= 0:
            return None
        ix = int(off_x + x * cw / self.viewport_w)
        iy = int(off_y + y * ch / self.viewport_h)
        ix = max(0, min(self.img_w - 1, ix))
        iy = max(0, min(self.img_h - 1, iy))
        return (ix, iy)

    async def _redraw_hover_cursor(self) -> None:
        if not self._last_img or getattr(self, "_hover_redraw_busy", False):
            return
        now = time.monotonic()
        if now - getattr(self, "_hover_last_draw", 0.0) < 0.05:
            return
        self._hover_redraw_busy = True
        self._hover_last_draw = now
        try:
            hover_pos = self._hover_img_pos
            last_img = self._last_img
            def _render():
                img = apply_retro_mode(last_img, getattr(self.args, "retro_mode", "none"), getattr(self, "_flicker_phase", 0))
                img = _draw_hover_x(img, hover_pos)
                return encode_sixel(
                    img.tobytes(), img.size[0], img.size[1],
                    colors=self.args.sixel_colors,
                    dither=self.args.sixel_dither,
                    method=self.args.sixel_encoder,
                )
            sixel = await asyncio.to_thread(_render)
            if not self._rate_check(len(sixel), consume=True):
                return
            self.last_frame_bytes = sixel
            self._draw_frame(sixel, record_stats=False, redraw_menu=True)
        except Exception:
            pass
        finally:
            self._hover_redraw_busy = False

    async def _handle_mouse(self, m: dict) -> None:
        if not self.cdp or not getattr(self.cdp, "ws", None):
            self.status_msg = "CDP: disconnected"
            self._refresh_status()
            return
        pos = self._map_mouse(m["col"], m["row"])
        # Hover tracking (any mouse event with position)
        if pos is not None:
            new_hover = self._img_pos_from_css(pos[0], pos[1])
            if new_hover != getattr(self, "_hover_img_pos", None):
                self._hover_img_pos = new_hover
                asyncio.create_task(self._redraw_hover_cursor())
        else:
            if getattr(self, "_hover_img_pos", None) is not None:
                self._hover_img_pos = None
                asyncio.create_task(self._redraw_hover_cursor())
        if pos is None:
            # Status bar click: if on DL videos indicator, start download
            ts = self.term.size
            if (
                self.status_rows > 0
                and m.get("row") == ts.rows
                and m.get("pressed")
                and not m.get("motion")
                and not m.get("wheel")
            ):
                col = m.get("col", 0)
                if self._menu:
                    handled = await self._handle_menu_mouse(col, m.get("row", 0))
                    if not handled:
                        self._close_menu()
                    return
                br = getattr(self, "_status_brand_range", None)
                if br and br[0] <= col <= br[1]:
                    await self._open_nav_menu()
                    return
                for start, end, idx in getattr(self, "_status_tab_close_ranges", []):
                    if start <= col <= end:
                        await self._close_tab(idx)
                        return
                for start, end, idx in getattr(self, "_status_tab_ranges", []):
                    if start <= col <= end:
                        await self._switch_tab(idx)
                        return
                qr = getattr(self, "_status_quit_range", None)
                if qr and qr[0] <= col <= qr[1]:
                    tlog("quit via status bar click")
                    self._request_quit()
                    return
                mr = getattr(self, "_status_metric_range", None)
                if mr and mr[0] <= col <= mr[1]:
                    self._cycle_rate_limit()
                    return
                ur = getattr(self, "_status_url_range", None)
                if ur and ur[0] <= col <= ur[1]:
                    if self._menu:
                        self._close_menu()
                    self._menu = {"mode": "url", "selected": 0, "items": [], "input": self.url}
                    self._draw_menu()
                    return
                yr = getattr(self, "_status_yt_range", None)
                if yr and yr[0] <= col <= yr[1] and self.video_urls:
                    await self.download_video()
            if self._menu and m.get("pressed") and not m.get("motion") and not m.get("wheel"):
                handled = await self._handle_menu_mouse(m.get("col", 0), m.get("row", 0))
                if not handled:
                    self._close_menu()
            return
        x, y = pos
        if self._menu:
            if m.get("pressed") and not m.get("motion") and not m.get("wheel"):
                handled = await self._handle_menu_mouse(m.get("col", 0), m.get("row", 0))
                if not handled:
                    self._close_menu()
            return
        btn_name = {0: "left", 1: "middle", 2: "right"}.get(m["btn"], "none")
        if m["wheel"]:
            delta = -120 if m["btn"] == 0 else 120
            await self.send("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": x, "y": y,
                "deltaX": 0, "deltaY": delta, "button": "none",
            })
            return

        if m["motion"]:
            if self.mouse_btn_down:
                await self.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": x, "y": y,
                    "button": btn_name, "buttons": 1,
                })
            else:
                await self.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": x, "y": y,
                    "button": "none", "buttons": 0,
                })
            return

        if m["pressed"]:
            self.mouse_btn_down = True
            await self.send("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": x, "y": y,
                "button": btn_name, "buttons": 1, "clickCount": 1,
            })
        else:
            self.mouse_btn_down = False
            await self.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x, "y": y,
                "button": btn_name, "buttons": 0, "clickCount": 1,
            })

    def _request_quit(self) -> None:
        self.running = False
        try:
            if self._shutdown is not None:
                self._shutdown.set()
        except Exception:
            pass

    async def _debug_quit(self) -> None:
        import threading
        import traceback
        lines = []
        now = time.monotonic()
        lines.append(f"=== tchrome debug quit {time.strftime('%Y-%m-%d %H:%M:%S')} ===")
        lines.append(f"pid={os.getpid()} url={self.url}")
        lines.append(f"running={self.running} screencast={getattr(self,'_screencast',None)}")
        lines.append(f"viewport={self.viewport_w}x{self.viewport_h} img={self.img_w}x{self.img_h}")
        lines.append(f"fps={self._fps_str()} xfer={self._xfer_rate_str()}")
        lines.append(f"frame_lock_locked={self.frame_lock.locked()}")
        lines.append(f"last_frame_draw_ago={now - self._last_frame_draw:.3f}s min_frame_interval={self._min_frame_interval:.3f}s")
        lines.append(f"frame_cost_ema={self._frame_cost_ema:.3f}s write_cost_ema={self._write_cost_ema:.3f}s achievable_fps={self._achievable_fps:.1f} backlog={len(self._frame_backlog)} skipped={self._frames_skipped}")
        lines.append(f"rate_limit={self._rate_limit_bps/1024:.0f} kB/s tokens={self._rate_tokens/1024:.0f} kB")
        lines.append(f"frame_times={len(self._frame_times)} xfer_samples={len(self._xfer_samples)}")
        lines.append(f"last_frame_bytes={len(self.last_frame_bytes) if self.last_frame_bytes else 0}")
        lines.append(f"retro_mode={getattr(self.args,'retro_mode','none')} flicker_phase={getattr(self,'_flicker_phase',0)}")
        lines.append(f"quality={getattr(self.args,'quality',None)} sixel_colors={getattr(self.args,'sixel_colors',None)} sixel_dither={getattr(self.args,'sixel_dither',None)} sixel_encoder={getattr(self.args,'sixel_encoder',None)}")
        lines.append(f"bwlimit=n/a")
        # asyncio tasks
        try:
            tasks = list(asyncio.all_tasks())
            lines.append(f"asyncio_tasks={len(tasks)}")
            for t in tasks:
                lines.append(f"  task={t!r} done={t.done()} cancelled={t.cancelled()}")
                st = t.get_stack(limit=5)
                for fr in st:
                    lines.append(f"    at {fr.f_code.co_filename}:{fr.f_lineno} {fr.f_code.co_name}")
        except Exception as e:
            lines.append(f"asyncio_tasks_error={e}")
        # thread stacks
        try:
            frames = sys._current_frames()
            for th in threading.enumerate():
                lines.append(f"thread name={th.name} ident={th.ident} daemon={th.daemon} alive={th.is_alive()}")
                fr = frames.get(th.ident)
                if fr:
                    for fn, ln, func, text in traceback.extract_stack(fr, limit=10):
                        lines.append(f"  {fn}:{ln} in {func}: {text}")
        except Exception as e:
            lines.append(f"thread_dump_error={e}")
        msg = "\n".join(lines) + "\n"
        try:
            with open(profile_path("tchrome.log"), "a", encoding="utf-8") as f:
                f.write(msg)
        except Exception:
            pass
        try:
            sys.stderr.write(msg)
            sys.stderr.flush()
        except Exception:
            pass
        self._request_quit()

    async def _is_editing_text(self) -> bool:
        if not self.cdp:
            return False
        js = """
(() => {
  const el = document.activeElement;
  if (!el) return false;
  const tag = (el.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select") return true;
  if (el.isContentEditable) return true;
  return !!el.closest('[contenteditable="true"], [contenteditable=""]');
})()
"""
        try:
            r = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
            return bool(r.get("result", {}).get("value"))
        except Exception:
            return True

    async def _full_refresh(self) -> None:
        out = bytearray()
        out += esc("[2J")
        out += esc("[H")
        self._last_frame_hash = None
        self.status_msg = "refreshed (Ctrl-L)"
        if self.last_frame_bytes:
            # _draw_frame writes to terminal and redraws status
            self._draw_frame(self.last_frame_bytes)
        else:
            if self.status_rows > 0:
                self._draw_status(out)
            self._out_write(bytes(out))
        if self._menu:
            self._menu.pop("rect", None)
            self._draw_menu()

    async def _handle_key(self, key: str) -> None:
        if key == "\x0c":  # Ctrl-L
            await self._full_refresh()
            return
        if key == "\x11":  # Ctrl-Q
            tlog("quit via Ctrl-Q")
            self._request_quit()
            return
        if self._menu:
            await self._handle_menu_key(key)
            return
        if key in ("\x7f", "\b"):
            if not await self._is_editing_text():
                await self._nav_back_forward("back")
                return
        if key in ("q", "/", "d", "D", "n", "j", "k", "b", " ", "g", "G", "o", "r", "a", "s", "[", "]", "Q", "h", "H", "?", "t", "x", "1", "2", "3", "4", "c") and not await self._is_editing_text():
            if key == "q":
                self._request_quit()
                return
            if key == "Q":
                await self._debug_quit()
                return
            if key == "c":
                self._cycle_retro_mode()
                return
            if key == "?":
                await self._open_help()
                return
            if key == "H":
                await self._open_history_search()
                return
            if key == "h":
                items = await self._get_browser_history_items()
                if self._menu:
                    self._close_menu()
                self._menu = {"mode": "history", "title": "History", "selected": 0, "items": items, "input": ""}
                self._draw_menu()
                return
            if key == "t":
                await self._new_tab()
                return
            if key == "x":
                await self._close_tab()
                return
            if key in ("1", "2", "3", "4"):
                await self._switch_tab(int(key) - 1)
                return
            if key == "d":
                if self.cdp:
                    await self.download_video()
                return
            if key == "D":
                if self.cdp:
                    asyncio.create_task(self.save_page_monolith())
                return
            if key == "/":
                if self.cdp:
                    await self._open_find_prompt()
                return
            if key == "o":
                if self._menu:
                    self._close_menu()
                self._menu = {"mode": "url", "selected": 0, "items": [], "input": ""}
                self._draw_menu()
                return
            if key == "s":
                await self._open_search_prompt()
                return
            if key == "r":
                if self.cdp:
                    await self._save_scroll_position()
                    try:
                        await self.send("Page.reload", {"ignoreCache": False})
                    except Exception as e:
                        self.status_msg = f"reload err: {e}"
                        self._refresh_status()
                return
            if key == "a":
                await self._add_bookmark()
                return
            if key == "[":
                await self._nav_back_forward("back")
                return
            if key == "]":
                await self._nav_back_forward("forward")
                return
            if key == "n":
                if self.cdp and self._last_find_query:
                    await self._find_in_page(self._last_find_query)
                elif not self._last_find_query:
                    self.status_msg = "find: no previous search"
                    self._refresh_status()
                return
            if key == "j":
                await self._scroll("down")
                return
            if key == "k":
                await self._scroll("up")
                return
            if key == "b":
                await self._scroll("pageup")
                return
            if key == " ":
                await self._scroll("pagedown")
                return
            if key == "g":
                await self._scroll("top")
                return
            if key == "G":
                await self._scroll("bottom")
                return
        if not self.cdp:
            return
        # Ctrl keys (but not Enter/Tab/Backspace/Newline which are SPECIAL_KEYS)
        if len(key) == 1 and 1 <= ord(key) <= 26 and key not in SPECIAL_KEYS:
            ch = chr(ord("a") + ord(key) - 1)
            if ch == "y":  # Ctrl-Y: detect yt-dlp-downloadable videos
                found = await self.detect_videos()
                self.status_msg = f"Videos: {len(found)} (saved /tmp/tchrome-videos.txt)"
                try:
                    with open("/tmp/tchrome-videos.txt", "w", encoding="utf-8") as f:
                        f.write("\n".join(found))
                except Exception:
                    pass
                self._draw_status(bytearray())  # will be written below; handled by redraw
                # force redraw of status by writing directly
                out = bytearray()
                self._draw_status(out)
                self._out_write(bytes(out))
                return
            if ch == "b" and not await self._is_editing_text():
                items = await self._get_bookmark_items()
                self._menu = {"mode": "history", "title": "Bookmarks", "selected": 0, "items": items, "input": ""}
                self._draw_menu()
                return
            await self.send("Input.dispatchKeyEvent", {
                "type": "keyDown", "key": ch, "code": f"Key{ch.upper()}",
                "modifiers": 2,  # ctrl
                "windowsVirtualKeyCode": ord(ch.upper()),
                "nativeVirtualKeyCode": ord(ch.upper()),
            })
            await self.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": ch, "code": f"Key{ch.upper()}",
                "modifiers": 2,
                "windowsVirtualKeyCode": ord(ch.upper()),
                "nativeVirtualKeyCode": ord(ch.upper()),
            })
            return

        if key in SPECIAL_KEYS:
            k, text, code = SPECIAL_KEYS[key]
            vk = {"Enter": 13, "Backspace": 8, "Tab": 9, "ArrowUp": 38, "ArrowDown": 40,
                  "ArrowLeft": 37, "ArrowRight": 39, "Home": 36, "End": 35,
                  "PageUp": 33, "PageDown": 34, "Delete": 46, "Insert": 45}.get(k, 0)
            params = {"type": "keyDown", "key": k, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
            if text:
                params["text"] = text
            await self.send("Input.dispatchKeyEvent", params)
            await self.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
            })
            return

        # Printable / UTF-8 text
        if key == "\x1b":
            await self.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            await self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
            return

        for ch in key:
            await self.send("Input.dispatchKeyEvent", {
                "type": "keyDown", "key": ch, "text": ch,
            })
            await self.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": ch,
            })

    async def _input_loop(self) -> None:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[bytes] = asyncio.Queue()
        use_reader = not getattr(self, "_gui_thread_mode", False)

        def on_readable():
            try:
                data = os.read(self.term.fd, 4096)
            except Exception:
                data = b""
            if data:
                q.put_nowait(data)

        if use_reader:
            loop.add_reader(self.term.fd, on_readable)
        buf = b""
        try:
            while self.running:
                try:
                    if use_reader:
                        chunk = await asyncio.wait_for(q.get(), timeout=0.2)
                    else:
                        chunk = await loop.run_in_executor(None, lambda: self._in_q.get(timeout=0.2))
                except asyncio.TimeoutError:
                    continue
                except Exception:
                    continue
                if not chunk:
                    if not use_reader:
                        # timeout placeholder shouldn't happen; keep going
                        continue
                    continue
                if chunk == b"__TCHROME_QUIT__":
                    self._request_quit()
                    break
                buf += chunk
                while buf:
                    # SGR mouse: ESC [ < ... M/m
                    if buf.startswith(b"\x1b[<"):
                        # find final M or m
                        j = 3
                        while j < len(buf) and buf[j:j+1] not in b"Mm":
                            if not (buf[j:j+1].isdigit() or buf[j:j+1] == b";"):
                                break
                            j += 1
                        if j < len(buf) and buf[j:j+1] in b"Mm":
                            seq = buf[: j + 1].decode("ascii", "replace")
                            buf = buf[j + 1:]
                            m = decode_sgr_mouse(seq)
                            if m:
                                try:
                                    await self._handle_mouse(m)
                                except Exception as e:
                                    tlog(f"mouse err: {e}")
                                    if "CDP not connected" in str(e) or "not attached" in str(e).lower():
                                        self.status_msg = "CDP: disconnected"
                                        self._refresh_status()
                                    else:
                                        pass
                            continue
                        elif j >= len(buf):
                            break  # incomplete
                        else:
                            buf = buf[1:]
                            continue
                    # CSI sequences
                    if buf.startswith(b"\x1b["):
                        # consume until alpha or ~
                        j = 2
                        while j < len(buf) and not (65 <= buf[j] <= 126):
                            j += 1
                        if j >= len(buf):
                            break
                        seq = buf[: j + 1].decode("ascii", "replace")
                        buf = buf[j + 1:]
                        m = re.match(r"^\x1b\[4;(\d+);(\d+)t$", seq)
                        if m:
                            self.term.set_reported_pixel_size(int(m.group(2)), int(m.group(1)))
                            self.term.refresh_size()
                            tlog(f"csi14t {m.group(2)}x{m.group(1)}")
                            continue
                        m = re.match(r"^\x1b\[\?([0-9;]+)c$", seq)
                        if m:
                            attrs = {int(x) for x in m.group(1).split(";") if x.isdigit()}
                            self.term.set_sixel_supported(4 in attrs)
                            tlog(f"da1 {sorted(attrs)} sixel={4 in attrs}")
                            continue
                        if seq in SPECIAL_KEYS:
                            try:
                                await self._handle_key(seq)
                            except Exception as e:
                                tlog(f"key err: {e}")
                                if "CDP not connected" in str(e) or "not attached" in str(e).lower():
                                    self.status_msg = "CDP: disconnected"
                                    self._refresh_status()
                        continue
                    # SS3
                    if buf.startswith(b"\x1bO") and len(buf) >= 3:
                        seq = buf[:3].decode("ascii", "replace")
                        buf = buf[3:]
                        try:
                            await self._handle_key(seq)
                        except Exception as e:
                            tlog(f"key err: {e}")
                            if "CDP not connected" in str(e) or "not attached" in str(e).lower():
                                self.status_msg = "CDP: disconnected"
                                self._refresh_status()
                        continue
                    if buf.startswith(b"\x1b"):
                        # bare escape or unknown - wait briefly for more
                        if len(buf) == 1:
                            # maybe just ESC key; wait a bit
                            try:
                                more = await asyncio.wait_for(q.get(), timeout=0.05)
                                buf += more
                                continue
                            except asyncio.TimeoutError:
                                buf = buf[1:]
                                try:
                                    await self._handle_key("\x1b")
                                except Exception as e:
                                    tlog(f"key err: {e}")
                                continue
                        else:
                            # unknown escape, drop ESC
                            buf = buf[1:]
                            try:
                                await self._handle_key("\x1b")
                            except Exception as e:
                                tlog(f"key err: {e}")
                            continue
                    # UTF-8 decode one char
                    b0 = buf[0:1]
                    try:
                        ch = b0.decode("utf-8")
                        buf = buf[1:]
                    except Exception:
                        # try multi-byte
                        try:
                            ch = buf[:2].decode("utf-8")
                            buf = buf[2:]
                        except Exception:
                            try:
                                ch = buf[:3].decode("utf-8")
                                buf = buf[3:]
                            except Exception:
                                try:
                                    ch = buf[:4].decode("utf-8")
                                    buf = buf[4:]
                                except Exception:
                                    buf = buf[1:]
                                    continue
                    try:
                        await self._handle_key(ch)
                    except Exception as e:
                        tlog(f"key err: {e}")
                        if "CDP not connected" in str(e) or "not attached" in str(e).lower():
                            self.status_msg = "CDP: disconnected"
                            self._refresh_status()
        finally:
            loop.remove_reader(self.term.fd)

    async def _apply_layout_change(self, force: bool = False) -> bool:
        old = (self.img_w, self.img_h)
        self.compute_layout()
        if not force and (self.img_w, self.img_h) == old:
            return False
        tlog(f"layout apply {old[0]}x{old[1]} -> {self.img_w}x{self.img_h} force={force}")
        self._last_frame_hash = None
        self.term.clear()
        if self.cdp:
            try:
                await self.send("Emulation.setDeviceMetricsOverride", {
                    "width": self.viewport_w,
                    "height": self.viewport_h,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                    "screenWidth": self.viewport_w,
                    "screenHeight": self.viewport_h,
                })
                if self._screencast:
                    try:
                        await self.send("Page.stopScreencast")
                    except Exception:
                        pass
                    try:
                        await self.send("Page.startScreencast", {
                            "format": "jpeg",
                            "quality": self.args.quality,
                            "maxWidth": self.viewport_w,
                            "maxHeight": self.viewport_h,
                            "everyNthFrame": 1,
                        })
                    except Exception:
                        pass
            except Exception:
                pass
        if self.status_rows > 0:
            out = bytearray()
            self._draw_status(out)
            self._out_write(bytes(out))
        if self._menu:
            self._menu.pop("rect", None)
            self._draw_menu()
        return True

    async def _resize_loop(self) -> None:
        sig_q: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGWINCH, lambda: sig_q.put_nowait(True))
        except Exception:
            pass
        last_layout = (self.img_w, self.img_h)
        first = True
        while self.running:
            if first:
                first = False
            else:
                try:
                    await asyncio.wait_for(sig_q.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
            if not self.running:
                break
            self.term.refresh_size()
            self.term.request_pixel_size()
            self.compute_layout()
            cur_layout = (self.img_w, self.img_h)
            if cur_layout == last_layout:
                continue
            last_layout = cur_layout
            await self._apply_layout_change(force=True)

    async def _force_redraw(self) -> None:
        """Capture a fresh screenshot and draw it when frames were dropped."""
        if not self.cdp or self.frame_lock.locked():
            self._pending_redraw = True
            return
        try:
            self._last_frame_hash = None
            r = await self.send("Page.captureScreenshot", {
                "format": "jpeg",
                "quality": self.args.quality,
            }, timeout=10)
            data = r.get("data")
            if data:
                await self._handle_frame(data, force=True)
                tlog("forced redraw after dropped frames")
        except Exception as e:
            tlog(f"force redraw failed: {e}")

    async def _status_tick_loop(self) -> None:
        while self.running:
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass
            if not self.running:
                break
            # If frames were dropped and the stream went quiet, force a redraw.
            if self._pending_redraw and (time.monotonic() - self._last_frame_draw) > 0.5:
                self._pending_redraw = False
                asyncio.create_task(self._force_redraw())
            if self.status_rows > 0 and not self._menu:
                try:
                    self._refresh_status()
                except Exception:
                    pass

    async def _video_detect_loop(self) -> None:
        try:
            await asyncio.wait_for(self._shutdown.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        while self.running:
            try:
                await self.detect_videos()
                if self.status_rows > 0:
                    out = bytearray()
                    self._draw_status(out)
                    self._out_write(bytes(out))
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    async def _export_cookies_file(self, urls: list[str]) -> Optional[str]:
        if not self.cdp:
            return None
        try:
            r = await self.send("Network.getCookies", {"urls": [u for u in urls if u]})
            cookies = r.get("cookies", [])
            if not cookies:
                return None
            cookie_dir = tempfile.gettempdir()
            snap_common = os.path.expanduser("~/snap/yt-dlp/common")
            if os.path.isdir(snap_common):
                cookie_dir = snap_common
            fd, path = tempfile.mkstemp(prefix="tchrome-cookies-", suffix=".txt", dir=cookie_dir)
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("# Netscape HTTP Cookie File\n")
                for c in cookies:
                    domain = c.get("domain", "")
                    if not domain:
                        continue
                    flag = "TRUE" if domain.startswith(".") else "FALSE"
                    cpath = c.get("path", "/") or "/"
                    secure = "TRUE" if c.get("secure") else "FALSE"
                    expires = c.get("expires")
                    try:
                        exp = str(int(expires)) if expires else "0"
                    except Exception:
                        exp = "0"
                    name = c.get("name", "")
                    value = c.get("value", "")
                    if not name:
                        continue
                    f.write(f"{domain}\t{flag}\t{cpath}\t{secure}\t{exp}\t{name}\t{value}\n")
            return path
        except Exception:
            return None

    def _download_record(self, ok: bool, url: str, path: str = "", detail: str = "") -> None:
        """Log a download result: successes to downloads.log, failures to failed.log."""
        name = "downloads.log" if ok else "failed.log"
        try:
            with open(profile_path(name), "a", encoding="utf-8") as f:
                f.write(
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{'ok' if ok else 'failed'}\t{url}\t{path}\t{detail}\n"
                )
        except Exception:
            pass

    def _find_previous_download(self, url: str) -> Optional[str]:
        """Return a logged path if url was already downloaded successfully."""
        if not url:
            return None
        try:
            with open(profile_path("downloads.log"), "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) >= 4 and parts[2] == url:
                        path = parts[3]
                        if not path or os.path.exists(path):
                            return path or "(logged)"
        except Exception:
            pass
        return None

    async def _download_largest_image(self, page_url: str) -> None:
        import urllib.parse, urllib.request
        if not self.cdp:
            self.status_msg = "DL image: no page"
            self._refresh_status()
            return
        js = r"""
(() => {
  const imgs = Array.from(document.images || []);
  const items = imgs.map(img => {
    const src = img.currentSrc || img.src || '';
    const w = img.naturalWidth || img.width || 0;
    const h = img.naturalHeight || img.height || 0;
    return {src, w, h, area: w*h};
  }).filter(x => x.src && x.area > 0 && !x.src.startsWith('data:'));
  items.sort((a,b) => b.area - a.area);
  return items.slice(0, 5);
})()
"""
        try:
            r = await self.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
            items = r.get("result", {}).get("value") or []
        except Exception as e:
            self.status_msg = f"DL image: err {e}"
            self._refresh_status()
            return
        if not items:
            self.status_msg = "DL image: no images found"
            self._refresh_status()
            return
        best = items[0]
        src = str(best.get("src") or "")
        if not src:
            self.status_msg = "DL image: no images found"
            self._refresh_status()
            return
        # resolve relative URLs
        try:
            src = urllib.parse.urljoin(page_url or self.url, src)
        except Exception:
            pass
        prev = self._find_previous_download(src)
        if prev:
            self.status_msg = "DL image: already downloaded"
            self._refresh_status()
            tlog(f"image download skipped (already downloaded): {src} -> {prev}")
            return
        os.makedirs("downloads", exist_ok=True)
        page_title = ""
        try:
            rr = await self.send("Runtime.evaluate", {"expression": "document.title || ''", "returnByValue": True})
            page_title = str(rr.get("result", {}).get("value") or "").strip()
        except Exception:
            page_title = ""
        safe_title = re.sub(r'[\\/:*?"<>|]+', "_", page_title).strip(" ._")
        if len(safe_title) > 180:
            safe_title = safe_title[:180].rstrip(" ._")
        # filename from URL
        name = os.path.basename(urllib.parse.urlsplit(src).path) or "image"
        name = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(" ._") or "image"
        if safe_title:
            root, ext = os.path.splitext(name)
            if not ext:
                ext = ".img"
            name = f"{safe_title} - {root}{ext}"
        out_path = os.path.join("downloads", name)
        self.status_msg = "DL image: downloading..."
        self._refresh_status()
        tlog(f"image download: {src} -> {out_path}")
        def _do():
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            with open(out_path, "wb") as f:
                f.write(data)
            return len(data)
        try:
            n = await asyncio.to_thread(_do)
            self._download_record(True, src, os.path.abspath(out_path), f"{n} bytes")
            self.status_msg = f"DL image: done ({n//1024} KB)"
            self._refresh_status()
        except Exception as e:
            tlog(f"image download failed: {e}")
            self._download_record(False, src, os.path.abspath(out_path), str(e))
            self.status_msg = f"DL image: failed ({e})"
            self._refresh_status()

    async def save_page_monolith(self) -> None:
        """Save current page as a single HTML file using monolith + exported cookies."""
        if not self.cdp:
            self.status_msg = "Save page: no page"
            self._refresh_status()
            return
        monolith = shutil.which("monolith")
        if not monolith:
            self.status_msg = "Save page: monolith not installed"
            self._refresh_status()
            return
        os.makedirs("downloads", exist_ok=True)
        page_url = (self.url or "").strip()
        if not page_url:
            self.status_msg = "Save page: no URL"
            self._refresh_status()
            return
        self.status_msg = "Save page: exporting cookies..."
        self._refresh_status()
        cookies_path = await self._export_cookies_file([page_url])
        try:
            page_title = ""
            try:
                r = await self.send("Runtime.evaluate", {"expression": "document.title || ''", "returnByValue": True})
                page_title = str(r.get("result", {}).get("value") or "").strip()
            except Exception:
                page_title = ""
            safe_title = re.sub(r'[\\/:*?"<>|]+', "_", page_title).strip(" ._")
            if len(safe_title) > 180:
                safe_title = safe_title[:180].rstrip(" ._")
            if not safe_title:
                safe_title = "page"
            out_path = os.path.join("downloads", safe_title + ".html")
            base = out_path
            i = 1
            while os.path.exists(out_path):
                out_path = os.path.join("downloads", f"{safe_title}-{i}.html")
                i += 1
            cmd = [monolith]
            if cookies_path:
                cmd += ["-C", cookies_path]
            cmd += [page_url, "-o", out_path]
            tlog(f"save page: {' '.join(cmd)}")
            self.status_msg = "Save page: saving..."
            self._refresh_status()
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            out, _ = await proc.communicate()
            log_text = (out or b"").decode("utf-8", "replace")[-4000:]
            try:
                with open(profile_path("tchrome.log"), "a", encoding="utf-8") as lf:
                    lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} monolith rc={proc.returncode} url={page_url}\n")
                    if log_text.strip():
                        for line in log_text.splitlines()[-40:]:
                            lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} monolith> {line}\n")
            except Exception:
                pass
            if proc.returncode == 0:
                self.status_msg = f"Save page: done ({os.path.basename(out_path)})"
            else:
                self.status_msg = f"Save page: failed ({proc.returncode})"
            self._refresh_status()
        finally:
            if cookies_path:
                try:
                    os.unlink(cookies_path)
                except Exception:
                    pass

    async def download_video(self, url: Optional[str] = None) -> None:
        """Download video with yt-dlp into ./downloads."""
        prefer_any = False
        if self._download_task and not self._download_task.done():
            prefer_any = True
            tlog("download requested while running: cancelling previous and restarting")
            self.status_msg = "DL videos: restarting..."
            self._refresh_status()
            task = self._download_task
            proc = self._download_proc
            task.cancel()
            if proc and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            self._download_task = None
            self._download_proc = None
        ytdlp = shutil.which("yt-dlp") or shutil.which("youtube-dl")
        if not ytdlp:
            self.status_msg = "DL videos: not installed"
            self._refresh_status()
            tlog("download failed: DL tool not installed")
            return
        os.makedirs("downloads", exist_ok=True)
        tlog(f"download requested: explicit={url} candidates={len(self.video_urls)} page={self.url}")

        async def _run(prefer_any: bool = False):
            page_url = self.url
            candidates = [url] if url else (self.video_urls[:] or [])
            candidates = [c for c in candidates if c]
            if not candidates:
                # If page looks like a video page, try yt-dlp on it; otherwise download largest image.
                page = (self.url or "").strip()
                video_page = False
                try:
                    pats = [r"youtube\.com/watch", r"youtu\.be/", r"youtube\.com/shorts/",
                            r"youtube\.com/embed/", r"vimeo\.com/", r"dailymotion\.com/",
                            r"twitch\.tv/videos/", r"twitch\.tv/.+/clip/", r"twitter\.com/.+/status/",
                            r"x\.com/.+/status/", r"soundcloud\.com/", r"tiktok\.com/"]
                    lp = page.lower()
                    video_page = any(re.search(p, lp) for p in pats)
                except Exception:
                    video_page = False
                if video_page:
                    candidates = [page]
                else:
                    await self._download_largest_image(page_url=page_url)
                    _cleanup_cookies()
                    return
            cookies_path = await self._export_cookies_file([*candidates, page_url, self.url])
            def _cleanup_cookies():
                if cookies_path:
                    try:
                        os.unlink(cookies_path)
                    except Exception:
                        pass
            try:
                target = candidates[0]
                tlog(f"download target selected: {target} cookies={'yes' if cookies_path else 'no'} prefer_any={prefer_any}")
                prev = self._find_previous_download(target)
                if prev:
                    self.status_msg = "DL videos: already downloaded"
                    self._refresh_status()
                    tlog(f"download skipped (already downloaded): {target} -> {prev}")
                    _cleanup_cookies()
                    return

                if self.url != page_url:
                    self.status_msg = "DL videos: cancelled (page navigated)"
                    self._refresh_status()
                    _cleanup_cookies()
                    return
                self.status_msg = "DL videos: starting..."
                self._refresh_status()
                cookie_args = ["--cookies", cookies_path] if cookies_path else []
                page_title = ""
                try:
                    r = await self.send("Runtime.evaluate", {"expression": "document.title || ''", "returnByValue": True})
                    page_title = str(r.get("result", {}).get("value") or "").strip()
                except Exception:
                    page_title = ""
                safe_title = re.sub(r'[\\/:*?"<>|]+', "_", page_title).strip(" ._")
                if len(safe_title) > 180:
                    safe_title = safe_title[:180].rstrip(" ._")
                outtmpl = f"downloads/{safe_title}.%(ext)s" if safe_title else "downloads/%(title)s [%(id)s].%(ext)s"

                if prefer_any:
                    cmds = [
                        [ytdlp, *cookie_args, "-f", "bestvideo*+bestaudio/best/bv*+ba/b",
                         "-o", outtmpl,
                         "--newline", "--no-playlist", "--continue", target],
                    ]
                else:
                    cmds = [
                        [ytdlp, *cookie_args, "-S", "res:720", "-f", "bestvideo*+bestaudio/best",
                         "-o", outtmpl,
                         "--newline", "--no-playlist", "--continue", target],
                        [ytdlp, *cookie_args, "-f", "bestvideo*+bestaudio/best/bv*+ba/b",
                         "-o", outtmpl,
                         "--newline", "--no-playlist", "--continue", target],
                    ]
                err = "failed"
                for cmd in cmds:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                    )
                    self._download_proc = proc
                    assert proc.stdout
                    output_lines = []
                    while True:
                        if self.url != page_url:
                            proc.terminate()
                            try:
                                await proc.wait()
                            except Exception:
                                pass
                            try:
                                with open(profile_path("yt-dlp.log"), "a", encoding="utf-8") as lf:
                                    lf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} cancelled ===\n")
                                    lf.write(f"URL: {target}\nCommand: {' '.join(cmd)}\n")
                            except Exception:
                                pass
                            self.status_msg = "DL videos: cancelled (page navigated)"
                            self._refresh_status()
                            _cleanup_cookies()
                            return
                        line = await proc.stdout.readline()
                        if not line:
                            break
                        s = line.decode("utf-8", "replace").rstrip()
                        output_lines.append(s)
                        m = re.search(r"(\d+(?:\.\d+)?)%", s)
                        if m and "download" in s.lower():
                            self.status_msg = f"DL videos: {m.group(1)}%"
                            self._refresh_status()
                    rc = await proc.wait()
                    if self._download_proc is proc:
                        self._download_proc = None
                    log_text = "\n".join(output_lines[-200:])
                    try:
                        with open(profile_path("yt-dlp.log"), "a", encoding="utf-8") as lf:
                            status = "ok" if rc == 0 else f"rc={rc}"
                            lf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {status} ===\n")
                            lf.write(f"URL: {target}\n")
                            lf.write("Command: " + " ".join(cmd) + "\n")
                            lf.write(log_text + "\n")
                    except Exception:
                        pass
                    try:
                        with open(profile_path("tchrome.log"), "a", encoding="utf-8") as lf:
                            status = "ok" if rc == 0 else f"rc={rc}"
                            lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} yt-dlp {status} url={target}\n")
                            lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} yt-dlp cmd: {' '.join(cmd)}\n")
                            for ol in output_lines[-200:]:
                                lf.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} yt-dlp> {ol}\n")
                    except Exception:
                        pass
                    if rc == 0:
                        # Convert downloaded GIF to MP4 (FILE.gif.mp4)
                        downloaded = None
                        try:
                            for ol in reversed(output_lines):
                                m2 = re.search(r'Destination:\s+(.+)$', ol)
                                if m2:
                                    downloaded = m2.group(1).strip(); break
                                m2 = re.search(r'Merger.*?"(.+)"', ol)
                                if m2:
                                    downloaded = m2.group(1).strip(); break
                                m2 = re.search(r'\[download\]\s+(.+?)\s+has already been downloaded', ol)
                                if m2:
                                    downloaded = m2.group(1).strip(); break
                                m2 = re.search(r'Already downloaded\s+(.+)$', ol)
                                if m2:
                                    downloaded = m2.group(1).strip(); break
                            if downloaded and downloaded.lower().endswith('.gif') and os.path.exists(downloaded):
                                mp4 = downloaded + '.mp4'
                                ff = shutil.which('ffmpeg')
                                if ff:
                                    self.status_msg = "DL videos: converting gif..."
                                    self._refresh_status()
                                    p = await asyncio.create_subprocess_exec(
                                        ff, '-y', '-i', downloaded,
                                        '-movflags', 'faststart', '-pix_fmt', 'yuv420p',
                                        '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2',
                                        mp4,
                                        stdout=asyncio.subprocess.DEVNULL,
                                        stderr=asyncio.subprocess.DEVNULL,
                                    )
                                    await p.wait()
                                    if p.returncode == 0:
                                        try:
                                            os.unlink(downloaded)
                                            tlog(f"gif converted: {downloaded} -> {mp4} (deleted gif)")
                                        except Exception as _de:
                                            tlog(f"gif converted but delete failed: {downloaded} err={_de}")
                                        downloaded = mp4
                                    else:
                                        tlog(f"gif convert failed rc={p.returncode}: {downloaded}")
                                else:
                                    tlog("gif convert skipped: ffmpeg not found")
                        except Exception as _e:
                            tlog(f"gif convert err: {_e}")
                        self._download_record(True, target, os.path.abspath(downloaded) if downloaded else "", "yt-dlp")
                        self.status_msg = "DL videos: done"
                        self._refresh_status()
                        _cleanup_cookies()
                        return
                    err = f"failed ({rc})"
                    if not prefer_any and cmd is cmds[0]:
                        self.status_msg = "DL videos: 720p unavailable, trying any size..."
                        self._refresh_status()
                self._download_record(False, target, "", err)
                self.status_msg = f"DL videos: {err}"
                self._refresh_status()
                _cleanup_cookies()
            except asyncio.CancelledError:
                proc = self._download_proc
                self._download_proc = None
                if proc and proc.returncode is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                _cleanup_cookies()
                self.status_msg = "DL videos: cancelled"
                self._refresh_status()
                raise
            except Exception as e:
                self.status_msg = f"DL videos: error {e}"
                self._refresh_status()
                _cleanup_cookies()

        self._download_task = asyncio.create_task(_run(prefer_any))

    def _refresh_status(self) -> None:
        if self.status_rows > 0:
            out = bytearray()
            self._draw_status(out)
            try:
                self._out_write(bytes(out))
            except Exception:
                pass

    async def run(self) -> None:
        tlog(f"run start url={self.args.url}")
        self._shutdown = asyncio.Event()
        self._ensure_tabs()
        enc = getattr(self.args, "sixel_encoder", "auto")
        has_libsixel = libsixel_available()
        has_img2sixel = shutil.which("img2sixel") is not None
        if enc == "libsixel" and not has_libsixel:
            raise RuntimeError(
                "libsixel library not found but --sixel-encoder=libsixel was requested.\n"
                "Install libsixel runtime (e.g. libsixel1/libsixel) or use --sixel-encoder=img2sixel."
            )
        if enc == "img2sixel" and not has_img2sixel:
            raise RuntimeError(
                "img2sixel not found but --sixel-encoder=img2sixel was requested.\n"
                "Install libsixel-bin or use --sixel-encoder=libsixel."
            )
        if enc == "auto" and not has_libsixel and not has_img2sixel:
            raise RuntimeError(
                "No SIXEL encoder found. Install libsixel (runtime) and/or img2sixel (libsixel-bin).\n"
                "Examples:\n"
                "  Debian/Ubuntu: sudo apt-get install -y libsixel-bin\n"
                "  Fedora:        sudo dnf install -y libsixel\n"
                "  Arch:          sudo pacman -S libsixel\n"
                "  macOS:         brew install libsixel"
            )
        warnings = []
        ytdlp_bin = shutil.which("yt-dlp") or shutil.which("youtube-dl")
        if not ytdlp_bin:
            warnings.append("yt-dlp not found; video downloads disabled. Install: https://github.com/yt-dlp/yt-dlp#installation")
        else:
            try:
                r = subprocess.run([ytdlp_bin, "--version"], capture_output=True, text=True, timeout=5)
                ver = r.stdout.strip().splitlines()[0].strip() if r.stdout else ""
                m = re.match(r"^(\d{4})\.(\d{2})\.(\d{2})", ver)
                if m:
                    from datetime import date
                    vdate = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    age = (date.today() - vdate).days
                    if age > 90:
                        warnings.append(f"yt-dlp is out of date ({ver}, {age} days old). Update: {ytdlp_bin} -U")
            except Exception:
                pass
        if not shutil.which("deno"):
            warnings.append("deno not found; YouTube downloads may fail (403/JS runtime). Install: https://deno.land/#installation")
        for w in warnings:
            tlog(f"warning: {w}")
            if not getattr(self, "_gui_thread_mode", False):
                sys.stderr.write(f"Warning: {w}\n")
        if warnings and not getattr(self, "_gui_thread_mode", False):
            sys.stderr.flush()
            time.sleep(1.5)
        if warnings and getattr(self, "_gui_thread_mode", False):
            # show first warning in status; don't delay startup
            self.status_msg = warnings[0][:120]
        if not getattr(self, "_gui_thread_mode", False):
            self.term.enter()
        input_task = asyncio.create_task(self._input_loop())
        run_error: Optional[BaseException] = None
        try:
            # Draw initial GUI before slow browser startup.
            self.status_msg = "starting..."
            if self.status_rows > 0:
                out = bytearray()
                self._draw_status(out)
                self._out_write(bytes(out))
            for _ in range(10):
                if self.term._sixel_supported is not None:
                    break
                await asyncio.sleep(0.05)
            if self.term._sixel_supported is False:
                self._exit_message = (
                    "This terminal does not appear to support SIXEL graphics. "
                    "tchrome requires a SIXEL-capable terminal (e.g. xterm -ti vt340, mlterm, foot, contour, WezTerm with SIXEL enabled).\n"
                )
                return
            self.status_msg = "starting chrome..."
            if self.status_rows > 0:
                out = bytearray()
                self._draw_status(out)
                self._out_write(bytes(out))
            await self.setup_browser()
            self._startup_animation_active = False
            await asyncio.sleep(0.2)
            await self._apply_layout_change()
            async def _late_apply():
                for _ in range(5):
                    await asyncio.sleep(1.0)
                    if self.running:
                        await self._apply_layout_change()
            asyncio.create_task(_late_apply())
            await asyncio.gather(input_task, self._resize_loop(), self._video_detect_loop(), self._scroll_save_loop(), self._status_tick_loop())
        except BaseException as e:
            run_error = e
        finally:
            if not input_task.done():
                input_task.cancel()
            try:
                self._save_state()
            except Exception:
                pass
            if not getattr(self, "_gui_thread_mode", False):
                try:
                    self.term.leave()
                except Exception:
                    pass
                if self._exit_message:
                    try:
                        sys.stderr.write(self._exit_message)
                        sys.stderr.flush()
                    except Exception:
                        pass
                if run_error is not None:
                    try:
                        traceback.print_exception(type(run_error), run_error, run_error.__traceback__)
                        sys.stderr.flush()
                    except Exception:
                        pass
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                except Exception:
                    pass

            # Cleanup browser resources. Keep Chrome alive briefly for fast restart.
            ws_url = getattr(self, "_browser_ws_url", None)
            pid = getattr(self, "_browser_pid", None) or (self.chrome_proc.pid if self.chrome_proc else None)
            keep_alive = bool(ws_url and pid)
            if keep_alive:
                try:
                    await asyncio.wait_for(self._idle_browser_for_reuse(), timeout=5)
                except Exception:
                    pass
            try:
                if self.cdp:
                    try:
                        await asyncio.wait_for(self.cdp.close(), timeout=0.5)
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                if keep_alive:
                    try:
                        self._save_browser_session(ws_url, pid)
                        self._touch_browser_session()
                    except Exception:
                        pass
                    self._spawn_browser_reaper(int(pid), str(ws_url), self._browser_session_path(), delay=30)
                else:
                    if self.chrome_proc:
                        self.chrome_proc.terminate()
                        try:
                            self.chrome_proc.wait(timeout=0.2)
                        except Exception:
                            try:
                                self.chrome_proc.kill()
                            except Exception:
                                pass
            except Exception:
                try:
                    if self.chrome_proc and not keep_alive:
                        self.chrome_proc.terminate()
                except Exception:
                    pass

            if getattr(self, "_gui_thread_mode", False):
                # Signal GUI thread to exit.
                try:
                    self._out_q.put_nowait(None)
                except Exception:
                    pass
            # cleanup tmpdir
            # Profile persisted in configured profile directory
        if run_error is not None and not getattr(self, "_gui_thread_mode", False):
            raise run_error
        if run_error is not None:
            # store for main thread
            self._worker_error = run_error


def parse_cell_size(s: str) -> tuple[int, int]:
    if "," in s:
        a, b = s.split(",", 1)
    elif "x" in s:
        a, b = s.split("x", 1)
    else:
        raise argparse.ArgumentTypeError("cell size must be W,H")
    return int(a), int(b)


def _render_startup_clock_frame(term: Terminal, progress: float, date_text: str, status_msg: str = "starting chrome...", flicker_phase: int = 0) -> bytes:
    import math
    from PIL import ImageDraw, ImageFont
    ts = term.size
    w = max(200, ts.pixel_w)
    h = max(120, ts.pixel_h - (ts.cell_h * 1))
    img = Image.new("RGB", (w, h), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    green = (120, 255, 140)
    dim = (40, 120, 55)
    amber = (255, 190, 90)

    cx = w // 2
    cy = int(h * 0.32)
    r = max(34, int(min(w, h) * 0.20))

    # Outer circle
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=green, width=3)
    draw.ellipse((cx - r + 6, cy - r + 6, cx + r - 6, cy + r - 6), outline=dim, width=1)

    # Ticks
    for i in range(60):
        ang = math.radians(i * 6 - 90)
        inner = r - (10 if i % 5 == 0 else 5)
        outer = r - 3
        x1 = cx + inner * math.cos(ang)
        y1 = cy + inner * math.sin(ang)
        x2 = cx + outer * math.cos(ang)
        y2 = cy + outer * math.sin(ang)
        draw.line((x1, y1, x2, y2), fill=green if i % 5 == 0 else dim, width=2 if i % 5 == 0 else 1)

    # Hands moving backward (counterclockwise as progress increases)
    t = max(0.0, min(1.0, progress))
    sec_ang = math.radians(-90 - t * 360.0 * 2.0)
    min_ang = math.radians(-90 - t * 360.0 * 0.35)
    hour_ang = math.radians(-90 - t * 360.0 * 0.08)

    def hand(ang, length, width, color):
        x2 = cx + length * math.cos(ang)
        y2 = cy + length * math.sin(ang)
        draw.line((cx, cy, x2, y2), fill=color, width=width)

    hand(hour_ang, r * 0.50, 5, green)
    hand(min_ang, r * 0.72, 3, green)
    hand(sec_ang, r * 0.86, 2, amber)
    draw.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=green, outline=green)

    # Date / labels
    font_big = None
    font_small = None
    try:
        font_big = ImageFont.load_default(size=max(18, int(r * 0.22)))
    except Exception:
        try:
            font_big = ImageFont.load_default()
        except Exception:
            font_big = None
    try:
        font_small = ImageFont.load_default(size=max(14, int(r * 0.14)))
    except Exception:
        try:
            font_small = ImageFont.load_default()
        except Exception:
            font_small = None
    label = "SEARCHING FOR ARPANET TERMINAL ENTRYPOINT / TIME"
    label_color = dim
    if status_msg and "entrypoint found" in status_msg.lower():
        label = "ENTRYPOINT FOUND... CONNECTING"
        label_color = green
    lines = [(date_text, green, font_big), (label, label_color, font_small)]
    y = cy + r + 20
    for line, color, font in lines:
        try:
            bbox = draw.textbbox((0, 0), line, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
        except Exception:
            tw = len(line) * 8
            th = 12
        draw.text((cx - tw / 2, y), line, fill=color, font=font)
        y += th + 10

    # Prepare ASCII art brand (draw after flicker so colors stay true)
    art = [
        r"  _       _                                ",
        r" | |_  ___| |__  _ __ ___  _ __ ___   ___  ",
        r" | __|/ __| '_ \| '__/ _ \| '_ ` _ \ / _ \ ",
        r" | |_ | (__| | | | | | (_) | | | | | |  __/ ",
        r"  \__|\___|_| |_|_|  \___/|_| |_| |_|\___| ",
    ]
    try:
        art_font = ImageFont.load_default(size=max(18, int(min(w, h) * 0.04)))
    except Exception:
        try:
            art_font = ImageFont.load_default()
        except Exception:
            art_font = None
    # split points (approx chars): tch | ro | me
    split1, split2 = 16, 28

    # Green tint base, then scanline flicker over whole image (keeps brand colors).
    try:
        img = apply_retro_mode(img, "green", 0, scan_thickness=2)
    except Exception:
        pass
    try:
        # redraw art after green tint so it keeps its colors
        draw = ImageDraw.Draw(img)
        art_y2 = y + 10
        for row in art:
            row = row.rstrip("\n")
            try:
                bbox = draw.textbbox((0, 0), "M", font=art_font)
                cw = max(1, (bbox[2] - bbox[0]))
                ch = max(1, (bbox[3] - bbox[1]))
            except Exception:
                cw, ch = 10, 18
            total_w = len(row) * cw
            x0 = cx - total_w / 2
            for i, ch_ in enumerate(row):
                if i < split1:
                    color = (0, 255, 0)
                elif i < split2:
                    color = (255, 255, 255)
                else:
                    color = (255, 255, 0)
                if ch_ != " ":
                    draw.text((x0 + i * cw, art_y2), ch_, fill=color, font=art_font)
            art_y2 += ch + 3
    except Exception:
        pass
    try:
        sw, sh = img.size
        dark = 60
        t = 2
        scan = Image.new("L", (1, sh))
        scan.putdata([255 if (((yy + flicker_phase) // t) % 2) == 0 else dark for yy in range(sh)])
        scan = scan.resize((sw, sh), Image.NEAREST)
        mask = Image.merge("RGB", (scan, scan, scan))
        img = ImageChops.multiply(img, mask)
    except Exception:
        pass

    out = bytearray()
    out += esc("[H")
    six = encode_sixel(img.tobytes(), img.size[0], img.size[1], colors=64, dither="none", method="auto")
    out += six

    # status row
    status_row = max(1, ts.rows)
    msg_full = f" tchrome | {status_msg} "
    msg_full = msg_full[:max(1, ts.cols - 1)].ljust(max(1, ts.cols - 1))
    out += esc(f"[{status_row};1H")
    out += esc("[0m")
    out += esc("[7m")
    out += msg_full.encode("utf-8", errors="replace")
    out += esc("[0m")
    return bytes(out)


def normalize_url(arg: str) -> str:
    # If it already looks like a URL with a scheme, leave it alone.
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", arg):
        return arg
    # Convenience: local file/directory paths -> file:// URL
    path = os.path.expanduser(arg)
    if os.path.exists(path):
        return "file://" + os.path.abspath(path)
    # Convenience: bare domains like "youtube.com" -> https://...
    # Heuristic: no spaces, looks like host[:port][/path], host has dot or is localhost.
    host_part = arg.split("/")[0].split(":")[0]
    if (
        " " not in arg
        and (("." in host_part and re.match(r"^[A-Za-z0-9.-]+$", host_part)) or host_part == "localhost")
        and not arg.startswith(".")
    ):
        # Avoid treating likely local filenames (e.g. foo.md) as domains when file doesn't exist
        ext = os.path.splitext(host_part)[1].lower()
        common_file_exts = {".md",".markdown",".txt",".py",".js",".ts",".json",".html",".htm",".css",".csv",".xml",".yml",".yaml",".toml",".ini",".log",".sh",".c",".h",".go",".rs",".java",".png",".jpg",".jpeg",".gif",".svg",".pdf"}
        if ext not in common_file_exts or "/" in arg or ":" in arg:
            return "https://" + arg
    return arg


def main() -> None:
    ap = argparse.ArgumentParser(description="Text-based Chromium browser using sixel graphics")
    ap.add_argument("url", nargs="?", default=None, help="URL or local file path to open (default: last visited page, or https://wikipedia.org)")
    ap.add_argument("--chrome", help="Path to Chromium/Chrome binary")
    ap.add_argument("--quality", type=int, default=70, help="JPEG screencast quality (1-100)")
    ap.add_argument("--cell-size", type=parse_cell_size, default=None, help="Override terminal cell size in pixels, e.g. 10,20")
    ap.add_argument("--no-status", action="store_true", help="Hide status bar")
    ap.add_argument("--debug-mouse", action="store_true", help="Log mouse mapping to stderr")
    ap.add_argument("--no-sandbox", action="store_true", help="Pass --no-sandbox to Chromium (needed in some containers)")
    ap.add_argument("--no-skip-unchanged", action="store_true", help="Do not skip unchanged frames (by default unchanged frames are skipped)")
    ap.add_argument("--sixel-colors", type=int, default=64, help="Sixel palette size passed to img2sixel -p (default: 64, use 256 for full palette)")
    ap.add_argument("--sixel-dither", default="none", help="img2sixel dithering: auto, none, fs, atkinson, etc. (default: none)")
    ap.add_argument("--sixel-encoder", choices=["auto", "libsixel", "img2sixel"], default="auto", help="Sixel encoder: auto (prefer libsixel if available), libsixel, or img2sixel (default: auto)")
    ap.add_argument("--hq", action="store_true", help="High quality: use full sixel palette and auto dithering (old behavior)")
    ap.add_argument("--max-kbps", type=float, default=0.0, help="Limit terminal output to N kB/s by dropping frames (default: 0 = uncapped; click the status metric to toggle)")
    ap.add_argument("--retro-green", action="store_true", help="Retro monochrome green display mode")
    ap.add_argument("--retro-amber", action="store_true", help="Retro monochrome amber display mode")
    ap.add_argument("--profile", default=None, help="Profile directory (default: ~/.tchrome; existing ./.tchrome overrides; '.' uses ./.tchrome)")
    args = ap.parse_args()
    if args.hq:
        args.sixel_colors = 256
        args.sixel_dither = "auto"
    args.skip_unchanged = not args.no_skip_unchanged
    if getattr(args, "retro_amber", False):
        args.retro_mode = "amber"
    elif getattr(args, "retro_green", False):
        args.retro_mode = "green"
    else:
        args.retro_mode = "none"

    # Resolve profile dir
    profile_arg = getattr(args, "profile", None)
    if profile_arg == ".":
        profile_dir = os.path.abspath(".tchrome")
    elif profile_arg:
        profile_dir = os.path.abspath(os.path.expanduser(profile_arg))
    else:
        local = os.path.abspath(".tchrome")
        if os.path.isdir(local):
            profile_dir = local
        else:
            profile_dir = os.path.expanduser("~/.tchrome")
    os.makedirs(profile_dir, exist_ok=True)
    args.profile_dir = profile_dir
    set_profile_dir(profile_dir)

    # Enable stack dumps on SIGUSR1 so a hung process can be debugged
    # without ptrace: kill -USR1 <pid> writes all thread stacks to the log.
    global _FAULTHANDLER_FILE
    try:
        import faulthandler
        _FAULTHANDLER_FILE = open(profile_path("tchrome-faulthandler.log"), "a", encoding="utf-8")
        faulthandler.register(signal.SIGUSR1, file=_FAULTHANDLER_FILE, all_threads=True)
        tlog("faulthandler enabled (SIGUSR1 dumps stacks)")
    except Exception:
        _FAULTHANDLER_FILE = None

    loaded_tabs = []
    active_tab = 0
    state_path = os.path.join(profile_dir, "tchrome-state.json")
    state = {}
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f) or {}
    except Exception:
        state = {}
    raw_tabs = state.get("tabs") if isinstance(state, dict) else None
    if isinstance(raw_tabs, list):
        for t in raw_tabs[:4]:
            if isinstance(t, dict) and t.get("url"):
                loaded_tabs.append({
                    "url": str(t.get("url")),
                    "title": str(t.get("title") or t.get("url")),
                    "scroll": t.get("scroll") if isinstance(t.get("scroll"), dict) else None,
                })
    try:
        active_tab = max(0, min(int(state.get("active_tab", 0)), max(0, len(loaded_tabs) - 1)))
    except Exception:
        active_tab = 0

    if args.url is None:
        last_url = str(state.get("last_url") or "") if isinstance(state, dict) else ""
        if loaded_tabs:
            active_tab = min(active_tab, len(loaded_tabs) - 1)
            args.url = normalize_url(loaded_tabs[active_tab]["url"])
        else:
            args.url = normalize_url(last_url if last_url else "https://wikipedia.org")
    else:
        args.url = normalize_url(args.url)
        # if URL given explicitly, select or add tab
        if loaded_tabs:
            found = None
            for i, t in enumerate(loaded_tabs):
                if t.get("url") == args.url:
                    found = i
                    break
            if found is not None:
                active_tab = found
            else:
                loaded_tabs.insert(0, {"url": args.url, "title": args.url, "scroll": None})
                loaded_tabs = loaded_tabs[:4]
                active_tab = 0
        else:
            loaded_tabs = [{"url": args.url, "title": args.url, "scroll": None}]
            active_tab = 0

    if not loaded_tabs:
        loaded_tabs = [{"url": args.url, "title": args.url, "scroll": None}]
        active_tab = 0

    app = BrowserApp(args)
    app.tabs = loaded_tabs
    app.active_tab = active_tab
    for t in app.tabs:
        sc = t.get("scroll")
        if isinstance(sc, dict) and t.get("url"):
            try:
                app._scroll_positions[t["url"]] = (float(sc.get("x", 0)), float(sc.get("y", 0)), str(sc.get("sig", "")))
            except Exception:
                pass

    # Main display thread (GUI) + worker thread (Chromium/rendering/downloads).
    app._gui_thread_mode = True
    app._startup_animation_active = True
    term = app.term
    term.enter()

    def worker():
        try:
            asyncio.run(app.run())
        except BaseException as e:
            app._worker_error = e
            import traceback as _tb
            tlog(f"worker error: {e}")
            try:
                tlog("worker traceback:\n" + "".join(_tb.format_exception(type(e), e, e.__traceback__)))
            except Exception:
                pass
        finally:
            app._startup_animation_active = False
            try:
                app._out_q.put_nowait(None)
            except Exception:
                pass

    wt = threading.Thread(target=worker, daemon=True, name="tchrome-worker")
    wt.start()

    _NO_OUT = object()
    anim_start = time.monotonic()
    last_anim = 0.0
    anim_frame = 0
    startup_recorded = False
    try:
        import select as _select
        from datetime import date, timedelta
        saw_end = False
        start_date = date.today()
        target_date = date(1969, 10, 29)  # ARPANET first message
        total_days = max(1, (start_date - target_date).days)
        # Average startup duration (seconds) for animation timing.
        avg_startup_s = 8.0
        try:
            with open(os.path.join(profile_dir, "tchrome-state.json"), "r", encoding="utf-8") as _sf:
                _sd = json.load(_sf) or {}
            if isinstance(_sd, dict) and _sd.get("avg_startup_s"):
                avg_startup_s = max(1.0, float(_sd.get("avg_startup_s")))
        except Exception:
            pass
        while not saw_end:
            # Drain pending output to terminal.
            drained_any = False
            while True:
                try:
                    item = app._out_q.get_nowait()
                except Exception:
                    item = _NO_OUT
                if item is _NO_OUT:
                    break
                if item is None:
                    saw_end = True
                    break
                if item and not app._startup_animation_active:
                    drained_any = True
                    try:
                        _wt0 = time.monotonic()
                        term.write(item)
                        _wdt = time.monotonic() - _wt0
                        if _wdt > 0:
                            if app._write_cost_ema <= 0:
                                app._write_cost_ema = _wdt
                            else:
                                app._write_cost_ema = app._write_cost_ema * 0.8 + _wdt * 0.2
                            app._update_achievable_rate()
                    except Exception:
                        pass
            if saw_end:
                break

            # Startup animation (retro clock + ARPANET entrypoint/time search) while Chrome loads.
            if app._startup_animation_active:
                now = time.monotonic()
                if now - last_anim >= 0.1:
                    last_anim = now
                    elapsed = now - anim_start
                    target_s = max(0.5, avg_startup_s * 0.8)
                    p = min(1.0, max(0.0, elapsed / target_s))
                    days = int(round(total_days * (1.0 - p)))
                    days = max(0, min(total_days, days))
                    d = target_date + timedelta(days=days)
                    date_text = d.strftime("%Y-%m-%d")
                    msg = app.status_msg or "starting chrome..."
                    if p >= 1.0:
                        msg = "entrypoint found... connecting"
                    try:
                        frame = _render_startup_clock_frame(term, p, date_text, msg, flicker_phase=anim_frame)
                        term.write(frame)
                        anim_frame += 1
                    except Exception:
                        pass
            elif not startup_recorded:
                # Record actual startup duration for next run.
                startup_recorded = True
                try:
                    elapsed = time.monotonic() - anim_start
                    if elapsed > 0.2:
                        sp = os.path.join(profile_dir, "tchrome-state.json")
                        try:
                            with open(sp, "r", encoding="utf-8") as _sf:
                                _sd = json.load(_sf) or {}
                        except Exception:
                            _sd = {}
                        if not isinstance(_sd, dict):
                            _sd = {}
                        old = float(_sd.get("avg_startup_s", elapsed) or elapsed)
                        # simple moving average
                        _sd["avg_startup_s"] = round((old * 0.7) + (elapsed * 0.3), 3)
                        with open(sp, "w", encoding="utf-8") as _sf:
                            json.dump(_sd, _sf)
                except Exception:
                    pass

            # Read input on main thread and forward to worker.
            timeout = 0.05 if not app._startup_animation_active else 0.02
            try:
                r, _, _ = _select.select([term.fd], [], [], timeout)
            except Exception:
                r = []
            if r:
                try:
                    data = os.read(term.fd, 4096)
                except Exception:
                    data = b""
                if data:
                    try:
                        app._in_q.put_nowait(data)
                    except Exception:
                        pass

            if not wt.is_alive() and app._out_q.empty():
                # worker exited; stop animation
                if app._startup_animation_active:
                    app._startup_animation_active = False
                break
    except KeyboardInterrupt:
        try:
            app._request_quit()
        except Exception:
            app.running = False
        try:
            app._in_q.put_nowait(b"__TCHROME_QUIT__")
        except Exception:
            pass
    finally:
        try:
            app._request_quit()
        except Exception:
            app.running = False
        try:
            app._in_q.put_nowait(b"__TCHROME_QUIT__")
        except Exception:
            pass
        # Restore terminal immediately.
        try:
            term.leave()
        except Exception:
            pass
        # Give worker a moment to cleanup browser resources.
        try:
            wt.join(timeout=1.5)
        except Exception:
            pass
        # Drain any remaining output.
        try:
            while True:
                item = app._out_q.get_nowait()
                if item is None:
                    break
                if item:
                    try:
                        os.write(term.out_fd, item)
                    except Exception:
                        pass
        except Exception:
            pass
        if app._exit_message:
            try:
                sys.stderr.write(app._exit_message)
                sys.stderr.flush()
            except Exception:
                pass
        if app._worker_error is not None:
            try:
                traceback.print_exception(type(app._worker_error), app._worker_error, app._worker_error.__traceback__)
                sys.stderr.flush()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main()
    except BaseException as e:
        try:
            tlog("fatal: " + "".join(traceback.format_exception(type(e), e, e.__traceback__)))
        except Exception:
            pass
        raise
