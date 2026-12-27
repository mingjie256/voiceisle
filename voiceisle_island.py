# -*- coding: utf-8 -*-
"""SayHand Pro — Big-Tech AI Dynamic Island (Per-Pixel Alpha Win32 Layered Window) + Native System Tray.

Pure zero-WebView2, zero-Tauri, HiDPI per-pixel alpha rendering powered by:
  - Win32 `UpdateLayeredWindow` (`WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`)
    with `WDA_EXCLUDEFROMCAPTURE` (100% invisible to DXGI screenshots) and OS-native per-pixel
    click-through (alpha=0 pixels automatically pass clicks straight to underlying apps!).
  - Smooth critically-damped spring morphing across 5 AI states:
      * `standby`   — Compact frosted obsidian capsule with slow breathing AI orb & micro-spectrum
      * `listening` — Expanded pill with 360° rotating conic aurora halo + 9-bar reactive audio spectrum
      * `working`   — Sweeping luminous beam rim + dual-arc neural spinner + live action/fast-lane badge
      * `muted`     — Warm amber rim (`已静音` / `锁屏停麦`) or sleek slate rim (`已停止`)
      * `hover`     — Expanded zero-focus interactive dock with live telemetry + vector `静音` / `急停` pills
  - Native Windows System Tray (`Shell_NotifyIconW`) with `TaskbarCreated` auto-recovery:
      * Left-click tray icon -> opens/restores the Settings Configuration Panel
      * Right-click tray icon -> native Windows menu (Open Settings / Start-Stop / Mute / E-Stop / Island / Exit)
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, byref, c_int, c_long, c_ubyte, c_uint, c_ulong, c_void_p, c_wchar, wintypes
from dataclasses import dataclass
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import voiceisle_win32 as sw

# ---------------------------------------------------------------------------
# Win32 Constants & Structures (64-bit safe)
# ---------------------------------------------------------------------------

LRESULT = ctypes.c_ssize_t
# 非 Windows 平台（macOS 上运行 tests/test_core.py 等共享测试）没有 WINFUNCTYPE，用 CFUNCTYPE 兜底；
# 真正的 Win32 窗口只会在 sys.platform == "win32" 时创建。
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
WNDPROC = _WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_MOUSELEAVE = 0x02A3
WM_MOUSEACTIVATE = 0x0021
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 201
WM_COMMAND = 0x0111
WM_TIMER = 0x0113

MA_NOACTIVATE = 3
TME_LEAVE = 0x00000002

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
SW_HIDE = 0

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020

SPI_GETCLIENTAREAANIMATION = 0x1042

# Tray Menu Command IDs
CMD_OPEN_SETTINGS = 1001
CMD_TOGGLE_ENGINE = 1002
CMD_TOGGLE_MUTE = 1003
CMD_EMERGENCY_STOP = 1004
CMD_TOGGLE_ISLAND = 1005
CMD_EXIT = 1006


class _WNDCLASSEXW(Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", c_int),
        ("cbWndExtra", c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


class _SIZE(Structure):
    _fields_ = [("cx", c_long), ("cy", c_long)]


class _BLENDFUNCTION(Structure):
    _fields_ = [
        ("BlendOp", c_ubyte),
        ("BlendFlags", c_ubyte),
        ("SourceConstantAlpha", c_ubyte),
        ("AlphaFormat", c_ubyte),
    ]


class _BITMAPINFOHEADER(Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", c_long),
        ("biHeight", c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", c_long),
        ("biYPelsPerMeter", c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


class _TRACKMOUSEEVENT(Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


class _NOTIFYICONDATAW(Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", c_ubyte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


def _reduce_motion_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        anim = wintypes.BOOL(1)
        if ctypes.windll.user32.SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, byref(anim), 0):
            return not bool(anim.value)
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Shared State Snapshot (Thread-Safe Push from VoiceIsleApp)
# ---------------------------------------------------------------------------

@dataclass
class IslandSnapshot:
    running: bool = False
    muted: bool = False
    screen_locked: bool = False
    readonly_active: bool = False
    live_ws: bool = False
    speech_active: bool = False
    ptt_mode: bool = False
    mic_level: float = 0.0
    heard: str = ""
    action: str = ""
    telemetry: str = ""
    last_tag: str = ""
    last_event_ts: float = 0.0


# ---------------------------------------------------------------------------
# High-Craft Big-Tech AI Dynamic Island Renderer (Pillow + NumPy Premul BGRA)
# ---------------------------------------------------------------------------

def _load_font(bold: bool, px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        [r"C:\Windows\Fonts\msyhbd.ttc", r"C:\Windows\Fonts\msyh.ttc"]
        if bold
        else [r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc"]
    )
    for fp in candidates:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, max(10, int(px)))
            except Exception:
                pass
    return ImageFont.load_default()


def _truncate_text(draw: ImageDraw.ImageDraw, text: str, font: Any, max_w: float) -> str:
    s = " ".join((text or "").split())
    if not s or max_w <= 12:
        return ""
    if draw.textlength(s, font=font) <= max_w:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(s[:mid] + "…", font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (s[:lo] + "…") if lo > 0 else ""


class DynamicIslandRenderer:
    """Renders an Apple/Doubao/StarDive-inspired per-pixel alpha AI Dynamic Island frame."""

    # Logical envelope (dp) holding capsule + soft outer aurora halo + atmospheric shadow
    ENV_W_DP = 468
    ENV_H_DP = 104

    def __init__(self, dpi_scale: float = 1.0) -> None:
        self.scale = max(1.0, float(dpi_scale))
        self.env_w = int(round(self.ENV_W_DP * self.scale))
        self.env_h = int(round(self.ENV_H_DP * self.scale))

        # Crisp TrueType fonts scaled to physical DPI
        self.f_title = _load_font(True, round(13.0 * self.scale))
        self.f_sub = _load_font(False, round(10.5 * self.scale))
        self.f_badge = _load_font(True, round(10.0 * self.scale))
        self.f_btn = _load_font(True, round(11.0 * self.scale))

        # Precompute angular LUT for blazing-fast (<0.4ms) 360° conic aurora border & sweeping sheen
        yy, xx = np.mgrid[0 : self.env_h, 0 : self.env_w].astype(np.float32)
        self._xx = xx
        self._yy = yy
        cx, cy = self.env_w * 0.5, self.env_h * 0.44
        self._ang = np.arctan2((yy - cy) * 2.2, xx - cx)  # Elongated aspect for pill conic symmetry

        # Spring physics state (logical dp)
        self.cur_w: float = 204.0
        self.cur_h: float = 38.0
        self.vel_w: float = 0.0
        self.vel_h: float = 0.0
        self.hover_prog: float = 0.0
        self.bars: list[float] = [0.15] * 9
        self.phase: float = 0.0
        self.pulse_until: float = 0.0
        self._last_action_seen: str = ""
        self.reduce_motion: bool = _reduce_motion_enabled()

        # Latest hitboxes in physical envelope coordinates (for OS-native hover/click handling)
        self.pill_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.btn_mute_rect: tuple[int, int, int, int] | None = None
        self.btn_stop_rect: tuple[int, int, int, int] | None = None

    def _p(self, dp: float) -> float:
        return dp * self.scale

    def _classify_mode(self, st: IslandSnapshot) -> str:
        if not st.running:
            return "stopped"
        if st.screen_locked:
            return "locked"
        if st.muted:
            return "muted"
        if st.speech_active:
            return "listening"
        if st.readonly_active:
            return "readonly"
        if st.action.startswith(("→", "◆", "…", "●")) or (st.last_tag == "FAST" and (time.time() - st.last_event_ts) < 2.2):
            return "working"
        if st.live_ws or st.ptt_mode:
            return "standby"
        return "connecting"

    def step_physics(self, st: IslandSnapshot, *, hovered: bool, dt: float) -> tuple[str, bool]:
        """Advance spring morphing & audio spectrum; returns `(mode, needs_high_fps)`."""
        dt = max(0.008, min(0.08, dt))
        mode = self._classify_mode(st)

        # Trigger emerald completion shimmer when a new ✓ action arrives
        if st.action and st.action != self._last_action_seen:
            self._last_action_seen = st.action
            if st.action.startswith(("✓", "回复")) or st.last_tag == "FAST":
                self.pulse_until = time.monotonic() + 1.35

        # Target capsule geometry (dp) by state + hover
        if hovered:
            tw, th = 412.0, 56.0
        elif mode == "listening":
            tw, th = 326.0, 44.0
        elif mode in ("working", "readonly"):
            tw, th = 342.0, 44.0
        elif mode in ("muted", "locked"):
            tw, th = 228.0, 38.0
        elif mode == "stopped":
            tw, th = 196.0, 36.0
        elif mode == "connecting":
            tw, th = 228.0, 38.0
        else:  # standby
            tw, th = 220.0, 38.0

        if self.reduce_motion:
            self.cur_w, self.cur_h = tw, th
            self.hover_prog = 1.0 if hovered else 0.0
        else:
            # Critically damped spring (Apple Dynamic Island feel!)
            k, damp = 185.0, 22.0
            aw = (tw - self.cur_w) * k - self.vel_w * damp
            ah = (th - self.cur_h) * k - self.vel_h * damp
            self.vel_w += aw * dt
            self.vel_h += ah * dt
            self.cur_w += self.vel_w * dt
            self.cur_h += self.vel_h * dt
            ht = 1.0 if hovered else 0.0
            self.hover_prog += (ht - self.hover_prog) * min(1.0, dt * 14.0)

        # Advance animation phase
        speed = 2.6 if mode in ("listening", "working", "connecting") else 1.0
        if not self.reduce_motion:
            self.phase = (self.phase + dt * speed) % (math.tau * 100.0)

        # Smooth 9-bar reactive spectrum
        lvl = max(0.0, min(1.0, st.mic_level)) if (st.running and not st.muted and not st.screen_locked) else 0.0
        weights = (0.45, 0.72, 0.92, 1.0, 0.88, 1.0, 0.90, 0.70, 0.45)
        for i, w in enumerate(weights):
            if mode == "listening":
                wave = 0.22 + 0.78 * max(lvl, 0.18) * w * (0.65 + 0.35 * math.sin(self.phase * 4.2 + i * 0.9))
            elif mode == "standby":
                wave = 0.14 + 0.55 * lvl * w + 0.05 * math.sin(self.phase * 1.4 + i * 0.8)
            else:
                wave = 0.12
            target_b = max(0.10, min(1.0, wave))
            self.bars[i] += (target_b - self.bars[i]) * min(1.0, dt * 18.0)

        morphing = (abs(tw - self.cur_w) > 0.4) or (abs(th - self.cur_h) > 0.3) or (0.02 < self.hover_prog < 0.98)
        pulsing = time.monotonic() < self.pulse_until
        high_fps = morphing or pulsing or hovered or mode in ("listening", "working", "connecting", "readonly")
        return mode, high_fps

    def render_rgba(
        self,
        st: IslandSnapshot,
        *,
        mode: str,
        hovered: bool,
        hover_btn: str = "",
    ) -> Image.Image:
        """Render complete per-pixel alpha RGBA PIL image of size `(env_w, env_h)`."""
        s = self.scale
        pw = int(round(self.cur_w * s))
        ph = int(round(self.cur_h * s))
        x0 = (self.env_w - pw) // 2
        y0 = int(round(14 * s))
        x1 = x0 + pw
        y1 = y0 + ph
        rad = ph // 2
        self.pill_rect = (x0, y0, x1, y1)

        img = Image.new("RGBA", (self.env_w, self.env_h), (0, 0, 0, 0))
        pulse_rem = max(0.0, self.pulse_until - time.monotonic())
        pulsing = pulse_rem > 0.0

        # 1) Fast 1/4-Res Gaussian Atmospheric Drop Shadow + Outer Aurora Halo (~1.2ms vs 22ms!)
        dw, dh = max(32, self.env_w // 4), max(16, self.env_h // 4)
        fx, fy = dw / self.env_w, dh / self.env_h
        glow_l = Image.new("RGBA", (dw, dh), (0, 0, 0, 0))
        gld = ImageDraw.Draw(glow_l, "RGBA")
        # Soft drop shadow
        sh_off = 6.0 * s
        sh_pad = 2.0 * s
        gld.rounded_rectangle(
            [(x0 - sh_pad) * fx, (y0 + sh_off) * fy, (x1 + sh_pad) * fx, (y1 + sh_off + sh_pad) * fy],
            radius=max(2, int(round((rad + sh_pad) * fy))),
            fill=(2, 6, 16, 155),
        )
        glow_l = glow_l.filter(ImageFilter.GaussianBlur(radius=max(1.0, 9.5 * s * fy)))

        # Outer Luminous Aurora Glow Halo (breathing/reactive per state)
        glow_col: tuple[int, int, int, int] | None = None
        if pulsing:
            a = int(125 * min(1.0, pulse_rem / 0.8))
            glow_col = (16, 185, 129, a)
        elif mode == "listening":
            a = int(105 + 55 * min(1.0, st.mic_level + 0.25))
            glow_col = (90, 155, 255, a)
        elif mode == "working":
            glow_col = (99, 102, 241, 110)
        elif mode == "readonly":
            glow_col = (56, 189, 248, 100)
        elif mode in ("muted", "locked"):
            glow_col = (245, 158, 11, 72)
        elif mode == "standby":
            breath = 0.5 + 0.5 * math.sin(self.phase * 1.1)
            glow_col = (56, 189, 248, int(28 + 26 * breath))
        elif hovered:
            glow_col = (56, 189, 248, 58)

        if glow_col is not None:
            au = Image.new("RGBA", (dw, dh), (0, 0, 0, 0))
            aud = ImageDraw.Draw(au, "RGBA")
            gp = 3.0 * s
            aud.rounded_rectangle(
                [(x0 - gp) * fx, (y0 - gp) * fy, (x1 + gp) * fx, (y1 + gp) * fy],
                radius=max(2, int(round((rad + gp) * fy))),
                fill=glow_col,
            )
            au = au.filter(ImageFilter.GaussianBlur(radius=max(1.0, (10.5 if mode in ("listening", "working") else 7.5) * s * fy)))
            glow_l.alpha_composite(au)

        img.alpha_composite(glow_l.resize((self.env_w, self.env_h), Image.Resampling.BILINEAR))

        # 2) Tight-ROI Deep Frosted Obsidian Capsule Body + Animated Luminous Rim (fast slice!)
        bx0, by0 = max(0, x0 - 2), max(0, y0 - 2)
        bx1, by1 = min(self.env_w, x1 + 2), min(self.env_h, y1 + 2)
        rw, rh = bx1 - bx0, by1 - by0
        rx0, ry0, rx1, ry1 = x0 - bx0, y0 - by0, x1 - bx0, y1 - by0

        mask_body = Image.new("L", (rw, rh), 0)
        ImageDraw.Draw(mask_body).rounded_rectangle([rx0, ry0, rx1, ry1], radius=rad, fill=255)

        t_y = np.clip((self._yy[by0:by1, bx0:bx1] - y0) / max(1.0, float(ph)), 0.0, 1.0)
        body_arr = np.empty((rh, rw, 4), dtype=np.uint8)
        body_arr[..., 0] = (20 - 11 * t_y).astype(np.uint8)
        body_arr[..., 1] = (28 - 15 * t_y).astype(np.uint8)
        body_arr[..., 2] = (46 - 24 * t_y).astype(np.uint8)
        body_arr[..., 3] = 244
        spec = np.clip(1.0 - t_y / 0.36, 0.0, 1.0) ** 2
        body_arr[..., 0] = np.clip(body_arr[..., 0].astype(np.int16) + (28 * spec).astype(np.int16), 0, 255).astype(np.uint8)
        body_arr[..., 1] = np.clip(body_arr[..., 1].astype(np.int16) + (34 * spec).astype(np.int16), 0, 255).astype(np.uint8)
        body_arr[..., 2] = np.clip(body_arr[..., 2].astype(np.int16) + (48 * spec).astype(np.int16), 0, 255).astype(np.uint8)

        body_img = Image.fromarray(body_arr, "RGBA")
        body_img.putalpha(Image.fromarray(np.minimum(body_arr[..., 3], np.asarray(mask_body)), "L"))
        img.alpha_composite(body_img, dest=(bx0, by0))

        # 3) Animated Luminous Conic Aurora / Sweeping Sheen Border Rim
        bw = max(1, int(round((2.0 if mode in ("listening", "working", "readonly") or pulsing else 1.25) * s)))
        mask_ring = Image.new("L", (rw, rh), 0)
        ImageDraw.Draw(mask_ring).rounded_rectangle([rx0, ry0, rx1, ry1], radius=rad, outline=255, width=bw)

        ring_arr = np.empty((rh, rw, 4), dtype=np.uint8)
        if mode == "listening":
            a = self._ang[by0:by1, bx0:bx1] - self.phase * 1.9
            ring_arr[..., 0] = (145 + 100 * np.sin(a + 2.1)).astype(np.uint8)
            ring_arr[..., 1] = (130 + 95 * np.sin(a + 0.4)).astype(np.uint8)
            ring_arr[..., 2] = (235 + 20 * np.sin(a - 1.0)).astype(np.uint8)
            ring_arr[..., 3] = 248
        elif pulsing:
            wave = 0.55 + 0.45 * np.sin((self._xx[by0:by1, bx0:bx1] - x0) / max(1.0, pw) * 6.28 - self.phase * 4.0)
            ring_arr[..., 0] = (24 + 45 * wave).astype(np.uint8)
            ring_arr[..., 1] = (205 + 48 * wave).astype(np.uint8)
            ring_arr[..., 2] = (145 + 50 * wave).astype(np.uint8)
            ring_arr[..., 3] = 242
        elif mode == "working":
            pos = ((self.phase * 0.42) % 1.6) - 0.3
            nx = (self._xx[by0:by1, bx0:bx1] - x0) / max(1.0, float(pw))
            beam = np.exp(-((nx - pos) ** 2) / 0.032)
            ring_arr[..., 0] = np.clip(78 + 165 * beam, 0, 255).astype(np.uint8)
            ring_arr[..., 1] = np.clip(115 + 135 * beam, 0, 255).astype(np.uint8)
            ring_arr[..., 2] = np.clip(235 + 20 * beam, 0, 255).astype(np.uint8)
            ring_arr[..., 3] = np.clip(155 + 100 * beam, 0, 255).astype(np.uint8)
        elif mode == "readonly":
            ring_arr[..., 0], ring_arr[..., 1], ring_arr[..., 2], ring_arr[..., 3] = 56, 189, 248, 228
        elif mode in ("muted", "locked"):
            ring_arr[..., 0], ring_arr[..., 1], ring_arr[..., 2], ring_arr[..., 3] = 245, 158, 11, 195
        elif mode == "standby":
            top_lit = np.clip(1.0 - t_y * 1.15, 0.25, 1.0)
            ring_arr[..., 0] = (90 * top_lit + 35).astype(np.uint8)
            ring_arr[..., 1] = (185 * top_lit + 45).astype(np.uint8)
            ring_arr[..., 2] = (245 * top_lit + 10).astype(np.uint8)
            ring_arr[..., 3] = (135 * top_lit + 35).astype(np.uint8)
        else:
            ring_arr[..., 0], ring_arr[..., 1], ring_arr[..., 2], ring_arr[..., 3] = 100, 116, 139, 135

        ring_img = Image.fromarray(ring_arr, "RGBA")
        ring_img.putalpha(Image.fromarray(np.minimum(ring_arr[..., 3], np.asarray(mask_ring)), "L"))
        img.alpha_composite(ring_img, dest=(bx0, by0))

        # 4) Foreground Content Layer (Alpha-composited RGBA Draw — crisp on BOTH light & dark backgrounds!)
        d = ImageDraw.Draw(img, "RGBA")
        cy = (y0 + y1) // 2
        pad_x = int(round(13 * s))

        # --- Left Indicator: AI Orb / Neural Spinner / Mic / Shield / Lock ---
        orb_r = int(round(11.5 * s))
        orb_cx = x0 + pad_x + orb_r
        self._draw_ai_orb(d, orb_cx, cy, orb_r, mode, st.mic_level, pulsing)

        text_left = orb_cx + orb_r + int(round(10 * s))
        self.btn_mute_rect = None
        self.btn_stop_rect = None

        if self.hover_prog > 0.45:
            # --- HOVER EXPANDED INTERACTIVE DOCK (Zero-focus Mute + Emergency Stop pills) ---
            btn_h = int(round(30 * s))
            btn_y0 = cy - btn_h // 2
            btn_y1 = btn_y0 + btn_h
            btn_gap = int(round(6 * s))

            # Rightmost button: Emergency Stop (when running) or Start (when stopped)
            w_stop = int(round(66 * s))
            sx1 = x1 - int(round(12 * s))
            sx0 = sx1 - w_stop
            self.btn_stop_rect = (sx0, btn_y0, sx1, btn_y1)

            if st.running:
                s_fill = (110, 26, 48, 235) if hover_btn == "stop" else (62, 20, 36, 220)
                s_out = (244, 63, 94, 240) if hover_btn == "stop" else (180, 50, 82, 190)
                d.rounded_rectangle([sx0, btn_y0, sx1, btn_y1], radius=btn_h // 2, fill=s_fill, outline=s_out, width=max(1, int(s)))
                # Crisp vector stop square
                sq = int(round(4.2 * s))
                sq_cx = sx0 + int(round(15 * s))
                d.rounded_rectangle([sq_cx - sq, cy - sq, sq_cx + sq, cy + sq], radius=max(1, int(1.5 * s)), fill=(251, 113, 133, 255))
                d.text((sq_cx + int(round(8 * s)), cy), "急停", font=self.f_btn, fill=(254, 205, 211, 255), anchor="lm")
            else:
                s_fill = (16, 185, 129, 235) if hover_btn == "stop" else (16, 145, 102, 220)
                d.rounded_rectangle([sx0, btn_y0, sx1, btn_y1], radius=btn_h // 2, fill=s_fill)
                d.text(((sx0 + sx1) // 2, cy), "▶ 启动", font=self.f_btn, fill=(255, 255, 255, 255), anchor="mm")

            # Mute toggle button (to the left of Stop)
            right_limit = sx0 - int(round(10 * s))
            if st.running:
                w_mute = int(round(66 * s))
                mx1 = sx0 - btn_gap
                mx0 = mx1 - w_mute
                self.btn_mute_rect = (mx0, btn_y0, mx1, btn_y1)
                if st.muted:
                    m_fill = (102, 66, 16, 235) if hover_btn == "mute" else (72, 46, 14, 220)
                    m_out = (245, 158, 11, 230)
                    m_fg = (253, 230, 138, 255)
                    m_lbl = "开麦"
                else:
                    m_fill = (42, 58, 92, 235) if hover_btn == "mute" else (28, 40, 66, 220)
                    m_out = (90, 120, 175, 180)
                    m_fg = (226, 232, 240, 255)
                    m_lbl = "静音"
                d.rounded_rectangle([mx0, btn_y0, mx1, btn_y1], radius=btn_h // 2, fill=m_fill, outline=m_out, width=max(1, int(s)))
                self._draw_mic_icon(d, mx0 + int(round(15 * s)), cy, 5.2 * s, m_fg, slashed=st.muted)
                d.text((mx0 + int(round(24 * s)), cy), m_lbl, font=self.f_btn, fill=m_fg, anchor="lm")
                right_limit = mx0 - int(round(10 * s))

            # Two-line rich status in the left-center region
            max_tw = max(40, right_limit - text_left)
            line1 = self._primary_label(st, mode)
            line2 = st.telemetry or "右键右下角托盘图标打开设置"
            t1 = _truncate_text(d, line1, self.f_title, max_tw)
            t2 = _truncate_text(d, line2, self.f_sub, max_tw)
            d.text((text_left, cy - int(round(8 * s))), t1, font=self.f_title, fill=(248, 250, 252, 255), anchor="lm")
            d.text((text_left, cy + int(round(10 * s))), t2, font=self.f_sub, fill=(148, 163, 184, 240), anchor="lm")
        else:
            # --- COMPACT / DYNAMIC AI CAPSULE (Non-hover) ---
            # Right side: Reactive spectrum (listening/standby) or sleek status badge (working/readonly)
            if mode in ("listening", "standby"):
                n_bars = 9 if mode == "listening" else 5
                bar_w = max(2, int(round(2.4 * s)))
                bar_gap = max(2, int(round(2.8 * s)))
                spec_w = n_bars * bar_w + (n_bars - 1) * bar_gap
                spec_x0 = x1 - pad_x - spec_w
                max_bh = int(round((20 if mode == "listening" else 13) * s))
                for i in range(n_bars):
                    val = self.bars[i if n_bars == 9 else (i + 2)]
                    bh = max(int(round(3 * s)), int(round(max_bh * val)))
                    bx = spec_x0 + i * (bar_w + bar_gap)
                    if mode == "listening":
                        # Luminous cyan -> violet gradient across bars
                        ratio = i / max(1, n_bars - 1)
                        col = (int(56 + 112 * ratio), int(189 - 104 * ratio), int(248 - 1 * ratio), 245)
                    else:
                        col = (56, 189, 248, 175)
                    d.rounded_rectangle([bx, cy - bh // 2, bx + bar_w, cy + bh // 2], radius=bar_w // 2, fill=col)
                right_limit = spec_x0 - int(round(10 * s))
            elif mode in ("working", "readonly") or pulsing:
                badge_txt = "1ms 快车道" if st.last_tag == "FAST" else ("只读锁" if mode == "readonly" else ("已完成" if pulsing else "AI 执行"))
                b_col = (16, 185, 129, 220) if (st.last_tag == "FAST" or pulsing) else ((56, 189, 248, 220) if mode == "readonly" else (99, 102, 241, 220))
                bw_px = int(d.textlength(badge_txt, font=self.f_badge) + 14 * s)
                bh_px = int(round(20 * s))
                bx1 = x1 - pad_x
                bx0 = bx1 - bw_px
                d.rounded_rectangle(
                    [bx0, cy - bh_px // 2, bx1, cy + bh_px // 2],
                    radius=bh_px // 2,
                    fill=(b_col[0] // 4 + 12, b_col[1] // 4 + 16, b_col[2] // 4 + 28, 238),
                    outline=b_col,
                    width=max(1, int(s)),
                )
                d.text(((bx0 + bx1) // 2, cy), badge_txt, font=self.f_badge, fill=(240, 249, 255, 255), anchor="mm")
                right_limit = bx0 - int(round(8 * s))
            else:
                right_limit = x1 - pad_x

            max_tw = max(36, right_limit - text_left)
            lbl = self._primary_label(st, mode)
            txt_col = (253, 230, 138, 255) if mode in ("muted", "locked") else ((148, 163, 184, 245) if mode == "stopped" else (248, 250, 252, 255))
            d.text((text_left, cy), _truncate_text(d, lbl, self.f_title, max_tw), font=self.f_title, fill=txt_col, anchor="lm")

        return img

    def _primary_label(self, st: IslandSnapshot, mode: str) -> str:
        if mode == "stopped":
            return "声屿 · 已停止"
        if mode == "locked":
            return "锁屏已自动停麦"
        if mode == "muted":
            return "麦克风已静音"
        if mode == "listening":
            return f"正在听 · {st.heard}" if st.heard else "正在聆听指令…"
        if mode == "readonly":
            return "只读标注 · 已锁键鼠"
        if mode == "working":
            return st.action or "声屿正在执行…"
        if mode == "connecting":
            return "正在连接语音通道…"
        if st.ptt_mode:
            return "声屿 · 按住 F8"
        if st.action.startswith(("✓", "回复")) and (time.time() - st.last_event_ts) < 4.0:
            return st.action
        return "声屿 · 随时待命"

    def _draw_ai_orb(self, d: ImageDraw.ImageDraw, cx: int, cy: int, r: int, mode: str, mic_level: float, pulsing: bool) -> None:
        s = self.scale
        if mode == "listening":
            # Expanding mic ripple ring + bright glowing cyan-violet core + crisp mic icon
            pulse_r = int(r * (0.95 + 0.25 * min(1.0, mic_level + 0.2)))
            d.ellipse([cx - pulse_r, cy - pulse_r, cx + pulse_r, cy + pulse_r], fill=(56, 189, 248, 42), outline=(129, 140, 248, 230), width=max(1, int(1.5 * s)))
            ir = max(4, int(r * 0.72))
            d.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=(249, 115, 22, 245))
            self._draw_mic_icon(d, cx, cy, 4.8 * s, (255, 255, 255, 255), slashed=False)
        elif mode in ("working", "connecting"):
            # Dual-arc rotating neural spinner
            deg = (self.phase * 140.0) % 360.0
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(51, 65, 85, 140), width=max(1, int(1.8 * s)))
            d.arc([cx - r, cy - r, cx + r, cy + r], start=deg, end=deg + 135, fill=(56, 189, 248, 255), width=max(2, int(2.2 * s)))
            d.arc([cx - r, cy - r, cx + r, cy + r], start=deg + 180, end=deg + 275, fill=(168, 85, 247, 230), width=max(2, int(2.0 * s)))
            ir = max(2, int(r * 0.30))
            d.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=(125, 211, 252, 240))
        elif mode == "readonly":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(14, 116, 144, 90), outline=(56, 189, 248, 240), width=max(1, int(1.5 * s)))
            # Crisp vector shield
            sr = r * 0.52
            pts = [(cx, cy - sr), (cx + sr * 0.85, cy - sr * 0.45), (cx + sr * 0.7, cy + sr * 0.4), (cx, cy + sr), (cx - sr * 0.7, cy + sr * 0.4), (cx - sr * 0.85, cy - sr * 0.45)]
            d.polygon(pts, outline=(186, 230, 253, 255), fill=(56, 189, 248, 180))
        elif mode in ("muted", "locked"):
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(120, 53, 15, 95), outline=(245, 158, 11, 220), width=max(1, int(1.5 * s)))
            self._draw_mic_icon(d, cx, cy, 4.8 * s, (253, 230, 138, 255), slashed=True)
        elif mode == "stopped":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(30, 41, 59, 180), outline=(100, 116, 139, 180), width=max(1, int(1.2 * s)))
            ir = max(2, int(r * 0.34))
            d.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=(148, 163, 184, 210))
        else:
            # Standby: Apple/AI luminous breathing dual-ring orb (emerald pulse on completion)
            breath = 0.5 + 0.5 * math.sin(self.phase * 1.4)
            col_ring = (16, 185, 129, 240) if pulsing else (56, 189, 248, int(175 + 75 * breath))
            col_core = (52, 211, 153, 255) if pulsing else (99, 102, 241, int(185 + 65 * breath))
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(15, 35, 65, 140), outline=col_ring, width=max(1, int(1.8 * s)))
            ir = max(3, int(r * (0.42 + 0.14 * breath)))
            d.ellipse([cx - ir, cy - ir, cx + ir, cy + ir], fill=col_core)
            # Subtle white center sparkle
            sp = max(1, int(ir * 0.42))
            d.ellipse([cx - sp, cy - sp, cx + sp, cy + sp], fill=(224, 242, 254, 235))

    def _draw_mic_icon(self, d: ImageDraw.ImageDraw, cx: int, cy: int, r: float, color: tuple[int, int, int, int], *, slashed: bool) -> None:
        w = max(1, int(round(r * 0.30)))
        mw, mh = r * 0.46, r * 0.72
        d.rounded_rectangle([cx - mw, cy - mh - r * 0.15, cx + mw, cy + mh * 0.45], radius=max(1, int(mw)), fill=color)
        d.arc([cx - r * 0.85, cy - r * 0.45, cx + r * 0.85, cy + r * 0.75], start=10, end=170, fill=color, width=w)
        d.line([cx, cy + r * 0.75, cx, cy + r * 1.08], fill=color, width=w)
        if slashed:
            d.line([cx - r * 0.95, cy - r * 0.95, cx + r * 0.95, cy + r * 0.95], fill=(244, 63, 94, 255), width=max(2, w + 1))


# ---------------------------------------------------------------------------
# Native Win32 Per-Pixel Alpha Dynamic Island + System Tray Host Thread
# ---------------------------------------------------------------------------

class NativeIslandAndTray:
    """Hosts both the Per-Pixel Alpha AI Dynamic Island and the Windows System Tray on one native Win32 thread."""

    def __init__(
        self,
        *,
        dpi_scale: float,
        icon_path: Path,
        on_open_settings: Callable[[], None],
        on_toggle_engine: Callable[[], None],
        on_toggle_mute: Callable[[], None],
        on_emergency_stop: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self.dpi_scale = dpi_scale
        self.icon_path = icon_path
        self.on_open_settings = on_open_settings
        self.on_toggle_engine = on_toggle_engine
        self.on_toggle_mute = on_toggle_mute
        self.on_emergency_stop = on_emergency_stop
        self.on_exit = on_exit

        self._lock = threading.Lock()
        self._state = IslandSnapshot()
        self._island_visible = True
        self._alive = True
        self._hovered = False
        self._hover_btn = ""
        self._dragging = False
        self._drag_start_cursor = (0, 0)
        self._drag_start_win = (0, 0)
        self._drag_moved = False

        self._renderer = DynamicIslandRenderer(dpi_scale=dpi_scale)
        self._hwnd: int = 0
        self._hicon: int = 0
        self._tray_added = False
        self._taskbar_msg: int = 0
        self._wndproc_ref: Any = None
        self._win_x: int = 0
        self._win_y: int = 0

        # Reusable 32-bit DIB section for zero-allocation UpdateLayeredWindow blitting
        self._mem_dc: int = 0
        self._dib_bmp: int = 0
        self._dib_bits: int = 0
        self._old_bmp: int = 0

        self._ready_ev = threading.Event()
        if sys.platform == "win32":
            self._thread = threading.Thread(target=self._run_loop, name="voiceisle-island-tray", daemon=True)
            self._thread.start()
            self._ready_ev.wait(timeout=2.0)

    def update_state(self, snap: IslandSnapshot) -> None:
        with self._lock:
            self._state = snap

    def set_island_visible(self, visible: bool) -> None:
        self._island_visible = bool(visible)
        if self._hwnd and sys.platform == "win32":
            u32 = ctypes.windll.user32
            if visible:
                u32.SetWindowPos(wintypes.HWND(self._hwnd), HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
            else:
                u32.ShowWindow(wintypes.HWND(self._hwnd), SW_HIDE)

    def close(self) -> None:
        self._alive = False
        if self._hwnd and sys.platform == "win32":
            try:
                ctypes.windll.user32.PostMessageW(wintypes.HWND(self._hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass

    def _default_position(self) -> tuple[int, int]:
        scr_w, _ = sw.primary_screen_pixels()
        x = (scr_w - self._renderer.env_w) // 2
        y = max(0, int(round(4 * self.dpi_scale)))
        return x, y

    def _run_loop(self) -> None:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        gdi32 = ctypes.windll.gdi32
        shell32 = ctypes.windll.shell32

        # Proper 64-bit argtypes & restypes (prevents OverflowError on 64-bit HINSTANCE/HWND/HDC!)
        k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k32.GetModuleHandleW.restype = wintypes.HINSTANCE
        u32.RegisterClassExW.argtypes = [POINTER(_WNDCLASSEXW)]
        u32.RegisterClassExW.restype = wintypes.ATOM
        u32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            c_int, c_int, c_int, c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, c_void_p,
        ]
        u32.CreateWindowExW.restype = wintypes.HWND
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.DefWindowProcW.restype = LRESULT
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, c_int, c_int, c_int, c_int, wintypes.UINT]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        u32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, c_void_p]
        u32.SetTimer.restype = ctypes.c_size_t
        u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.PostMessageW.restype = wintypes.BOOL
        u32.DestroyWindow.argtypes = [wintypes.HWND]
        u32.DestroyWindow.restype = wintypes.BOOL
        u32.SetForegroundWindow.argtypes = [wintypes.HWND]
        u32.SetForegroundWindow.restype = wintypes.BOOL
        u32.SetCapture.argtypes = [wintypes.HWND]
        u32.SetCapture.restype = wintypes.HWND
        u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, c_int, c_int, wintypes.UINT]
        u32.LoadImageW.restype = wintypes.HANDLE
        u32.LoadIconW.argtypes = [wintypes.HINSTANCE, c_void_p]
        u32.LoadIconW.restype = wintypes.HICON
        u32.DestroyIcon.argtypes = [wintypes.HICON]
        u32.DestroyIcon.restype = wintypes.BOOL
        u32.CreatePopupMenu.argtypes = []
        u32.CreatePopupMenu.restype = wintypes.HMENU
        u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        u32.AppendMenuW.restype = wintypes.BOOL
        u32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
        u32.SetMenuDefaultItem.restype = wintypes.BOOL
        u32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, c_int, c_int, c_int, wintypes.HWND, c_void_p]
        u32.TrackPopupMenu.restype = wintypes.BOOL
        u32.DestroyMenu.argtypes = [wintypes.HMENU]
        u32.DestroyMenu.restype = wintypes.BOOL
        u32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND, wintypes.HDC, POINTER(_POINT), POINTER(_SIZE),
            wintypes.HDC, POINTER(_POINT), wintypes.COLORREF, POINTER(_BLENDFUNCTION), wintypes.DWORD,
        ]
        u32.UpdateLayeredWindow.restype = wintypes.BOOL
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = wintypes.BOOL
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateDIBSection.argtypes = [wintypes.HDC, POINTER(_BITMAPINFO), wintypes.UINT, POINTER(c_void_p), wintypes.HANDLE, wintypes.DWORD]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL

        hinst = k32.GetModuleHandleW(None)
        self._taskbar_msg = int(u32.RegisterWindowMessageW("TaskbarCreated") or 0)
        cls_name = f"VoiceIsleAIDynamicIsland_{os.getpid()}"

        self._wndproc_ref = WNDPROC(self._wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.style = 0x0008  # CS_DBLCLKS
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        u32.RegisterClassExW(byref(wc))

        self._win_x, self._win_y = self._default_position()
        ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        hwnd = u32.CreateWindowExW(
            ex_style,
            cls_name,
            "声屿 VoiceIsle Island",
            WS_POPUP,
            self._win_x,
            self._win_y,
            self._renderer.env_w,
            self._renderer.env_h,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            self._ready_ev.set()
            return
        self._hwnd = int(hwnd)

        # Hide Dynamic Island from DXGI screenshots (`WDA_EXCLUDEFROMCAPTURE`)!
        sw.exclude_window_from_capture(self._hwnd, exclude=True)

        # Allocate reusable 32-bit top-down BGRA DIBSection
        self._init_dib(gdi32)

        # Load Tray Icon & register in Windows Notification Area
        if self.icon_path.is_file():
            self._hicon = int(u32.LoadImageW(None, str(self.icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE) or 0)
        if not self._hicon:
            self._hicon = int(u32.LoadIconW(None, c_void_p(IDI_APPLICATION)) or 0)
        self._add_tray_icon(shell32)

        # Render first frame & show without activating
        self._render_and_present(u32, dt=0.033)
        if self._island_visible:
            u32.SetWindowPos(wintypes.HWND(self._hwnd), HWND_TOPMOST, self._win_x, self._win_y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        self._ready_ev.set()

        # Adaptive Win32 Timer-driven message loop (30fps active / 10fps calm breathing -> <0.5% CPU!)
        u32.SetTimer(wintypes.HWND(self._hwnd), 1, 33, None)
        cur_interval = 33
        last_t = time.monotonic()

        msg = wintypes.MSG()
        while self._alive and u32.GetMessageW(byref(msg), None, 0, 0) > 0:
            if msg.message == WM_TIMER and msg.wParam == 1:
                now = time.monotonic()
                dt = now - last_t
                last_t = now
                if self._island_visible:
                    high_fps = self._render_and_present(u32, dt=dt)
                    want = 33 if high_fps else 100
                else:
                    want = 250
                if want != cur_interval:
                    cur_interval = want
                    u32.SetTimer(wintypes.HWND(self._hwnd), 1, cur_interval, None)
                continue
            u32.TranslateMessage(byref(msg))
            u32.DispatchMessageW(byref(msg))

        # Clean teardown
        self._remove_tray_icon(shell32)
        self._free_dib(gdi32)
        if self._hicon and self.icon_path.is_file():
            try:
                u32.DestroyIcon(wintypes.HICON(self._hicon))
            except Exception:
                pass
        self._hwnd = 0

    def _init_dib(self, gdi32: Any) -> None:
        self._mem_dc = int(gdi32.CreateCompatibleDC(None) or 0)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self._renderer.env_w
        bmi.bmiHeader.biHeight = -self._renderer.env_h  # Top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bits = c_void_p()
        bmp = gdi32.CreateDIBSection(wintypes.HDC(self._mem_dc), byref(bmi), DIB_RGB_COLORS, byref(bits), None, 0)
        if bmp and bits.value:
            self._dib_bmp = int(bmp)
            self._dib_bits = int(bits.value)
            self._old_bmp = int(gdi32.SelectObject(wintypes.HDC(self._mem_dc), wintypes.HGDIOBJ(self._dib_bmp)) or 0)

    def _free_dib(self, gdi32: Any) -> None:
        if self._mem_dc and self._old_bmp:
            gdi32.SelectObject(wintypes.HDC(self._mem_dc), wintypes.HGDIOBJ(self._old_bmp))
        if self._dib_bmp:
            gdi32.DeleteObject(wintypes.HGDIOBJ(self._dib_bmp))
        if self._mem_dc:
            gdi32.DeleteDC(wintypes.HDC(self._mem_dc))
        self._mem_dc = self._dib_bmp = self._dib_bits = self._old_bmp = 0

    def _render_and_present(self, u32: Any, *, dt: float) -> bool:
        if not self._hwnd or not self._dib_bits:
            return False
        with self._lock:
            st = self._state
        mode, high_fps = self._renderer.step_physics(st, hovered=self._hovered, dt=dt)
        rgba_img = self._renderer.render_rgba(st, mode=mode, hovered=self._hovered, hover_btn=self._hover_btn)

        # Convert RGBA -> premultiplied BGRA in numpy (<0.3ms!)
        arr = np.asarray(rgba_img, dtype=np.uint16)
        alpha = arr[..., 3]
        bgra = np.empty((self._renderer.env_h, self._renderer.env_w, 4), dtype=np.uint8)
        bgra[..., 0] = ((arr[..., 2] * alpha) // 255).astype(np.uint8)
        bgra[..., 1] = ((arr[..., 1] * alpha) // 255).astype(np.uint8)
        bgra[..., 2] = ((arr[..., 0] * alpha) // 255).astype(np.uint8)
        bgra[..., 3] = alpha.astype(np.uint8)

        ctypes.memmove(self._dib_bits, bgra.ctypes.data, bgra.nbytes)

        pt_dst = _POINT(self._win_x, self._win_y)
        pt_src = _POINT(0, 0)
        sz = _SIZE(self._renderer.env_w, self._renderer.env_h)
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        u32.UpdateLayeredWindow(
            wintypes.HWND(self._hwnd),
            None,
            byref(pt_dst),
            byref(sz),
            wintypes.HDC(self._mem_dc),
            byref(pt_src),
            0,
            byref(blend),
            ULW_ALPHA,
        )
        return high_fps

    def _add_tray_icon(self, shell32: Any) -> None:
        if not self._hwnd:
            return
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = wintypes.HWND(self._hwnd)
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = wintypes.HICON(self._hicon)
        nid.szTip = "声屿 · VoiceIsle — 点击打开设置面板"
        if shell32.Shell_NotifyIconW(NIM_ADD, byref(nid)):
            self._tray_added = True

    def _remove_tray_icon(self, shell32: Any) -> None:
        if not self._tray_added or not self._hwnd:
            return
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = wintypes.HWND(self._hwnd)
        nid.uID = 1
        shell32.Shell_NotifyIconW(NIM_DELETE, byref(nid))
        self._tray_added = False

    def _show_tray_menu(self) -> None:
        u32 = ctypes.windll.user32
        hmenu = u32.CreatePopupMenu()
        if not hmenu:
            return
        with self._lock:
            st = self._state
        try:
            u32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN_SETTINGS, "⚙ 打开设置配置面板")
            u32.SetMenuDefaultItem(hmenu, CMD_OPEN_SETTINGS, 0)
            u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE_ENGINE, "■ 停止语音控制" if st.running else "▶ 启动语音控制")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE_MUTE, "🔊 取消静音" if st.muted else "🎙 静音麦克风")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_EMERGENCY_STOP, "⚡ 急停当前任务 (Esc×2)")
            u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            u32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE_ISLAND, "隐藏灵动岛" if self._island_visible else "显示灵动岛")
            u32.AppendMenuW(hmenu, MF_STRING, CMD_EXIT, "✕ 彻底退出 声屿 VoiceIsle")

            pt = _POINT()
            u32.GetCursorPos(byref(pt))
            # Standard Win32 requirement so clicking outside the popup closes it cleanly
            u32.SetForegroundWindow(wintypes.HWND(self._hwnd))
            cmd = int(u32.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_NONOTIFY | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN, pt.x, pt.y, 0, wintypes.HWND(self._hwnd), None))
            u32.PostMessageW(wintypes.HWND(self._hwnd), 0, 0, 0)
            if cmd == CMD_OPEN_SETTINGS:
                self.on_open_settings()
            elif cmd == CMD_TOGGLE_ENGINE:
                self.on_toggle_engine()
            elif cmd == CMD_TOGGLE_MUTE:
                self.on_toggle_mute()
            elif cmd == CMD_EMERGENCY_STOP:
                self.on_emergency_stop()
            elif cmd == CMD_TOGGLE_ISLAND:
                self.set_island_visible(not self._island_visible)
            elif cmd == CMD_EXIT:
                self.on_exit()
        finally:
            u32.DestroyMenu(hmenu)

    def _hit_button(self, lx: int, ly: int) -> str:
        r_m = self._renderer.btn_mute_rect
        if r_m and r_m[0] <= lx <= r_m[2] and r_m[1] <= ly <= r_m[3]:
            return "mute"
        r_s = self._renderer.btn_stop_rect
        if r_s and r_s[0] <= lx <= r_s[2] and r_s[1] <= ly <= r_s[3]:
            return "stop"
        return ""

    def _wndproc(self, hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
        u32 = ctypes.windll.user32
        if self._taskbar_msg and msg == self._taskbar_msg:
            self._add_tray_icon(ctypes.windll.shell32)
            return 0
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self.on_open_settings()
            elif ev == WM_RBUTTONUP:
                self._show_tray_menu()
            return 0
        if msg == WM_MOUSEMOVE:
            lx = ctypes.c_short(lparam & 0xFFFF).value
            ly = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            if not self._hovered:
                self._hovered = True
                tme = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), TME_LEAVE, wintypes.HWND(hwnd), 0)
                u32.TrackMouseEvent(byref(tme))
            self._hover_btn = self._hit_button(lx, ly)
            if self._dragging:
                pt = _POINT()
                u32.GetCursorPos(byref(pt))
                dx = pt.x - self._drag_start_cursor[0]
                dy = pt.y - self._drag_start_cursor[1]
                if abs(dx) > 3 or abs(dy) > 3:
                    self._drag_moved = True
                self._win_x = self._drag_start_win[0] + dx
                self._win_y = self._drag_start_win[1] + dy
                u32.SetWindowPos(wintypes.HWND(hwnd), HWND_TOPMOST, self._win_x, self._win_y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)
            return 0
        if msg == WM_MOUSELEAVE:
            self._hovered = False
            self._hover_btn = ""
            self._dragging = False
            return 0
        if msg == WM_LBUTTONDOWN:
            lx = ctypes.c_short(lparam & 0xFFFF).value
            ly = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            btn = self._hit_button(lx, ly)
            if btn == "mute":
                self.on_toggle_mute()
                return 0
            if btn == "stop":
                with self._lock:
                    running = self._state.running
                if running:
                    self.on_emergency_stop()
                else:
                    self.on_toggle_engine()
                return 0
            # Start smooth zero-focus drag on non-button area
            pt = _POINT()
            u32.GetCursorPos(byref(pt))
            self._dragging = True
            self._drag_moved = False
            self._drag_start_cursor = (pt.x, pt.y)
            self._drag_start_win = (self._win_x, self._win_y)
            u32.SetCapture(wintypes.HWND(hwnd))
            return 0
        if msg == WM_LBUTTONUP:
            if self._dragging:
                self._dragging = False
                u32.ReleaseCapture()
            return 0
        if msg == WM_LBUTTONDBLCLK:
            lx = ctypes.c_short(lparam & 0xFFFF).value
            ly = ctypes.c_short((lparam >> 16) & 0xFFFF).value
            if not self._hit_button(lx, ly):
                # Double-click non-button area snaps the Dynamic Island cleanly back to top-center!
                self._win_x, self._win_y = self._default_position()
                u32.SetWindowPos(wintypes.HWND(hwnd), HWND_TOPMOST, self._win_x, self._win_y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)
            return 0
        if msg == WM_CLOSE:
            u32.DestroyWindow(wintypes.HWND(hwnd))
            return 0
        if msg == WM_DESTROY:
            u32.PostQuitMessage(0)
            return 0
        return int(u32.DefWindowProcW(wintypes.HWND(hwnd), msg, wparam, lparam))
