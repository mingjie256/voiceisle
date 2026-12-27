# -*- coding: utf-8 -*-
"""声屿 · VoiceIsle — Sleek Desktop Control Center, Floating Island HUD & Visual Settings Panel.

Zero external GUI dependencies (pure HiDPI tkinter + PIL + Win32 DWM rounded corners).
Features:
  - Single-instance lock (double-clicking Desktop icon focuses existing window).
  - Compact Floating Island Mode (always-on-top draggable pill with live mic waveform, mute, stop, expand).
  - Full Minimalist Control & Settings Panel (4 tabs: 总览 / 模型与网关 / 语音与操作 / 日志).
  - Real-time hot controls via voiceisle_bridge.py (/status, /control, /gateway-models) — VAD sensitivity,
    mute, bystander filter, and typing gate apply instantaneously without restart!
  - Persistent editing of settings.toml, .env, and ui_prefs.json with one-click Save & Hot-Restart.
  - Built-in text command input bar piped straight to sayhand.exe stdin.
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

# Enable Per-Monitor DPI Awareness v2 BEFORE importing tkinter so fonts are razor-sharp at 150-200% scaling!
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import tkinter as tk
from tkinter import messagebox, ttk
from PIL import Image, ImageTk

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import voiceisle_win32 as sw
from voiceisle_island import IslandSnapshot, NativeIslandAndTray

def _resolve_python_exe() -> Path:
    p = Path(sys.executable)
    if p.name.lower() == "pythonw.exe":
        cand = p.with_name("python.exe")
        if cand.is_file():
            return cand
    return p

PY_EXE = _resolve_python_exe()
BRIDGE_SCRIPT = ROOT / "voiceisle_bridge.py"
SAYHAND_EXE = ROOT / "sayhand.exe"
SETTINGS_PATH = ROOT / "settings.toml"
ENV_PATH = ROOT / ".env"
PREFS_PATH = ROOT / "ui_prefs.json"
ICO_PATH = ROOT / "assets" / "voiceisle.ico"
LOGO_PATH = ROOT / "assets" / "voiceisle_logo.png"

BRIDGE_PORT = 18779
BRIDGE_URL = f"http://127.0.0.1:{BRIDGE_PORT}"
SINGLE_INSTANCE_PORT = 18770

# Palette — Obsidian Dark Slate + Luminous Cyan/Indigo
C_BG = "#0B0F19"
C_CARD = "#131B2E"
C_CARD_ALT = "#182238"
C_BORDER = "#24314D"
C_INPUT = "#0E1525"
C_TEXT = "#F8FAFC"
C_SUB = "#94A3B8"
C_MUTED = "#64748B"
C_CYAN = "#38BDF8"
C_INDIGO = "#6366F1"
C_BLUE = "#2563EB"
C_BLUE_HOV = "#3B82F6"
C_GREEN = "#10B981"
C_GREEN_HOV = "#34D399"
C_AMBER = "#F59E0B"
C_ROSE = "#F43F5E"
C_ROSE_HOV = "#FB7185"

FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"


# ---------------------------------------------------------------------------
# Win32 DWM Native Rounded Corners & Dark Border Styling
# ---------------------------------------------------------------------------

def _apply_win11_dwm(win: tk.Tk | tk.Toplevel, *, border_hex: str = "#24314D") -> None:
    if sys.platform != "win32":
        return
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        dwm = ctypes.windll.dwmapi.DwmSetWindowAttribute
        # Dark mode titlebar / chrome
        val_dark = ctypes.c_int(1)
        dwm(hwnd, 20, ctypes.byref(val_dark), ctypes.sizeof(val_dark))
        # Rounded corners (DWMWCP_ROUND = 2)
        val_round = ctypes.c_int(2)
        dwm(hwnd, 33, ctypes.byref(val_round), ctypes.sizeof(val_round))
        # Subtle colored border (COLORREF = 0x00BBGGRR)
        h = border_hex.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        cref = ctypes.c_int((b << 16) | (g << 8) | r)
        dwm(hwnd, 34, ctypes.byref(cref), ctypes.sizeof(cref))
    except Exception:
        pass


def _send_esc_twice() -> None:
    """Send Esc x2 to trigger SayHand's hardware-level instant killswitch."""
    if sys.platform != "win32":
        return
    try:
        vk_esc = 0x1B
        for _ in range(2):
            ctypes.windll.user32.keybd_event(vk_esc, 0, 0, 0)
            time.sleep(0.025)
            ctypes.windll.user32.keybd_event(vk_esc, 0, 2, 0)
            time.sleep(0.06)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Settings (.toml + .env + ui_prefs.json) Readers & Writers
# ---------------------------------------------------------------------------

def load_env_map() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV_PATH.is_file():
        for raw in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    dp_key = sw.load_gateway_key_dpapi(root=ROOT)
    if dp_key:
        out["GATEWAY_API_KEY"] = dp_key
    asr_key = sw.load_asr_key_dpapi(root=ROOT)
    if asr_key:
        out["ASR_API_KEY"] = asr_key
    return out


def save_env_map(data: dict[str, str]) -> None:
    lines: list[str] = []
    for k, v in data.items():
        if not k:
            continue
        if k == "GATEWAY_API_KEY":
            sw.save_gateway_key_dpapi(v, root=ROOT)
            continue
        if k == "ASR_API_KEY":
            sw.save_asr_key_dpapi(v, root=ROOT)
            continue
        lines.append(f"{k}={v}")
    lines.append("# GATEWAY_API_KEY is encrypted via Windows DPAPI in .gateway_key.dpapi")
    lines.append("# ASR_API_KEY is encrypted via Windows DPAPI in .asr_key.dpapi")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_prefs() -> dict[str, Any]:
    defaults = {
        "acoustic_mode": "auto",
        "vad_rms": 340.0,
        "neural_vad": True,
        "voiceprint_enabled": True,
        "fast_lane_enabled": True,
        "uia_risk_guard": True,
        "typing_gate": True,
        "window_context_enabled": True,
        "tts_enabled": False,
        "dry_run": False,
    }
    if PREFS_PATH.is_file():
        try:
            defaults.update(json.loads(PREFS_PATH.read_text(encoding="utf-8-sig")))
        except Exception:
            pass
    return defaults


def save_prefs(data: dict[str, Any]) -> None:
    PREFS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_settings_toml() -> dict[str, Any]:
    if not SETTINGS_PATH.is_file():
        return {}
    return tomllib.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, list):
        inner = ", ".join(json.dumps(str(x), ensure_ascii=False) for x in val)
        return f"[{inner}]"
    return json.dumps(str(val), ensure_ascii=False)


def update_settings_toml(updates: dict[tuple[str, str], Any]) -> None:
    """Update specific (section, key) values in settings.toml while preserving all comments and layout."""
    lines = SETTINGS_PATH.read_text(encoding="utf-8-sig").splitlines()
    cur_sec = ""
    applied: set[tuple[str, str]] = set()
    out: list[str] = []
    sec_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    kv_re = re.compile(r"^(\s*)([A-Za-z0-9_]+)(\s*=\s*)([^#\r\n]*?)(\s*(?:#.*)?)$")

    for line in lines:
        m_sec = sec_re.match(line)
        if m_sec:
            cur_sec = m_sec.group(1).strip()
            out.append(line)
            continue
        m_kv = kv_re.match(line)
        if m_kv and (cur_sec, m_kv.group(2)) in updates:
            key = m_kv.group(2)
            val_str = _toml_val(updates[(cur_sec, key)])
            comment = m_kv.group(5) or ""
            out.append(f"{m_kv.group(1)}{key}{m_kv.group(3)}{val_str}{comment}")
            applied.add((cur_sec, key))
        else:
            out.append(line)

    # Append any key not yet present in its existing section
    missing_by_sec: dict[str, list[tuple[str, Any]]] = {}
    for (sec, key), val in updates.items():
        if (sec, key) not in applied:
            missing_by_sec.setdefault(sec, []).append((key, val))
    if missing_by_sec:
        final_out: list[str] = []
        cur_sec = ""
        inserted_secs: set[str] = set()
        for line in out:
            m_sec = sec_re.match(line)
            if m_sec:
                if cur_sec in missing_by_sec and cur_sec not in inserted_secs:
                    for k, v in missing_by_sec[cur_sec]:
                        final_out.append(f"{k} = {_toml_val(v)}")
                    inserted_secs.add(cur_sec)
                cur_sec = m_sec.group(1).strip()
            final_out.append(line)
        if cur_sec in missing_by_sec and cur_sec not in inserted_secs:
            for k, v in missing_by_sec[cur_sec]:
                final_out.append(f"{k} = {_toml_val(v)}")
            inserted_secs.add(cur_sec)
        for sec, items in missing_by_sec.items():
            if sec not in inserted_secs:
                final_out.append(f"\n[{sec}]")
                for k, v in items:
                    final_out.append(f"{k} = {_toml_val(v)}")
        out = final_out

    SETTINGS_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# HTTP Helpers for Local Bridge
# ---------------------------------------------------------------------------

def _http_json(method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 1.2) -> dict[str, Any] | None:
    url = f"{BRIDGE_URL}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _kill_existing_sayhand() -> None:
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            [
                "powershell", "-NoProfile", "-Command",
                (
                    "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and ($_.Name -eq 'sayhand.exe' -or ($_.Name -match '^python' -and $_.CommandLine -match 'voiceisle_bridge')) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
                    f"Get-NetTCPConnection -LocalPort {BRIDGE_PORT} -State Listen -ErrorAction SilentlyContinue | ForEach-Object {{ Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }}"
                ),
            ],
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def _list_windows_mics() -> list[str]:
    try:
        proc = subprocess.run(
            [str(SAYHAND_EXE), "check"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=0x08000000,
            timeout=5,
        )
        mics = ["（使用 Windows 默认麦克风）"]
        for line in proc.stdout.splitlines():
            s = line.strip()
            if s.startswith("可用："):
                name = s[3:].split("（", 1)[0].strip()
                if name and name not in mics:
                    mics.append(name)
        return mics
    except Exception:
        return ["（使用 Windows 默认麦克风）"]


# ---------------------------------------------------------------------------
# Custom Anti-Aliased Modern Widgets (Toggle Switch, Pill Button, Waveform)
# ---------------------------------------------------------------------------

class PillToggle(tk.Canvas):
    """Sleek iOS/macOS style rounded pill toggle switch."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        value: bool = True,
        on_change: Callable[[bool], None] | None = None,
        bg: str = C_CARD,
        active_color: str = C_CYAN,
        width: int = 44,
        height: int = 24,
    ) -> None:
        super().__init__(master, width=width, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._val = bool(value)
        self._cb = on_change
        self._cw = width
        self._ch = height
        self._active = active_color
        self.bind("<Button-1>", self._toggle)
        self._draw()

    @property
    def value(self) -> bool:
        return self._val

    def set(self, val: bool, *, trigger: bool = False) -> None:
        self._val = bool(val)
        self._draw()
        if trigger and self._cb:
            self._cb(self._val)

    def _toggle(self, _ev=None) -> None:
        self._val = not self._val
        self._draw()
        if self._cb:
            self._cb(self._val)

    def _draw(self) -> None:
        self.delete("all")
        w, h = self._cw, self._ch
        r = h // 2
        track = self._active if self._val else "#2A3650"
        # Pill track
        self.create_oval(1, 1, h - 1, h - 1, fill=track, outline="")
        self.create_oval(w - h + 1, 1, w - 1, h - 1, fill=track, outline="")
        self.create_rectangle(r, 1, w - r, h - 1, fill=track, outline="")
        # Knob
        pad = max(3, h // 8)
        d = h - pad * 2
        kx = (w - pad - d) if self._val else pad
        self.create_oval(kx, pad, kx + d, pad + d, fill="#FFFFFF", outline="")


class RoundedButton(tk.Canvas):
    """Crisp flat rounded button with smooth hover highlight."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        text: str,
        command: Callable[[], None],
        bg_outer: str = C_CARD,
        fill: str = C_BLUE,
        hover: str = C_BLUE_HOV,
        fg: str = "#FFFFFF",
        width: int = 110,
        height: int = 34,
        radius: int = 10,
        font_size: int = 10,
        bold: bool = True,
        outline: str = "",
    ) -> None:
        super().__init__(master, width=width, height=height, bg=bg_outer, highlightthickness=0, bd=0, cursor="hand2")
        self._text = text
        self._cmd = command
        self._fill = fill
        self._hover = hover
        self._fg = fg
        self._cw = width
        self._ch = height
        self._r = radius
        self._font = (FONT_UI, font_size, "bold" if bold else "normal")
        self._outline = outline
        self._is_hover = False
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Button-1>", lambda _e: self._cmd())
        self._draw()

    def configure_style(self, *, text: str | None = None, fill: str | None = None, hover: str | None = None, fg: str | None = None, outline: str | None = None) -> None:
        if text is not None:
            self._text = text
        if fill is not None:
            self._fill = fill
        if hover is not None:
            self._hover = hover
        if fg is not None:
            self._fg = fg
        if outline is not None:
            self._outline = outline
        self._draw()

    def _set_hover(self, hov: bool) -> None:
        self._is_hover = hov
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        w, h, r = self._cw, self._ch, min(self._r, self._ch // 2)
        col = self._hover if self._is_hover else self._fill
        pts = [
            r, 1, w - r, 1, w - 1, 1, w - 1, r,
            w - 1, h - r, w - 1, h - 1, w - r, h - 1,
            r, h - 1, 1, h - 1, 1, h - r, 1, r, 1, 1,
        ]
        self.create_polygon(pts, smooth=True, fill=col, outline=self._outline or col, width=1)
        self.create_text(w // 2, h // 2, text=self._text, fill=self._fg, font=self._font)


class WaveformMeter(tk.Canvas):
    """Animated 7-bar live audio level visualizer."""

    def __init__(self, master: tk.Misc, *, width: int = 58, height: int = 28, bg: str = C_CARD) -> None:
        super().__init__(master, width=width, height=height, bg=bg, highlightthickness=0, bd=0)
        self._cw = width
        self._ch = height
        self._bars = [0.15] * 7
        self._weights = [0.45, 0.72, 0.95, 1.0, 0.88, 0.68, 0.42]
        self._phase = 0.0
        self.draw_level(0.0, active=False, color=C_MUTED)

    def draw_level(self, level: float, *, active: bool, color: str) -> None:
        self.delete("all")
        self._phase += 0.42
        n = len(self._bars)
        gap = max(3, self._cw // 18)
        bw = max(3, (self._cw - (n - 1) * gap) // n)
        x0 = (self._cw - (n * bw + (n - 1) * gap)) // 2
        cy = self._ch // 2
        for i in range(n):
            if active:
                wobble = 0.14 * abs(((self._phase + i * 0.7) % 2.0) - 1.0)
                target = min(1.0, max(0.18, level * self._weights[i] * 1.45 + wobble))
            else:
                target = 0.16
            self._bars[i] = self._bars[i] * 0.55 + target * 0.45
            bh = max(4, int(self._bars[i] * (self._ch - 4)))
            x = x0 + i * (bw + gap)
            y1, y2 = cy - bh // 2, cy + bh // 2
            self.create_rectangle(x, y1, x + bw, y2, fill=color, outline="")


class PillSlider(tk.Canvas):
    """Sleek modern horizontal slider with cyan progress fill and smooth circular knob."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        from_: float = 240.0,
        to: float = 900.0,
        step: float = 20.0,
        value: float = 460.0,
        on_slide: Callable[[float], None] | None = None,
        on_commit: Callable[[float], None] | None = None,
        bg: str = C_CARD,
        height: int = 28,
    ) -> None:
        super().__init__(master, height=height, bg=bg, highlightthickness=0, bd=0, cursor="hand2")
        self._min = float(from_)
        self._max = float(to)
        self._step = float(step)
        self._val = float(value)
        self._on_slide = on_slide
        self._on_commit = on_commit
        self._ch = height
        self.bind("<Configure>", lambda _e: self._draw())
        self.bind("<Button-1>", self._on_pointer)
        self.bind("<B1-Motion>", self._on_pointer)
        self.bind("<ButtonRelease-1>", self._on_release)

    def get(self) -> float:
        return self._val

    def set(self, val: float) -> None:
        self._val = max(self._min, min(self._max, float(val)))
        self._draw()

    def _x_to_val(self, x: float) -> float:
        w = max(40, self.winfo_width())
        r = max(6, self._ch // 3)
        usable = max(1, w - 2 * r)
        frac = max(0.0, min(1.0, (x - r) / usable))
        raw = self._min + frac * (self._max - self._min)
        if self._step > 0:
            raw = round(raw / self._step) * self._step
        return max(self._min, min(self._max, raw))

    def _on_pointer(self, ev: tk.Event) -> None:
        nv = self._x_to_val(ev.x)
        if nv != self._val:
            self._val = nv
            self._draw()
            if self._on_slide:
                self._on_slide(self._val)

    def _on_release(self, ev: tk.Event) -> None:
        self._val = self._x_to_val(ev.x)
        self._draw()
        if self._on_slide:
            self._on_slide(self._val)
        if self._on_commit:
            self._on_commit(self._val)

    def _draw(self) -> None:
        self.delete("all")
        w = max(60, self.winfo_width())
        h = self._ch
        cy = h // 2
        kr = max(6, int(h * 0.34))
        tr = max(3, int(h * 0.14))
        x_start = kr
        x_end = w - kr
        frac = (self._val - self._min) / max(1e-6, self._max - self._min)
        kx = x_start + frac * (x_end - x_start)

        # Background track
        self.create_oval(x_start - tr, cy - tr, x_start + tr, cy + tr, fill="#22304C", outline="")
        self.create_oval(x_end - tr, cy - tr, x_end + tr, cy + tr, fill="#22304C", outline="")
        self.create_rectangle(x_start, cy - tr, x_end, cy + tr, fill="#22304C", outline="")
        # Active cyan track
        self.create_oval(x_start - tr, cy - tr, x_start + tr, cy + tr, fill=C_CYAN, outline="")
        self.create_rectangle(x_start, cy - tr, kx, cy + tr, fill=C_CYAN, outline="")
        # Outer halo + crisp white knob
        self.create_oval(kx - kr - 1, cy - kr - 1, kx + kr + 1, cy + kr + 1, fill=C_CYAN, outline="")
        self.create_oval(kx - kr + 1, cy - kr + 1, kx + kr - 1, cy + kr - 1, fill="#FFFFFF", outline="")


# ---------------------------------------------------------------------------
# Main Application — 声屿 · VoiceIsle Control Center + Floating Island
# ---------------------------------------------------------------------------

class VoiceIsleApp:
    def __init__(self, *, auto_start: bool = True, start_mini: bool = False) -> None:
        self.root = tk.Tk()
        self.root.title("声屿 · VoiceIsle")
        self.root.configure(bg=C_BG)
        self.root.overrideredirect(True)  # Frameless sleek dark glass window!
        self.root.attributes("-topmost", False)

        # Auto-detect Windows DPI scaling (e.g. 2.0 on 3200x2000 @ 200%) so layout is crisp at any DPI!
        try:
            self.dpi_scale = max(1.0, min(2.5, float(self.root.winfo_fpixels("1i")) / 96.0))
        except Exception:
            self.dpi_scale = 1.0

        # Load crisp app icon
        self._logo_tk: ImageTk.PhotoImage | None = None
        if ICO_PATH.is_file():
            try:
                self.root.iconbitmap(str(ICO_PATH))
            except Exception:
                pass
        if LOGO_PATH.is_file():
            try:
                ls = self._px(30)
                pil_logo = Image.open(LOGO_PATH).resize((ls, ls), Image.Resampling.LANCZOS)
                self._logo_tk = ImageTk.PhotoImage(pil_logo)
            except Exception:
                pass

        # State
        self.settings = load_settings_toml()
        self.env_map = load_env_map()
        self.prefs = load_prefs()
        self.active_provider: str = (self.settings.get("model") or {}).get("provider", "gateway_pro")
        self.dry_run: bool = bool(self.prefs.get("dry_run", False))
        self.is_mini: bool = start_mini
        self.current_tab: str = "home"

        # Subprocesses & Win32 Process Job / Focus Handback
        self._bridge_proc: subprocess.Popen | None = None
        self._sayhand_proc: subprocess.Popen | None = None
        self._child_job = sw.ChildProcessJob()
        self._focus_tracker = sw.FocusTracker()
        self._running: bool = False
        self._muted: bool = False
        self._status: dict[str, Any] = {}
        self._last_action_text: str = "就绪 · 点击启动或直接语音控制"
        self._last_heard_text: str = ""
        self._log_q: queue.Queue[str] = queue.Queue(maxsize=400)
        self._drag_off = (0, 0)
        self._alive = True

        # Single-instance listener
        self._start_single_instance_server()

        # Configure clean ttk styling for Combobox/Scale
        self._setup_ttk_styles()

        # Build Settings & Control Configuration Panel
        self.full_frame = tk.Frame(self.root, bg=C_BG, highlightbackground=C_BORDER, highlightthickness=1)
        self._build_full_ui()
        self.full_frame.pack(fill="both", expand=True)

        # Native Win32 Per-Pixel Alpha AI Dynamic Island + Bottom-Right System Tray
        self.island_tray = NativeIslandAndTray(
            dpi_scale=self.dpi_scale,
            icon_path=ICO_PATH,
            on_open_settings=lambda: self.root.after(0, self.show_settings_panel),
            on_toggle_engine=lambda: self.root.after(0, self.toggle_engine),
            on_toggle_mute=lambda: self.root.after(0, self.toggle_mute),
            on_emergency_stop=lambda: self.root.after(0, self.emergency_stop),
            on_exit=lambda: self.root.after(0, self.on_close),
        )

        # Position Settings Panel cleanly (or hide straight to Tray + Island if start_mini)
        self._position_settings_window()
        if self.is_mini:
            self.minimize_to_tray(initial=True)
        else:
            _apply_win11_dwm(self.root, border_hex=C_BORDER)
            sw.exclude_window_from_capture(sw.root_hwnd_of(self.root), exclude=True)

        # Start background status poller & log drain
        threading.Thread(target=self._status_poll_worker, daemon=True).start()
        self.root.after(120, self._ui_tick)

        if auto_start:
            self.root.after(280, self.start_engine)

    def _px(self, v: float) -> int:
        return max(1, int(round(v * self.dpi_scale)))

    # ---- Single Instance Server ----
    def _start_single_instance_server(self) -> None:
        def _srv():
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
                s.listen(4)
                while self._alive:
                    conn, _ = s.accept()
                    try:
                        data = conn.recv(64)
                        if b"SHOW" in data:
                            self.root.after(0, self.show_settings_panel)
                    finally:
                        conn.close()
            except Exception:
                pass
            finally:
                try:
                    s.close()
                except Exception:
                    pass

        threading.Thread(target=_srv, daemon=True).start()

    def _position_settings_window(self) -> None:
        scr_w = self.root.winfo_screenwidth()
        scr_h = self.root.winfo_screenheight()
        p = self._px
        w, h = p(500), p(712)
        x = scr_w - w - p(28)
        y = max(p(24), scr_h - h - p(72))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def show_settings_panel(self) -> None:
        """Restore the Settings Configuration Panel when user clicks the bottom-right System Tray icon."""
        self.is_mini = False
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.focus_force()
        _apply_win11_dwm(self.root, border_hex=C_BORDER)
        sw.exclude_window_from_capture(sw.root_hwnd_of(self.root), exclude=True)
        self.root.after(150, lambda: self.root.attributes("-topmost", False))

    def minimize_to_tray(self, *, initial: bool = False) -> None:
        """Hide Settings Panel cleanly into the bottom-right System Tray; ONLY the AI Dynamic Island stays visible."""
        self.is_mini = True
        self.root.withdraw()
        self.island_tray.set_island_visible(True)
        if not initial:
            self._focus_tracker.restore_external_focus()

    def _setup_ttk_styles(self) -> None:
        st = ttk.Style()
        st.theme_use("clam")
        st.configure(
            "Dark.TCombobox",
            fieldbackground=C_INPUT,
            background=C_CARD_ALT,
            foreground=C_TEXT,
            arrowcolor=C_CYAN,
            bordercolor=C_BORDER,
            lightcolor=C_BORDER,
            darkcolor=C_BORDER,
            selectbackground=C_INPUT,
            selectforeground=C_TEXT,
            padding=5,
        )
        st.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", C_INPUT), ("focus", C_INPUT), ("active", C_INPUT)],
            foreground=[("readonly", C_TEXT), ("focus", C_TEXT), ("active", C_TEXT)],
            background=[("readonly", C_CARD_ALT), ("active", C_BLUE)],
            selectbackground=[("readonly", C_INPUT), ("focus", C_INPUT)],
            selectforeground=[("readonly", C_TEXT), ("focus", C_TEXT)],
            bordercolor=[("focus", C_CYAN), ("readonly", C_BORDER)],
        )
        self.root.option_add("*TCombobox*Listbox.background", C_CARD)
        self.root.option_add("*TCombobox*Listbox.foreground", C_TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", C_BLUE)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#FFFFFF")
        self.root.option_add("*TCombobox*Listbox.font", (FONT_UI, 9))

    # ---- Drag Support ----
    def _bind_drag(self, widget: tk.Widget) -> None:
        widget.bind("<ButtonPress-1>", self._on_drag_start)
        widget.bind("<B1-Motion>", self._on_drag_move)

    def _on_drag_start(self, ev: tk.Event) -> None:
        self._drag_off = (ev.x_root - self.root.winfo_x(), ev.y_root - self.root.winfo_y())

    def _on_drag_move(self, ev: tk.Event) -> None:
        nx = ev.x_root - self._drag_off[0]
        ny = ev.y_root - self._drag_off[1]
        self.root.geometry(f"+{nx}+{ny}")

    # ---- Build Full Sleek Control Panel ----
    def _build_full_ui(self) -> None:
        p = self._px
        # 1) Minimalist Header Bar
        hdr = tk.Frame(self.full_frame, bg=C_BG, height=p(52))
        hdr.pack(fill="x", padx=p(16), pady=(p(12), p(6)))
        hdr.pack_propagate(False)
        self._bind_drag(hdr)

        left_h = tk.Frame(hdr, bg=C_BG)
        left_h.pack(side="left", fill="y")
        self._bind_drag(left_h)
        if self._logo_tk is not None:
            lb_logo = tk.Label(left_h, image=self._logo_tk, bg=C_BG)
            lb_logo.pack(side="left", padx=(0, p(10)))
            self._bind_drag(lb_logo)
        title_col = tk.Frame(left_h, bg=C_BG)
        title_col.pack(side="left")
        self._bind_drag(title_col)
        t1 = tk.Label(title_col, text="声屿 · VoiceIsle", fg=C_TEXT, bg=C_BG, font=(FONT_UI, 12, "bold"))
        t1.pack(anchor="w")
        self._bind_drag(t1)
        self.lbl_subhdr = tk.Label(title_col, text="全双工语音桌面智能体 · 极光灵动岛", fg=C_SUB, bg=C_BG, font=(FONT_UI, 8))
        self.lbl_subhdr.pack(anchor="w")
        self._bind_drag(self.lbl_subhdr)

        right_h = tk.Frame(hdr, bg=C_BG)
        right_h.pack(side="right", fill="y")

        def _hdr_icon(sym: str, tip_cmd: Callable[[], None], hov_fg: str = C_CYAN) -> tk.Label:
            b = tk.Label(right_h, text=sym, fg=C_SUB, bg=C_BG, font=(FONT_UI, 9), padx=p(8), pady=p(4), cursor="hand2")
            b.pack(side="left", padx=p(2))
            b.bind("<Enter>", lambda _e: b.config(fg=hov_fg, bg=C_CARD))
            b.bind("<Leave>", lambda _e: b.config(fg=C_SUB, bg=C_BG))
            b.bind("<Button-1>", lambda _e: tip_cmd())
            return b

        _hdr_icon("托盘灵动岛", self.minimize_to_tray, C_CYAN)
        _hdr_icon("—", self.minimize_to_tray, C_TEXT)
        _hdr_icon("✕", self.on_close, C_ROSE)

        # 2) Segmented Navigation Bar
        nav_wrap = tk.Frame(self.full_frame, bg=C_CARD, padx=p(4), pady=p(4))
        nav_wrap.pack(fill="x", padx=p(16), pady=(p(2), p(10)))
        self._tab_btns: dict[str, tk.Label] = {}
        tabs = [("home", "总览"), ("models", "模型与网关"), ("voice", "语音与操作"), ("logs", "运行日志")]
        for tid, label in tabs:
            b = tk.Label(
                nav_wrap,
                text=label,
                fg=C_SUB,
                bg=C_CARD,
                font=(FONT_UI, 9, "bold"),
                pady=p(6),
                cursor="hand2",
            )
            b.pack(side="left", expand=True, fill="x", padx=p(2))
            b.bind("<Button-1>", lambda _e, t=tid: self._switch_tab(t))
            self._tab_btns[tid] = b

        # 3) Tab Pages Container
        self.pages_wrap = tk.Frame(self.full_frame, bg=C_BG)
        self.pages_wrap.pack(fill="both", expand=True, padx=p(16), pady=(0, p(12)))

        self.pages: dict[str, tk.Frame] = {
            "home": tk.Frame(self.pages_wrap, bg=C_BG),
            "models": tk.Frame(self.pages_wrap, bg=C_BG),
            "voice": tk.Frame(self.pages_wrap, bg=C_BG),
            "logs": tk.Frame(self.pages_wrap, bg=C_BG),
        }
        self._build_tab_home(self.pages["home"])
        self._build_tab_models(self.pages["models"])
        self._build_tab_voice(self.pages["voice"])
        self._build_tab_logs(self.pages["logs"])
        self._switch_tab("home")

    def _switch_tab(self, tab_id: str) -> None:
        self.current_tab = tab_id
        for tid, frame in self.pages.items():
            if tid == tab_id:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        for tid, btn in self._tab_btns.items():
            if tid == tab_id:
                btn.config(bg=C_BLUE, fg="#FFFFFF")
            else:
                btn.config(bg=C_CARD, fg=C_SUB)

    # ---- Tab 1: Home / Dashboard ----
    def _build_tab_home(self, parent: tk.Frame) -> None:
        p = self._px
        # Hero Live Control Card
        hero = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(14), pady=p(14))
        hero.pack(fill="x", pady=(0, p(10)))

        top_row = tk.Frame(hero, bg=C_CARD)
        top_row.pack(fill="x")

        self.wave_full = WaveformMeter(top_row, width=p(64), height=p(32), bg=C_CARD)
        self.wave_full.pack(side="left", padx=(0, p(12)))

        st_col = tk.Frame(top_row, bg=C_CARD)
        st_col.pack(side="left", fill="x", expand=True)
        self.lbl_state = tk.Label(st_col, text="未启动", fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 11, "bold"), anchor="w")
        self.lbl_state.pack(fill="x")
        self.lbl_telemetry = tk.Label(st_col, text="等待连接本地智能桥接…", fg=C_SUB, bg=C_CARD, font=(FONT_MONO, 8), anchor="w")
        self.lbl_telemetry.pack(fill="x", pady=(p(2), 0))

        # Action Controls Row
        btn_row = tk.Frame(hero, bg=C_CARD)
        btn_row.pack(fill="x", pady=(p(14), 0))

        self.btn_start_stop = RoundedButton(
            btn_row, text="▶ 启动语音控制", command=self.toggle_engine,
            bg_outer=C_CARD, fill=C_GREEN, hover=C_GREEN_HOV, width=p(160), height=p(38), radius=p(10), font_size=10
        )
        self.btn_start_stop.pack(side="left")

        self.btn_mute = RoundedButton(
            btn_row, text="🎙 静音", command=self.toggle_mute,
            bg_outer=C_CARD, fill=C_CARD_ALT, hover="#253454", fg=C_TEXT, width=p(88), height=p(38), radius=p(10), font_size=9, outline=C_BORDER
        )
        self.btn_mute.pack(side="left", padx=(p(8), 0))

        self.btn_stop_now = RoundedButton(
            btn_row, text="■ 急停", command=self.emergency_stop,
            bg_outer=C_CARD, fill="#2A1622", hover="#421C30", fg=C_ROSE, width=p(76), height=p(38), radius=p(10), font_size=9, outline="#5A2238"
        )
        self.btn_stop_now.pack(side="left", padx=(p(8), 0))

        dry_wrap = tk.Frame(btn_row, bg=C_CARD)
        dry_wrap.pack(side="right")
        tk.Label(dry_wrap, text="演练", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8)).pack(side="left", padx=(0, p(5)))
        self.tog_dry = PillToggle(dry_wrap, value=self.dry_run, on_change=self._on_dry_toggle, bg=C_CARD, active_color=C_AMBER, width=p(40), height=p(22))
        self.tog_dry.pack(side="left")

        # Live Heard & Action Card
        live_card = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(14), pady=p(10))
        live_card.pack(fill="x", pady=(0, p(10)))

        r1 = tk.Frame(live_card, bg=C_CARD)
        r1.pack(fill="x")
        tk.Label(r1, text="听到", fg=C_CYAN, bg=C_CARD, font=(FONT_UI, 8, "bold"), width=4, anchor="w").pack(side="left")
        self.lbl_heard = tk.Label(r1, text="已就绪 · 直接说出你想让电脑做的事", fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9), anchor="w")
        self.lbl_heard.pack(side="left", fill="x", expand=True)

        r2 = tk.Frame(live_card, bg=C_CARD)
        r2.pack(fill="x", pady=(p(6), 0))
        tk.Label(r2, text="动作", fg=C_INDIGO, bg=C_CARD, font=(FONT_UI, 8, "bold"), width=4, anchor="w").pack(side="left")
        self.lbl_action = tk.Label(r2, text=self._last_action_text, fg=C_SUB, bg=C_CARD, font=(FONT_UI, 9), anchor="w")
        self.lbl_action.pack(side="left", fill="x", expand=True)

        # Quick Mode Selector (2x2 Preset Cards)
        tk.Label(parent, text="运行档位（一键切换，自有网关 + 自定义 ASR 语音接口）", fg=C_SUB, bg=C_BG, font=(FONT_UI, 8, "bold")).pack(anchor="w", pady=(p(2), p(6)))
        grid = tk.Frame(parent, bg=C_BG)
        grid.pack(fill="x", pady=(0, p(10)))
        grid.columnconfigure(0, weight=1, uniform="preset_col")
        grid.columnconfigure(1, weight=1, uniform="preset_col")

        presets = [
            ("gateway_pro", "⚡ 主力平衡 (Pro)", "DeepSeek v4.1 · 规划/红圈升 Kimi"),
            ("gateway_fast", "🚀 零点数极速 (Fast)", "x0.00 免费 Flash · 复杂升 Kimi"),
            ("gateway_kimi", "🎯 亚像素精准 (Kimi)", "全程 Kimi K3.2 · 1.1px 高精"),
            ("gateway_ptt", "🎙 按住 F8 说话", "按键录音 · 零环境音干扰"),
        ]
        self._preset_cards: dict[str, tuple[tk.Frame, tk.Label, tk.Label]] = {}
        for idx, (pid, title, desc) in enumerate(presets):
            r, c = divmod(idx, 2)
            card = tk.Frame(grid, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(11), pady=p(9), cursor="hand2")
            card.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else p(5), p(5) if c == 0 else 0), pady=(0 if r == 0 else p(6), 0))
            lt = tk.Label(card, text=title, fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9, "bold"), anchor="w", cursor="hand2")
            lt.pack(fill="x")
            ld = tk.Label(card, text=desc, fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8), anchor="w", cursor="hand2")
            ld.pack(fill="x", pady=(p(2), 0))
            for w in (card, lt, ld):
                w.bind("<Button-1>", lambda _e, p=pid: self._select_preset(p))
            self._preset_cards[pid] = (card, lt, ld)
        self._highlight_preset_cards()

        # Quick Text Command Input Bar
        cmd_box = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(10), pady=p(8))
        cmd_box.pack(fill="x", pady=(0, p(8)))
        self._cmd_placeholder = "输入文字指令回车直接执行…"
        self._cmd_has_ph = True
        self.ent_cmd = tk.Entry(
            cmd_box, bg=C_INPUT, fg=C_MUTED, insertbackground=C_CYAN, relief="flat",
            font=(FONT_UI, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN
        )
        self.ent_cmd.pack(side="left", fill="x", expand=True, ipady=p(5), padx=(0, p(8)))
        self.ent_cmd.insert(0, self._cmd_placeholder)
        self.ent_cmd.bind("<FocusIn>", self._on_cmd_focus_in)
        self.ent_cmd.bind("<FocusOut>", self._on_cmd_focus_out)
        self.ent_cmd.bind("<Return>", lambda _e: self._send_text_command())
        RoundedButton(
            cmd_box, text="发送指令", command=self._send_text_command,
            bg_outer=C_CARD, fill=C_BLUE, hover=C_BLUE_HOV, width=p(84), height=p(34), radius=p(8), font_size=9
        ).pack(side="right")

        # Footer Hotkey Hints
        tk.Label(
            parent,
            text="快捷键：Esc×2 急停  ·  Ctrl+Alt+Shift+F9 开关  ·  Ctrl+Alt+Shift+Enter 确认  ·  动鼠标自动暂停",
            fg=C_MUTED, bg=C_BG, font=(FONT_UI, 7),
        ).pack(side="bottom", pady=(p(2), 0))

    def _highlight_preset_cards(self) -> None:
        for pid, (card, lt, ld) in self._preset_cards.items():
            if pid == self.active_provider:
                card.config(bg="#172542", highlightbackground=C_CYAN, highlightthickness=2)
                lt.config(bg="#172542", fg=C_CYAN)
                ld.config(bg="#172542", fg=C_TEXT)
            else:
                card.config(bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1)
                lt.config(bg=C_CARD, fg=C_TEXT)
                ld.config(bg=C_CARD, fg=C_SUB)

    def _select_preset(self, pid: str) -> None:
        if pid == self.active_provider and self._running:
            return
        self.active_provider = pid
        self._highlight_preset_cards()
        update_settings_toml({("model", "provider"): pid})
        self.settings = load_settings_toml()
        self._sync_settings_widgets()
        self._append_log(f"[UI] 切换运行档位 -> {pid}")
        if self._running:
            self.restart_engine()

    # ---- Tab 2: Models & Gateway Settings ----
    def _build_tab_models(self, parent: tk.Frame) -> None:
        p = self._px
        card = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(14), pady=p(10))
        card.pack(fill="both", expand=True)

        def _row_label(txt: str, top_pad: int = 6) -> tk.Label:
            lb = tk.Label(card, text=txt, fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w")
            lb.pack(fill="x", pady=(p(top_pad), p(2)))
            return lb

        # Primary Model selector + Fetch Live Gateway Models
        m_hdr = tk.Frame(card, bg=C_CARD)
        m_hdr.pack(fill="x", pady=(p(1), p(2)))
        tk.Label(m_hdr, text="主力视觉模型（路由策略或指定网关模型）", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold")).pack(side="left")
        btn_fetch = tk.Label(m_hdr, text="🔄 拉取网关列表", fg=C_CYAN, bg=C_CARD, font=(FONT_UI, 8), cursor="hand2")
        btn_fetch.pack(side="right")
        btn_fetch.bind("<Button-1>", lambda _e: self._fetch_gateway_models())

        self.var_model = tk.StringVar()
        self.cmb_model = ttk.Combobox(
            card, textvariable=self.var_model, style="Dark.TCombobox", font=(FONT_MONO, 9),
            values=[
                "gateway-pro",
                "gateway-fast",
                "gateway-kimi",
                "gpt-4.1",
                "deepseek-v4.1-flash",
                "kimi-k3.2-flash",
                "glm-5.4",
                "qwen4-max",
            ],
        )
        self.cmb_model.pack(fill="x")

        # Effort + Screenshot Resolution (2 columns)
        two = tk.Frame(card, bg=C_CARD)
        two.pack(fill="x", pady=(p(6), 0))
        two.columnconfigure(0, weight=1)
        two.columnconfigure(1, weight=1)

        c0 = tk.Frame(two, bg=C_CARD)
        c0.grid(row=0, column=0, sticky="ew", padx=(0, p(6)))
        tk.Label(c0, text="推理强度 (effort)", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.var_effort = tk.StringVar()
        self.cmb_effort = ttk.Combobox(c0, textvariable=self.var_effort, style="Dark.TCombobox", state="readonly", values=["none", "low", "medium", "high"], font=(FONT_MONO, 9))
        self.cmb_effort.pack(fill="x")

        c1 = tk.Frame(two, bg=C_CARD)
        c1.grid(row=0, column=1, sticky="ew", padx=(p(6), 0))
        tk.Label(c1, text="截图清晰度", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.var_res = tk.StringVar()
        self.cmb_res = ttk.Combobox(c1, textvariable=self.var_res, style="Dark.TCombobox", state="readonly", values=["14px 原生高清 (0·推荐)", "720p (720)", "600p (600)"], font=(FONT_UI, 9))
        self.cmb_res.pack(fill="x")

        # Toggles: show_press, quick, live Win32 focus context
        t_row1 = tk.Frame(card, bg=C_CARD)
        t_row1.pack(fill="x", pady=(p(8), p(2)))
        tk.Label(t_row1, text="点偏自动红圈放大纠偏 (show_press)", fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9)).pack(side="left")
        self.tog_show_press = PillToggle(t_row1, value=True, bg=C_CARD, width=p(42), height=p(22))
        self.tog_show_press.pack(side="right")

        t_row2 = tk.Frame(card, bg=C_CARD)
        t_row2.pack(fill="x", pady=p(2))
        tk.Label(t_row2, text="纯文字快车道抢跑开程序 (quick)", fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9)).pack(side="left")
        self.tog_quick = PillToggle(t_row2, value=True, bg=C_CARD, width=p(42), height=p(22))
        self.tog_quick.pack(side="right")

        t_row4 = tk.Frame(card, bg=C_CARD)
        t_row4.pack(fill="x", pady=p(2))
        tk.Label(t_row4, text="注入实时 Windows 焦点窗口上下文（热生效）", fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9)).pack(side="left")
        self.tog_win_ctx = PillToggle(t_row4, value=True, on_change=lambda _v: self._push_live_prefs(), bg=C_CARD, active_color=C_INDIGO, width=p(42), height=p(22))
        self.tog_win_ctx.pack(side="right")

        # Gateway URL & Key
        _row_label("自有网关地址 (VOICEISLE_GATEWAY_URL)", 6)
        self.ent_gw_url = tk.Entry(card, bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        self.ent_gw_url.pack(fill="x", ipady=p(4))

        _row_label("自有网关 API Key (Windows DPAPI 加密保存，不落明文)", 5)
        key_row = tk.Frame(card, bg=C_CARD)
        key_row.pack(fill="x")
        self._key_hidden = True
        self.ent_gw_key = tk.Entry(key_row, show="•", bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        self.ent_gw_key.pack(side="left", fill="x", expand=True, ipady=p(4), padx=(0, p(6)))
        self.btn_eye = tk.Label(key_row, text="显示", fg=C_CYAN, bg=C_CARD_ALT, font=(FONT_UI, 8), padx=p(10), pady=p(4), cursor="hand2")
        self.btn_eye.pack(side="right")
        self.btn_eye.bind("<Button-1>", lambda _e: self._toggle_key_mask())

        # Custom ASR Interface Section (Bring Your Own Whisper / SenseVoice / Local / WebSocket ASR)
        asr_sep = tk.Frame(card, bg=C_BORDER, height=1)
        asr_sep.pack(fill="x", pady=(p(8), p(5)))

        asr_two = tk.Frame(card, bg=C_CARD)
        asr_two.pack(fill="x")
        asr_two.columnconfigure(0, weight=2)
        asr_two.columnconfigure(1, weight=1)

        ac0 = tk.Frame(asr_two, bg=C_CARD)
        ac0.grid(row=0, column=0, sticky="ew", padx=(0, p(6)))
        tk.Label(ac0, text="ASR 接口地址 (HTTP/WS · 自定义语音模型)", fg=C_CYAN, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.ent_asr_url = tk.Entry(ac0, bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 8), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        self.ent_asr_url.pack(fill="x", ipady=p(4))

        ac1 = tk.Frame(asr_two, bg=C_CARD)
        ac1.grid(row=0, column=1, sticky="ew", padx=(p(6), 0))
        tk.Label(ac1, text="ASR 模型名", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.ent_asr_model = tk.Entry(ac1, bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 8), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        self.ent_asr_model.pack(fill="x", ipady=p(4))

        _row_label("ASR API Key (可选，本地无鉴权 Whisper/SenseVoice 可留空，DPAPI 加密)", 5)
        self.ent_asr_key = tk.Entry(card, show="•", bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        self.ent_asr_key.pack(fill="x", ipady=p(4))

        # Bottom Save Button
        save_row = tk.Frame(card, bg=C_CARD)
        save_row.pack(side="bottom", fill="x", pady=(p(10), 0))
        RoundedButton(
            save_row, text="💾 保存并热重启生效", command=self._save_all_settings,
            bg_outer=C_CARD, fill=C_BLUE, hover=C_BLUE_HOV, width=p(190), height=p(36), radius=p(10), font_size=9
        ).pack(side="right")
        RoundedButton(
            save_row, text="清除模型冷却", command=self._clear_cooldowns,
            bg_outer=C_CARD, fill=C_CARD_ALT, hover="#253454", fg=C_SUB, width=p(120), height=p(36), radius=p(10), font_size=9, outline=C_BORDER
        ).pack(side="left")

    # ---- Tab 3: Voice (FireRedVAD + ERes2NetV2 Voiceprint + Native TTS) & Safety ----
    def _build_tab_voice(self, parent: tk.Frame) -> None:
        p = self._px
        card = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(14), pady=p(10))
        card.pack(fill="both", expand=True)

        # Personal Voiceprint Card (StarDive ERes2NetV2 192-dim)
        vp_box = tk.Frame(card, bg=C_CARD_ALT, highlightbackground=C_BORDER, highlightthickness=1, padx=p(10), pady=p(8))
        vp_box.pack(fill="x", pady=(0, p(6)))

        vp_top = tk.Frame(vp_box, bg=C_CARD_ALT)
        vp_top.pack(fill="x")
        tk.Label(vp_top, text="🎙 个人声纹锁（ERes2NetV2 · 仅响应本人声音）", fg=C_TEXT, bg=C_CARD_ALT, font=(FONT_UI, 9, "bold")).pack(side="left")
        self.tog_voiceprint = PillToggle(vp_top, value=True, on_change=lambda _v: self._push_live_prefs(), bg=C_CARD_ALT, active_color=C_GREEN, width=p(44), height=p(22))
        self.tog_voiceprint.pack(side="right")

        vp_bot = tk.Frame(vp_box, bg=C_CARD_ALT)
        vp_bot.pack(fill="x", pady=(p(6), 0))
        self.lbl_vp_status = tk.Label(vp_bot, text="未录入声纹 · 录制 8 秒后防旁人/视频误触", fg=C_SUB, bg=C_CARD_ALT, font=(FONT_UI, 8), anchor="w")
        self.lbl_vp_status.pack(side="left", fill="x", expand=True)
        self.btn_vp_clear = tk.Label(vp_bot, text="清除", fg=C_MUTED, bg=C_CARD_ALT, font=(FONT_UI, 8), padx=p(6), cursor="hand2")
        self.btn_vp_clear.pack(side="right")
        self.btn_vp_clear.bind("<Button-1>", lambda _e: self._clear_voiceprint())
        self.btn_vp_enroll = RoundedButton(
            vp_bot, text="录制 8 秒声纹", command=self._enroll_voiceprint,
            bg_outer=C_CARD_ALT, fill=C_BLUE, hover=C_BLUE_HOV, width=p(104), height=p(28), radius=p(7), font_size=8
        )
        self.btn_vp_enroll.pack(side="right", padx=(p(6), p(2)))
        self._vp_enrolling = False

        # Live Hot Toggles
        def _toggle_row(label: str, cb: Callable[[bool], None] | None = None, active: str = C_CYAN) -> PillToggle:
            r = tk.Frame(card, bg=C_CARD)
            r.pack(fill="x", pady=p(2))
            tk.Label(r, text=label, fg=C_TEXT, bg=C_CARD, font=(FONT_UI, 9)).pack(side="left")
            t = PillToggle(r, value=True, on_change=cb, bg=C_CARD, active_color=active, width=p(44), height=p(21))
            t.pack(side="right")
            return t

        self.tog_neural_vad = _toggle_row("神经网络人声检测 FireRedVAD（含锁屏停麦）", lambda _v: self._push_live_prefs(), C_CYAN)
        self.tog_fast_lane = _toggle_row("1ms 本地快车道（滚屏/切标签/刷新零延迟）", lambda _v: self._push_live_prefs(), C_GREEN)
        self.tog_uia_guard = _toggle_row("50ms 本地 UIA 高危防误触（付款/删库/密码框）", lambda _v: self._push_live_prefs(), C_GREEN)
        self.tog_tts = _toggle_row("Windows 原生语音朗读回复 TTS（实时生效）", lambda _v: self._push_live_prefs(), C_AMBER)
        self.tog_typing_gate = _toggle_row("打字敲键盘自动静音 1.35 秒（实时生效）", lambda _v: self._push_live_prefs(), C_CYAN)
        self.tog_ask_first = _toggle_row("发消息 / 删除 / 付款前二次确认 (ask_first)", active=C_GREEN)
        self.tog_stop_bar = _toggle_row("额外显示内核独立顶栏（默认关，防双灵动岛）", active=C_INDIGO)

        # Feature #5: 3-Mode Acoustic Environment Calibration Pills (Quiet / Auto / Nearfield)
        ac_hdr = tk.Frame(card, bg=C_CARD)
        ac_hdr.pack(fill="x", pady=(p(6), p(3)))
        tk.Label(ac_hdr, text="声学环境预设（自动底噪校准 · 实时生效）", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold")).pack(side="left")

        ac_bar = tk.Frame(card, bg=C_INPUT, padx=p(3), pady=p(3), highlightbackground=C_BORDER, highlightthickness=1)
        ac_bar.pack(fill="x", pady=(0, p(6)))
        self._acoustic_mode: str = str(self.prefs.get("acoustic_mode", "auto"))
        self._ac_btns: dict[str, tk.Label] = {}
        for mid, mlabel in (("quiet", "🌙 安静房间"), ("auto", "✨ 自动自适应"), ("nearfield", "🔊 嘈杂近场")):
            b = tk.Label(ac_bar, text=mlabel, fg=C_SUB, bg=C_INPUT, font=(FONT_UI, 8, "bold"), pady=p(5), cursor="hand2")
            b.pack(side="left", expand=True, fill="x", padx=p(2))
            b.bind("<Button-1>", lambda _e, m=mid: self._select_acoustic_mode(m))
            self._ac_btns[mid] = b

        # Mouse Speed + Microphone
        two = tk.Frame(card, bg=C_CARD)
        two.pack(fill="x", pady=(p(2), 0))
        two.columnconfigure(0, weight=1)
        two.columnconfigure(1, weight=2)

        c0 = tk.Frame(two, bg=C_CARD)
        c0.grid(row=0, column=0, sticky="ew", padx=(0, p(6)))
        tk.Label(c0, text="虚拟光标速度", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.var_speed = tk.StringVar()
        self.cmb_speed = ttk.Combobox(c0, textvariable=self.var_speed, style="Dark.TCombobox", state="readonly", values=["fast", "balanced", "deliberate"], font=(FONT_MONO, 9))
        self.cmb_speed.pack(fill="x")

        c1 = tk.Frame(two, bg=C_CARD)
        c1.grid(row=0, column=1, sticky="ew", padx=(p(6), 0))
        tk.Label(c1, text="麦克风设备", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold"), anchor="w").pack(fill="x", pady=(0, p(2)))
        self.var_mic = tk.StringVar()
        self.cmb_mic = ttk.Combobox(c1, textvariable=self.var_mic, style="Dark.TCombobox", state="readonly", values=_list_windows_mics(), font=(FONT_UI, 8))
        self.cmb_mic.pack(fill="x")

        # Bottom Actions
        bot = tk.Frame(card, bg=C_CARD)
        bot.pack(side="bottom", fill="x", pady=(p(8), 0))
        RoundedButton(
            bot, text="📌 应用备忘", command=self._open_app_notes_dialog,
            bg_outer=C_CARD, fill=C_CARD_ALT, hover="#253454", fg=C_CYAN, width=p(100), height=p(34), radius=p(9), font_size=9, outline=C_BORDER
        ).pack(side="left")
        RoundedButton(
            bot, text="📝 system.md", command=self._open_system_prompt,
            bg_outer=C_CARD, fill=C_CARD_ALT, hover="#253454", fg=C_TEXT, width=p(108), height=p(34), radius=p(9), font_size=9, outline=C_BORDER
        ).pack(side="left", padx=(p(6), 0))
        RoundedButton(
            bot, text="📂", command=lambda: os.startfile(str(ROOT)),
            bg_outer=C_CARD, fill=C_CARD_ALT, hover="#253454", fg=C_SUB, width=p(38), height=p(34), radius=p(9), font_size=9, outline=C_BORDER
        ).pack(side="left", padx=(p(6), 0))
        RoundedButton(
            bot, text="💾 保存并生效", command=self._save_all_settings,
            bg_outer=C_CARD, fill=C_BLUE, hover=C_BLUE_HOV, width=p(126), height=p(34), radius=p(9), font_size=9
        ).pack(side="right")

        self._sync_settings_widgets()

    # ---- Tab 4: Live Logs ----
    def _build_tab_logs(self, parent: tk.Frame) -> None:
        p = self._px
        card = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1, padx=p(10), pady=p(10))
        card.pack(fill="both", expand=True)

        bar = tk.Frame(card, bg=C_CARD)
        bar.pack(fill="x", pady=(0, p(6)))
        tk.Label(bar, text="实时运行与桥接日志", fg=C_SUB, bg=C_CARD, font=(FONT_UI, 8, "bold")).pack(side="left")
        b_dir = tk.Label(bar, text="📂 打开 logs 目录", fg=C_CYAN, bg=C_CARD, font=(FONT_UI, 8), cursor="hand2")
        b_dir.pack(side="right", padx=(p(8), 0))
        b_dir.bind("<Button-1>", lambda _e: os.startfile(str(ROOT / "logs")))
        b_clr = tk.Label(bar, text="清空显示", fg=C_MUTED, bg=C_CARD, font=(FONT_UI, 8), cursor="hand2")
        b_clr.pack(side="right")
        b_clr.bind("<Button-1>", lambda _e: self._clear_log_box())

        self.txt_logs = tk.Text(
            card, bg=C_INPUT, fg="#CBD5E1", font=(FONT_MONO, 8),
            relief="flat", wrap="word", state="disabled", padx=p(8), pady=p(6),
            highlightthickness=1, highlightbackground=C_BORDER,
        )
        self.txt_logs.pack(fill="both", expand=True)

    # ---- Settings Sync & Persistence ----
    def _sync_settings_widgets(self) -> None:
        s = self.settings
        psec = (s.get("provider") or {}).get(self.active_provider, {})
        self.var_model.set(str(psec.get("model", "gateway-pro")))
        self.var_effort.set(str(psec.get("effort", "low")))
        sh_val = int(psec.get("small_height", 0))
        self.var_res.set("14px 原生高清 (0·推荐)" if sh_val == 0 else ("600p (600)" if sh_val <= 600 else "720p (720)"))
        self.tog_show_press.set(bool(psec.get("show_press", True)))
        self.tog_quick.set(bool((s.get("model") or {}).get("quick", True)))
        self.tog_win_ctx.set(bool(self.prefs.get("window_context_enabled", True)))

        self.ent_gw_url.delete(0, "end")
        self.ent_gw_url.insert(0, self.env_map.get("VOICEISLE_GATEWAY_URL", "https://api.openai.com"))
        self.ent_gw_key.delete(0, "end")
        self.ent_gw_key.insert(0, self.env_map.get("GATEWAY_API_KEY", ""))

        self.ent_asr_url.delete(0, "end")
        self.ent_asr_url.insert(0, self.env_map.get("VOICEISLE_ASR_URL", "https://api.openai.com/v1/audio/transcriptions"))
        self.ent_asr_model.delete(0, "end")
        self.ent_asr_model.insert(0, self.env_map.get("VOICEISLE_ASR_MODEL", "whisper-1"))
        self.ent_asr_key.delete(0, "end")
        self.ent_asr_key.insert(0, self.env_map.get("ASR_API_KEY", ""))

        self._acoustic_mode = str(self.prefs.get("acoustic_mode", "auto"))
        self._highlight_acoustic_mode()
        self.tog_neural_vad.set(bool(self.prefs.get("neural_vad", True)))
        self.tog_fast_lane.set(bool(self.prefs.get("fast_lane_enabled", True)))
        self.tog_uia_guard.set(bool(self.prefs.get("uia_risk_guard", True)))
        self.tog_voiceprint.set(bool(self.prefs.get("voiceprint_enabled", True)))
        self.tog_tts.set(bool(self.prefs.get("tts_enabled", False)))
        self.tog_typing_gate.set(bool(self.prefs.get("typing_gate", True)))
        self.tog_ask_first.set(bool((s.get("session") or {}).get("ask_first", True)))
        self.tog_stop_bar.set(bool((s.get("screen") or {}).get("stop_button", False)))
        self.var_speed.set(str((s.get("mouse") or {}).get("speed", "fast")))

        mic_cfg = str((s.get("audio") or {}).get("microphone", "")).strip()
        self.var_mic.set(mic_cfg if mic_cfg else "（使用 Windows 默认麦克风）")

    def _toggle_key_mask(self) -> None:
        self._key_hidden = not self._key_hidden
        self.ent_gw_key.config(show="•" if self._key_hidden else "")
        self.ent_asr_key.config(show="•" if self._key_hidden else "")
        self.btn_eye.config(text="显示" if self._key_hidden else "隐藏")

    def _highlight_acoustic_mode(self) -> None:
        for mid, btn in self._ac_btns.items():
            if mid == self._acoustic_mode:
                btn.config(bg=C_BLUE, fg="#FFFFFF")
            else:
                btn.config(bg=C_INPUT, fg=C_SUB)

    def _select_acoustic_mode(self, mode: str) -> None:
        self._acoustic_mode = mode
        self._highlight_acoustic_mode()
        self._push_live_prefs()

    def _push_live_prefs(self) -> None:
        nvad = self.tog_neural_vad.value
        flane = self.tog_fast_lane.value
        uia_g = self.tog_uia_guard.value
        vpen = self.tog_voiceprint.value
        tts = self.tog_tts.value
        typ = self.tog_typing_gate.value
        wctx = self.tog_win_ctx.value
        self.prefs.update({
            "acoustic_mode": self._acoustic_mode,
            "neural_vad": nvad,
            "fast_lane_enabled": flane,
            "uia_risk_guard": uia_g,
            "voiceprint_enabled": vpen,
            "tts_enabled": tts,
            "typing_gate": typ,
            "window_context_enabled": wctx,
            "dry_run": self.dry_run,
        })
        save_prefs(self.prefs)
        threading.Thread(
            target=lambda: _http_json(
                "POST", "/control",
                {
                    "acoustic_mode": self._acoustic_mode,
                    "neural_vad": nvad,
                    "fast_lane_enabled": flane,
                    "uia_risk_guard": uia_g,
                    "voiceprint_enabled": vpen,
                    "tts_enabled": tts,
                    "typing_gate": typ,
                    "window_context_enabled": wctx,
                },
            ),
            daemon=True,
        ).start()
        self._append_log(f"[设置] 实时热更新: 声学={self._acoustic_mode}, FireRedVAD={nvad}, 快车道={flane}, UIA防误触={uia_g}, 声纹锁={vpen}, TTS={tts}")

    def _open_app_notes_dialog(self) -> None:
        """Feature #3: Sleek modal dialog to manage per-app lightweight notes (`app_notes.json`)."""
        p = self._px
        dlg = tk.Toplevel(self.root)
        dlg.title("按应用备忘（仅在前台命中时生效 · 零全局开销）")
        dlg.configure(bg=C_BG)
        dlg.attributes("-topmost", True)
        w, h = p(460), p(410)
        x = self.root.winfo_x() + p(20)
        y = self.root.winfo_y() + p(80)
        dlg.geometry(f"{w}x{h}+{x}+{y}")
        _apply_win11_dwm(dlg, border_hex=C_CYAN)

        notes_path = ROOT / "app_notes.json"
        notes_data: dict[str, str] = {}
        if notes_path.is_file():
            try:
                notes_data = json.loads(notes_path.read_text(encoding="utf-8-sig"))
            except Exception:
                notes_data = {}

        body = tk.Frame(dlg, bg=C_BG, padx=p(14), pady=p(12))
        body.pack(fill="both", expand=True)

        tk.Label(
            body,
            text="为单个软件写一句简短习惯（进程名如 chrome.exe 或窗口标题词）。\n只有该软件在前台时才会注入这一句，其他时候 0 Token 开销。",
            fg=C_SUB, bg=C_BG, font=(FONT_UI, 8), justify="left", anchor="w",
        ).pack(fill="x", pady=(0, p(8)))

        lb = tk.Listbox(
            body, bg=C_INPUT, fg=C_TEXT, selectbackground=C_BLUE, selectforeground="#FFFFFF",
            font=(FONT_UI, 9), relief="flat", highlightthickness=1, highlightbackground=C_BORDER, height=6,
        )
        lb.pack(fill="both", expand=True, pady=(0, p(8)))

        def _refresh_list():
            lb.delete(0, "end")
            for k, v in sorted(notes_data.items()):
                lb.insert("end", f"{k}  →  {v}")

        _refresh_list()

        row_k = tk.Frame(body, bg=C_BG)
        row_k.pack(fill="x", pady=(0, p(5)))
        tk.Label(row_k, text="进程/标题", fg=C_SUB, bg=C_BG, font=(FONT_UI, 8, "bold"), width=9, anchor="w").pack(side="left")
        ent_k = tk.Entry(row_k, bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_MONO, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        ent_k.pack(side="left", fill="x", expand=True, ipady=p(4))

        row_v = tk.Frame(body, bg=C_BG)
        row_v.pack(fill="x", pady=(0, p(8)))
        tk.Label(row_v, text="备忘内容", fg=C_SUB, bg=C_BG, font=(FONT_UI, 8, "bold"), width=9, anchor="w").pack(side="left")
        ent_v = tk.Entry(row_v, bg=C_INPUT, fg=C_TEXT, insertbackground=C_CYAN, relief="flat", font=(FONT_UI, 9), highlightthickness=1, highlightbackground=C_BORDER, highlightcolor=C_CYAN)
        ent_v.pack(side="left", fill="x", expand=True, ipady=p(4))

        def _on_select(_ev=None):
            sel = lb.curselection()
            if not sel:
                return
            k = sorted(notes_data.keys())[sel[0]]
            ent_k.delete(0, "end"); ent_k.insert(0, k)
            ent_v.delete(0, "end"); ent_v.insert(0, notes_data[k])

        lb.bind("<<ListboxSelect>>", _on_select)

        def _persist():
            notes_path.write_text(json.dumps(notes_data, ensure_ascii=False, indent=2), encoding="utf-8")
            threading.Thread(target=lambda: _http_json("POST", "/app-notes", {"notes": notes_data}), daemon=True).start()
            _refresh_list()

        def _add_update():
            k, v = ent_k.get().strip().lower(), ent_v.get().strip()[:180]
            if not k or not v:
                return
            notes_data[k] = v
            _persist()
            self._append_log(f"[应用备忘] 已保存 {k}")

        def _delete():
            k = ent_k.get().strip().lower()
            if k in notes_data:
                notes_data.pop(k, None)
                ent_k.delete(0, "end"); ent_v.delete(0, "end")
                _persist()
                self._append_log(f"[应用备忘] 已删除 {k}")

        btns = tk.Frame(body, bg=C_BG)
        btns.pack(fill="x")
        RoundedButton(btns, text="添加/更新", command=_add_update, bg_outer=C_BG, fill=C_BLUE, hover=C_BLUE_HOV, width=p(96), height=p(32), radius=p(8), font_size=9).pack(side="left")
        RoundedButton(btns, text="删除选中", command=_delete, bg_outer=C_BG, fill="#2A1622", hover="#421C30", fg=C_ROSE, width=p(88), height=p(32), radius=p(8), font_size=9, outline="#5A2238").pack(side="left", padx=(p(8), 0))
        RoundedButton(btns, text="关闭", command=dlg.destroy, bg_outer=C_BG, fill=C_CARD_ALT, hover="#253454", fg=C_SUB, width=p(72), height=p(32), radius=p(8), font_size=9, outline=C_BORDER).pack(side="right")

    def _enroll_voiceprint(self) -> None:
        if self._vp_enrolling:
            return
        if not self._running:
            self._append_log("[声纹] 请先点击启动语音控制，再录制 8 秒个人声纹")
            self.lbl_vp_status.config(text="请先启动语音控制后再录制声纹", fg=C_AMBER)
            return
        self._vp_enrolling = True
        self.btn_vp_enroll.configure_style(text="正在录制 8s…", fill=C_AMBER, hover=C_AMBER)
        self.lbl_vp_status.config(text="请正常语速连续说话 8 秒（例如朗读一段话）…", fg=C_AMBER)
        self._append_log("[声纹] 开始 8 秒个人声纹采集（ERes2NetV2）…")

        def _bg():
            res = _http_json("POST", "/voiceprint/enroll", {"duration_s": 8.0}, timeout=16.0)
            def _done():
                self._vp_enrolling = False
                self.btn_vp_enroll.configure_style(text="重新录制声纹", fill=C_BLUE, hover=C_BLUE_HOV)
                if res and res.get("ok"):
                    vs = res.get("voiced_s", 0)
                    self.tog_voiceprint.set(True)
                    self.lbl_vp_status.config(text=f"✓ 声纹录入成功（有效人声 {vs}s）· 已启用保护", fg=C_GREEN)
                    self._append_log(f"[声纹] 个人声纹录入成功（有效人声 {vs}s）")
                else:
                    err = (res or {}).get("error", "录制失败，请重试")
                    self.lbl_vp_status.config(text=f"⚠ {err}", fg=C_ROSE)
                    self._append_log(f"[声纹] 录入失败: {err}")
            self.root.after(0, _done)

        threading.Thread(target=_bg, daemon=True).start()

    def _clear_voiceprint(self) -> None:
        threading.Thread(target=lambda: _http_json("POST", "/voiceprint/clear", {}), daemon=True).start()
        self.lbl_vp_status.config(text="已清除声纹 · 录制 8 秒后防旁人/视频误触", fg=C_SUB)
        self._append_log("[声纹] 已清除本地声纹档案")

    def _on_dry_toggle(self, val: bool) -> None:
        self.dry_run = val
        self.prefs["dry_run"] = val
        save_prefs(self.prefs)
        if self._running:
            self.restart_engine()

    def _fetch_gateway_models(self) -> None:
        def _bg():
            res = _http_json("GET", "/gateway-models", timeout=8.0)
            if not res or not res.get("models"):
                self._append_log("[设置] 拉取网关模型失败（请先启动桥接服务或检查网络）")
                return
            presets = ["gateway-pro", "gateway-fast", "gateway-kimi"]
            fetched = [m["id"] for m in res["models"] if m.get("id")]
            merged = presets + [x for x in fetched if x not in presets]
            self.root.after(0, lambda: self.cmb_model.configure(values=merged))
            self._append_log(f"[设置] 已从网关同步 {len(fetched)} 个视觉模型到下拉列表")

        threading.Thread(target=_bg, daemon=True).start()

    def _clear_cooldowns(self) -> None:
        threading.Thread(target=lambda: _http_json("POST", "/control", {"clear_cooldowns": True}), daemon=True).start()
        self._append_log("[设置] 已清除网关模型冷却缓存，下次将重新尝试主模型")

    def _open_system_prompt(self) -> None:
        p = ROOT / "prompts" / self.active_provider / "system.md"
        if p.is_file():
            os.startfile(str(p))

    def _save_all_settings(self) -> None:
        res_map = {"600p (600)": 600, "720p (720)": 720, "14px 原生高清 (0·推荐)": 0}
        sh_val = res_map.get(self.var_res.get(), 0)
        mic_val = self.var_mic.get().strip()
        if mic_val.startswith("（使用 Windows 默认"):
            mic_val = ""

        psec = f"provider.{self.active_provider}"
        update_settings_toml({
            ("model", "provider"): self.active_provider,
            ("model", "quick"): self.tog_quick.value,
            (psec, "model"): self.var_model.get().strip() or "gateway-pro",
            (psec, "effort"): self.var_effort.get().strip() or "low",
            (psec, "small_height"): sh_val,
            (psec, "show_press"): self.tog_show_press.value,
            ("session", "ask_first"): self.tog_ask_first.value,
            ("screen", "stop_button"): self.tog_stop_bar.value,
            ("mouse", "speed"): self.var_speed.get().strip() or "fast",
            ("audio", "microphone"): mic_val,
        })
        self.env_map["VOICEISLE_BRIDGE_KEY"] = self.env_map.get("VOICEISLE_BRIDGE_KEY", "local-bridge-ok")
        self.env_map["VOICEISLE_GATEWAY_URL"] = self.ent_gw_url.get().strip() or "https://api.openai.com"
        if self.ent_gw_key.get().strip():
            self.env_map["GATEWAY_API_KEY"] = self.ent_gw_key.get().strip()
        self.env_map["VOICEISLE_ASR_URL"] = self.ent_asr_url.get().strip()
        self.env_map["VOICEISLE_ASR_MODEL"] = self.ent_asr_model.get().strip() or "whisper-1"
        if self.ent_asr_key.get().strip():
            self.env_map["ASR_API_KEY"] = self.ent_asr_key.get().strip()
        else:
            self.env_map.pop("ASR_API_KEY", None)
        save_env_map(self.env_map)

        self.prefs.update({
            "acoustic_mode": self._acoustic_mode,
            "neural_vad": self.tog_neural_vad.value,
            "fast_lane_enabled": self.tog_fast_lane.value,
            "uia_risk_guard": self.tog_uia_guard.value,
            "voiceprint_enabled": self.tog_voiceprint.value,
            "tts_enabled": self.tog_tts.value,
            "typing_gate": self.tog_typing_gate.value,
            "window_context_enabled": self.tog_win_ctx.value,
            "dry_run": self.dry_run,
        })
        save_prefs(self.prefs)
        self.settings = load_settings_toml()
        self._append_log(f"[设置] 已保存 settings.toml / .env / ui_prefs.json（档位={self.active_provider}）")
        if self._running:
            self.restart_engine()
        else:
            self._last_action_text = "✓ 设置已保存，点击启动即可生效"

    # ---- Process Lifecycle (Bridge + Native Rust sayhand.exe) ----
    def toggle_engine(self) -> None:
        if self._running:
            self.stop_engine()
        else:
            self.start_engine()

    def start_engine(self) -> None:
        if self._running:
            return
        self._running = True
        self._muted = False
        self._last_action_text = "正在启动 声屿 VoiceIsle 语音引擎…"
        self._update_controls_appearance()
        threading.Thread(target=self._launch_worker, daemon=True).start()

    def _launch_worker(self) -> None:
        global BRIDGE_PORT, BRIDGE_URL
        _kill_existing_sayhand()
        time.sleep(0.25)

        # Auto-shift port if a foreign program occupies 18779 (StarDive brain_manager policy)
        free_port = sw.find_free_loopback_port(BRIDGE_PORT, span=10)
        if free_port != BRIDGE_PORT:
            BRIDGE_PORT = free_port
            BRIDGE_URL = f"http://127.0.0.1:{BRIDGE_PORT}"
            update_settings_toml({
                ("provider.gateway_pro", "url"): f"{BRIDGE_URL}/v1",
                ("provider.gateway_fast", "url"): f"{BRIDGE_URL}/v1",
                ("provider.gateway_kimi", "url"): f"{BRIDGE_URL}/v1",
                ("provider.gateway_ptt", "url"): f"{BRIDGE_URL}/v1",
                ("live", "url"): BRIDGE_URL,
                ("transcribe.openai", "url"): f"{BRIDGE_URL}/v1",
            })
            self._append_log(f"[UI] 端口冲突自动顺延至 127.0.0.1:{BRIDGE_PORT}")

        env = os.environ.copy()
        env.update(load_env_map())
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        # 1) Start voiceisle_bridge.py & bind to Win32 Kernel JobObject (anti-orphan)
        try:
            b_proc = subprocess.Popen(
                [str(PY_EXE), "-u", str(BRIDGE_SCRIPT), "--port", str(BRIDGE_PORT)],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=0x08000000,
            )
            self._bridge_proc = b_proc
            self._child_job.assign_popen(b_proc)
            threading.Thread(target=self._pipe_reader, args=(b_proc, "bridge"), daemon=True).start()
        except Exception as exc:
            self._append_log(f"[错误] 桥接启动失败: {exc}")
            self._running = False
            return

        # Wait up to 6s for bridge /status (ensures our new smart bridge is up)
        ready = False
        for _ in range(30):
            if not self._running:
                return
            if _http_json("GET", "/status", timeout=0.6):
                ready = True
                break
            time.sleep(0.2)
        if not ready:
            self._append_log(f"[错误] 本地桥接 127.0.0.1:{BRIDGE_PORT} 启动超时")
            self.stop_engine()
            return

        if not SAYHAND_EXE.is_file():
            self._append_log("[提示] 未找到原生执行内核 sayhand.exe，请参考 README 从 Lenfaa/sayhand 编译或下载放入项目根目录。")
            self._last_action_text = "⚠ 缺少 sayhand.exe 内核（见 README）"
            self.stop_engine()
            return
        # 2) Start native Rust sayhand.exe with piped stdin & bind to Win32 Kernel JobObject
        cmd = [str(SAYHAND_EXE), "run", "--start", "--provider", self.active_provider]
        if not self.dry_run:
            cmd.append("--execute")
        try:
            s_proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=0x08000000,
            )
            self._sayhand_proc = s_proc
            self._child_job.assign_popen(s_proc)
            threading.Thread(target=self._pipe_reader, args=(s_proc, "sayhand"), daemon=True).start()
            mode_txt = "演练模式" if self.dry_run else "实时执行"
            self._last_action_text = f"✓ 已启动 ({self.active_provider} · {mode_txt})"
            self._append_log(f"[声屿] 声屿 · VoiceIsle 已就绪 (PID={s_proc.pid}, provider={self.active_provider}, dry_run={self.dry_run})")
        except Exception as exc:
            self._append_log(f"[错误] sayhand.exe 启动失败: {exc}")
            self.stop_engine()

    def _pipe_reader(self, proc: subprocess.Popen, tag: str) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            # Strip ANSI color escapes for crisp GUI display
            clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
            if not clean:
                continue
            if tag == "sayhand":
                if clean.startswith(("→", "◆", "✓", "●", "…", "■", "！", "回复：", "需要确认：")):
                    self._last_action_text = clean[:76]
                elif clean.startswith("听到："):
                    self._last_heard_text = clean[3:].strip()[:80]
                elif clean.startswith("语音：") and "voiceisle-live" not in clean and "按住" not in clean:
                    self._last_heard_text = clean[3:].strip()[:80]
            self._append_log(f"[{tag}] {clean}")

    def stop_engine(self) -> None:
        self._running = False
        self._muted = False
        for attr in ("_sayhand_proc", "_bridge_proc"):
            p = getattr(self, attr)
            setattr(self, attr, None)
            if p is not None:
                try:
                    p.terminate()
                    p.wait(timeout=2)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        _kill_existing_sayhand()
        self._last_action_text = "已停止运行"
        self._append_log("[声屿] 声屿 · VoiceIsle 已停止")
        try:
            self.root.after(0, self._update_controls_appearance)
        except Exception:
            pass

    def restart_engine(self) -> None:
        def _bg():
            self.stop_engine()
            time.sleep(0.25)
            self.root.after(0, self.start_engine)

        threading.Thread(target=_bg, daemon=True).start()

    def toggle_mute(self) -> None:
        if not self._running:
            return
        self._muted = not self._muted
        threading.Thread(target=lambda: _http_json("POST", "/control", {"muted": self._muted}), daemon=True).start()
        self._update_controls_appearance()

    def emergency_stop(self) -> None:
        threading.Thread(target=_send_esc_twice, daemon=True).start()
        threading.Thread(target=lambda: _http_json("POST", "/tts/stop", {}), daemon=True).start()
        self._last_action_text = "■ 已触发 Esc×2 急停"
        self._append_log("[UI] 触发 Esc×2 急停")

    def _on_cmd_focus_in(self, _ev=None) -> None:
        if self._cmd_has_ph:
            self.ent_cmd.delete(0, "end")
            self.ent_cmd.config(fg=C_TEXT)
            self._cmd_has_ph = False

    def _on_cmd_focus_out(self, _ev=None) -> None:
        if not self.ent_cmd.get().strip():
            self.ent_cmd.delete(0, "end")
            self.ent_cmd.insert(0, self._cmd_placeholder)
            self.ent_cmd.config(fg=C_MUTED)
            self._cmd_has_ph = True

    def _send_text_command(self) -> None:
        if self._cmd_has_ph:
            return
        txt = self.ent_cmd.get().strip()
        if not txt:
            return
        self.ent_cmd.delete(0, "end")
        if not self._running or self._sayhand_proc is None or self._sayhand_proc.stdin is None:
            self._append_log("[提示] 请先点击启动语音控制，再发送文字指令")
            return
        try:
            self._sayhand_proc.stdin.write(txt + "\n")
            self._sayhand_proc.stdin.flush()
            self._last_heard_text = f"⌨ {txt}"
            self._append_log(f"[输入] {txt}")
            # Hand foreground focus seamlessly back to the user's app after sending a text command
            self.root.after(40, self._focus_tracker.restore_external_focus)
        except Exception as exc:
            self._append_log(f"[输入失败] {exc}")

    # ---- Background Poller & UI Tick ----
    def _status_poll_worker(self) -> None:
        while self._alive:
            self._focus_tracker.observe_foreground()
            if self._running:
                st = _http_json("GET", "/status", timeout=0.6)
                if st:
                    self._status = st
            else:
                self._status = {}
            time.sleep(0.08)

    def _append_log(self, msg: str) -> None:
        try:
            self._log_q.put_nowait(msg)
        except queue.Full:
            pass

    def _clear_log_box(self) -> None:
        self.txt_logs.config(state="normal")
        self.txt_logs.delete("1.0", "end")
        self.txt_logs.config(state="disabled")

    def _update_controls_appearance(self) -> None:
        if self._running:
            self.btn_start_stop.configure_style(text="■ 停止运行", fill=C_ROSE, hover=C_ROSE_HOV)
        else:
            self.btn_start_stop.configure_style(text="▶ 启动语音控制", fill=C_GREEN, hover=C_GREEN_HOV)
        if self._muted:
            self.btn_mute.configure_style(text="🔇 已静音", fill="#3B2B14", hover="#523C1C", fg=C_AMBER, outline=C_AMBER)
        else:
            self.btn_mute.configure_style(text="🎙 静音", fill=C_CARD_ALT, hover="#253454", fg=C_TEXT, outline=C_BORDER)

    def _ui_tick(self) -> None:
        if not self._alive:
            return
        # Drain log lines
        new_lines = []
        for _ in range(25):
            try:
                new_lines.append(self._log_q.get_nowait())
            except queue.Empty:
                break
        if new_lines:
            self.txt_logs.config(state="normal")
            self.txt_logs.insert("end", "\n".join(new_lines) + "\n")
            if int(self.txt_logs.index("end-1c").split(".")[0]) > 450:
                self.txt_logs.delete("1.0", "120.0")
            self.txt_logs.see("end")
            self.txt_logs.config(state="disabled")

        st = self._status
        level = float(st.get("mic_level", 0.0)) if self._running else 0.0
        speech = bool(st.get("speech_active", False))
        live_ws = bool(st.get("live_ws", False))

        if not self._running:
            state_txt, col = "已停止 · 点击启动", C_MUTED
        elif st.get("screen_locked"):
            state_txt, col = "🔒 检测到锁屏 · 已自动停麦", C_AMBER
        elif self._muted:
            state_txt, col = "麦克风已静音（可文字输入）", C_AMBER
        elif speech:
            state_txt, col = "正在聆听你的指令…", C_AMBER
        elif st.get("readonly_active"):
            state_txt, col = "🛡 只读标注模式 · 已锁定键鼠", C_CYAN
        elif self.active_provider == "gateway_ptt":
            state_txt, col = "就绪 · 按住 F8 说话", C_GREEN
        elif live_ws:
            state_txt, col = "全双工免提聆听中 · 直接说话", C_GREEN
        else:
            state_txt, col = "正在建立语音通道…", C_CYAN

        self.lbl_state.config(text=state_txt, fg=col if not self._running or self._muted or speech else C_TEXT)
        self.wave_full.draw_level(level, active=(self._running and not self._muted), color=col)

        lm = st.get("last_model") or self.active_provider
        ttft = st.get("last_ttft_ms", 0)
        reqs = st.get("requests", 0)
        vadb = st.get("vad_backend") or "FireRedVAD"
        vp_tag = " · 声纹锁" if (st.get("voiceprint_enrolled") and st.get("voiceprint_enabled")) else ""
        telem_short = f"{vadb}{vp_tag} · 首字 {ttft}ms" if self._running else "点击右下角托盘图标打开设置"
        if self._running:
            self.lbl_telemetry.config(text=f"{vadb}{vp_tag} | {lm} | 首字 {ttft}ms | #{reqs}")
        else:
            self.lbl_telemetry.config(text="声屿 VoiceIsle · FireRedVAD + 声纹锁 · 1ms 快车道 · 自有网关")

        if not self._vp_enrolling and st:
            if st.get("voiceprint_enrolled"):
                sc = st.get("voiceprint_last_score", 0.0)
                sc_txt = f" · 最近相似度 {sc:.2f}" if sc > 0 else ""
                on_txt = "已启用" if st.get("voiceprint_enabled") else "已暂停"
                self.lbl_vp_status.config(text=f"✓ 已录入个人声纹（{on_txt}{sc_txt}）", fg=C_GREEN if st.get("voiceprint_enabled") else C_SUB)
                self.btn_vp_enroll.configure_style(text="重录 8 秒声纹")
            else:
                self.lbl_vp_status.config(text="未录入声纹 · 录制 8 秒后防旁人/视频误触", fg=C_SUB)
                self.btn_vp_enroll.configure_style(text="录制 8 秒声纹")

        heard = st.get("heard") or self._last_heard_text
        rejected = st.get("rejected") or ""
        if rejected and (not heard or st.get("ts", 0) > 0):
            self.lbl_heard.config(text=f"🔇 {rejected[:58]}", fg=C_AMBER)
        elif heard:
            self.lbl_heard.config(text=heard[:62], fg=C_TEXT)
        self.lbl_action.config(text=self._last_action_text[:62])

        # Push real-time state snapshot to Per-Pixel Alpha AI Dynamic Island + System Tray
        self.island_tray.update_state(
            IslandSnapshot(
                running=self._running,
                muted=self._muted,
                screen_locked=bool(st.get("screen_locked", False)),
                readonly_active=bool(st.get("readonly_active", False)),
                live_ws=live_ws,
                speech_active=speech,
                ptt_mode=(self.active_provider == "gateway_ptt"),
                mic_level=level,
                heard=heard,
                action=self._last_action_text,
                telemetry=telem_short,
                last_tag=str(st.get("last_tag") or ""),
                last_event_ts=float(st.get("ts") or 0.0),
            )
        )

        self._update_controls_appearance()
        self.root.after(75, self._ui_tick)

    def on_close(self) -> None:
        self._alive = False
        try:
            self.island_tray.close()
        except Exception:
            pass
        self.stop_engine()
        self._child_job.close()
        self.root.destroy()

    def run(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.mainloop()


def _notify_existing_instance() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", SINGLE_INSTANCE_PORT), timeout=0.35) as s:
            s.sendall(b"SHOW")
        return True
    except Exception:
        return False


def _acquire_instance_mutex() -> int:
    """Atomic Win32 Named Mutex preventing race-condition double launches on rapid double-click."""
    if sys.platform != "win32":
        return 1
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.CreateMutexW(None, 0, "Local\\VoiceIsleDesktopSingleInstance")
        if h and k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return 0
        return int(h) if h else 1
    except Exception:
        return 1


def main() -> None:
    if _notify_existing_instance():
        return
    mutex_h = _acquire_instance_mutex()
    if not mutex_h:
        time.sleep(0.25)
        _notify_existing_instance()
        return
    try:
        mini = "--mini" in sys.argv
        no_auto = "--no-start" in sys.argv
        app = VoiceIsleApp(auto_start=not no_auto, start_mini=mini)
        app.run()
    except Exception:
        import traceback
        log_dir = ROOT / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "ui_crash.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise
    finally:
        if sys.platform == "win32" and mutex_h and mutex_h != 1:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(mutex_h))
            except Exception:
                pass


if __name__ == "__main__":
    main()
