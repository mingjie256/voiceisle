# -*- coding: utf-8 -*-
"""macOS 键鼠输入执行层（Quartz CGEvent + AppKit 剪贴板）。"""
from __future__ import annotations

import subprocess
import time
from typing import Any

import Quartz
import AppKit

# 修饰键标志
_MASK = {
    "cmd": Quartz.kCGEventFlagMaskCommand,
    "command": Quartz.kCGEventFlagMaskCommand,
    "win": Quartz.kCGEventFlagMaskCommand,
    "ctrl": Quartz.kCGEventFlagMaskControl,
    "control": Quartz.kCGEventFlagMaskControl,
    "alt": Quartz.kCGEventFlagMaskAlternate,
    "option": Quartz.kCGEventFlagMaskAlternate,
    "opt": Quartz.kCGEventFlagMaskAlternate,
    "shift": Quartz.kCGEventFlagMaskShift,
}
_MOD_KEYCODE = {
    "cmd": 55, "command": 55, "win": 55,
    "ctrl": 59, "control": 59,
    "alt": 58, "option": 58, "opt": 58,
    "shift": 56,
}

# ANSI 虚拟键码
KEYCODES: dict[str, int] = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11,
    "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17,
    "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27,
    "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "return": 36,
    "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47,
    "tab": 48, "space": 49, "`": 50, "delete": 51, "escape": 53, "forward_delete": 117,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
    "f9": 101, "f10": 109, "f11": 103, "f12": 111, "f13": 105, "f14": 107, "f15": 113,
    "home": 115, "pageup": 116, "end": 119, "pagedown": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "help": 114, "del": 117, "ins": 114,
}
_ALIASES = {
    "enter": "return", "esc": "escape", "backspace": "delete", "bs": "delete",
    "arrowup": "up", "arrowdown": "down", "arrowleft": "left", "arrowright": "right",
    "pgup": "pageup", "pgdn": "pagedown", "page_up": "pageup", "page_down": "pagedown",
    "forwarddelete": "forward_delete", "delete_forward": "forward_delete",
    "volup": "f12", "window": "cmd",
}


def _resolve_key(name: str) -> tuple[int, bool]:
    """返回 (keycode, need_shift)。"""
    key = str(name).strip().lower()
    key = _ALIASES.get(key, key)
    need_shift = False
    if key == "+":
        return 24, True
    if key == "_":
        return 27, True
    if key == "!":
        return 18, True
    if key in KEYCODES:
        return KEYCODES[key], False
    if len(key) == 1 and key.isalpha():
        return KEYCODES.get(key, 0), False
    raise ValueError(f"未知按键: {name}")


class MacActuator:
    """把模型的高层动作映射为系统级键鼠事件。"""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = bool(dry_run)
        self._held: set[str] = set()
        self._mouse_down: str | None = None
        self._last_cursor: tuple[float, float] | None = None

    # ---------- 鼠标 ----------
    def cursor_pos(self) -> tuple[float, float]:
        p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return float(p.x), float(p.y)

    def move(self, x: float, y: float, *, duration: float = 0.0) -> None:
        if self.dry_run:
            return
        if duration <= 0:
            Quartz.CGWarpMouseCursorPosition((x, y))
            self._last_cursor = (x, y)
            return
        sx, sy = self.cursor_pos()
        steps = max(2, min(24, int(duration * 60)))
        for i in range(1, steps + 1):
            t = i / steps
            gx, gy = sx + (x - sx) * t, sy + (y - sy) * t
            ev = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (gx, gy), Quartz.kCGMouseButtonLeft)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(max(0.0, duration / steps))
        self._last_cursor = (x, y)

    def _post_mouse(self, etype: int, x: float, y: float, button: int, *, click_state: int = 1, flags: int = 0) -> None:
        ev = Quartz.CGEventCreateMouseEvent(None, etype, (x, y), button)
        if flags:
            Quartz.CGEventSetFlags(ev, flags)
        try:
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, click_state)
        except Exception:
            pass
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def click(self, x: float, y: float, *, button: str = "left", count: int = 1, move_first: bool = True) -> None:
        if self.dry_run:
            return
        if move_first:
            Quartz.CGWarpMouseCursorPosition((x, y))
            time.sleep(0.02)
        down_t = Quartz.kCGEventLeftMouseDown if button == "left" else Quartz.kCGEventRightMouseDown
        up_t = Quartz.kCGEventLeftMouseUp if button == "left" else Quartz.kCGEventRightMouseUp
        b = Quartz.kCGMouseButtonLeft if button == "left" else Quartz.kCGMouseButtonRight
        for i in range(1, max(1, count) + 1):
            self._post_mouse(down_t, float(x), float(y), b, click_state=i)
            time.sleep(0.02)
            self._post_mouse(up_t, float(x), float(y), b, click_state=i)
            time.sleep(0.06)

    def drag(self, x1: float, y1: float, x2: float, y2: float, *, button: str = "left", duration: float = 0.25) -> None:
        if self.dry_run:
            return
        b = Quartz.kCGMouseButtonLeft if button == "left" else Quartz.kCGMouseButtonRight
        down_t = Quartz.kCGEventLeftMouseDown if button == "left" else Quartz.kCGEventRightMouseDown
        move_t = Quartz.kCGEventLeftMouseDragged if button == "left" else Quartz.kCGEventRightMouseDragged
        up_t = Quartz.kCGEventLeftMouseUp if button == "left" else Quartz.kCGEventRightMouseUp
        Quartz.CGWarpMouseCursorPosition((x1, y1))
        time.sleep(0.03)
        self._post_mouse(down_t, x1, y1, b)
        steps = max(2, min(30, int(duration * 60)))
        for i in range(1, steps + 1):
            t = i / steps
            self._post_mouse(move_t, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, b)
            time.sleep(max(0.0, duration / steps))
        time.sleep(0.02)
        self._post_mouse(up_t, x2, y2, b)

    def scroll(self, x: float, y: float, direction: str, notches: int) -> None:
        if self.dry_run:
            return
        Quartz.CGWarpMouseCursorPosition((x, y))
        time.sleep(0.02)
        d = str(direction or "down").lower()
        n = max(1, int(notches or 1)) * 3
        if d == "down":
            dy, dx = -n, 0
        elif d == "up":
            dy, dx = n, 0
        elif d == "left":
            dy, dx = 0, -n
        elif d == "right":
            dy, dx = 0, n
        else:
            dy, dx = -n, 0
        # 逐格滚动更自然，也便于目标应用处理
        steps = max(1, abs(int(notches or 1)))
        for _ in range(steps):
            ev = Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, int(dy / steps), int(dx / steps))
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            time.sleep(0.03)

    def hold_mouse(self, button: str = "left", x: float | None = None, y: float | None = None) -> None:
        if self.dry_run:
            return
        if x is not None and y is not None:
            Quartz.CGWarpMouseCursorPosition((float(x), float(y)))
            time.sleep(0.02)
        px, py = self.cursor_pos()
        b = Quartz.kCGMouseButtonLeft if button == "left" else Quartz.kCGMouseButtonRight
        down_t = Quartz.kCGEventLeftMouseDown if button == "left" else Quartz.kCGEventRightMouseDown
        self._post_mouse(down_t, px, py, b)
        self._mouse_down = button

    def release_mouse(self, button: str = "left") -> None:
        if self.dry_run:
            return
        px, py = self.cursor_pos()
        b = Quartz.kCGMouseButtonLeft if button == "left" else Quartz.kCGMouseButtonRight
        up_t = Quartz.kCGEventLeftMouseUp if button == "left" else Quartz.kCGEventRightMouseUp
        self._post_mouse(up_t, px, py, b)
        self._mouse_down = None

    # ---------- 键盘 ----------
    def _post_key(self, keycode: int, down: bool, flags: int = 0) -> None:
        ev = Quartz.CGEventCreateKeyboardEvent(None, keycode, down)
        if flags:
            Quartz.CGEventSetFlags(ev, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def key_down(self, key: str) -> None:
        if self.dry_run:
            return
        lower = str(key).strip().lower()
        if lower in _MOD_KEYCODE:
            kc = _MOD_KEYCODE[lower]
            self._post_key(kc, True, _MASK.get(lower, 0))
            self._held.add(lower)
            return
        kc, shift = _resolve_key(lower)
        flags = Quartz.kCGEventFlagMaskShift if shift else 0
        self._post_key(kc, True, flags)
        self._held.add(lower)

    def key_up(self, key: str) -> None:
        if self.dry_run:
            return
        lower = str(key).strip().lower()
        if lower in _MOD_KEYCODE:
            self._post_key(_MOD_KEYCODE[lower], False, 0)
            self._held.discard(lower)
            return
        kc, shift = _resolve_key(lower)
        self._post_key(kc, False, Quartz.kCGEventFlagMaskShift if shift else 0)
        self._held.discard(lower)

    def hotkey(self, keys: str | list[str]) -> None:
        if self.dry_run:
            return
        if isinstance(keys, str):
            parts = [p.strip().lower() for p in keys.replace("-", "+").split("+") if p.strip()]
            # 处理 "cmd++" 这类：split 后 "++" 会产生空串，这里靠末尾 + 推断
            if keys.replace(" ", "").endswith("++") or "+=" in keys:
                parts.append("+")
        else:
            parts = [str(p).strip().lower() for p in keys]
        mods = [p for p in parts if p in _MASK]
        rest = [p for p in parts if p not in _MASK]
        if not rest:
            rest = [parts[-1]]
        flags = 0
        for m in mods:
            flags |= _MASK[m]
        # 按住修饰键
        mod_codes = []
        for m in mods:
            kc = _MOD_KEYCODE[m]
            mod_codes.append(kc)
            ev = Quartz.CGEventCreateKeyboardEvent(None, kc, True)
            Quartz.CGEventSetFlags(ev, flags)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)
        for key in rest:
            try:
                kc, shift = _resolve_key(key)
            except ValueError:
                continue
            f = flags | (Quartz.kCGEventFlagMaskShift if shift else 0)
            self._post_key(kc, True, f)
            time.sleep(0.025)
            self._post_key(kc, False, f)
            time.sleep(0.02)
        for kc in reversed(mod_codes):
            ev = Quartz.CGEventCreateKeyboardEvent(None, kc, False)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def _paste_text(self, text: str) -> None:
        pb = AppKit.NSPasteboard.generalPasteboard()
        old = None
        try:
            old = pb.stringForType_(AppKit.NSPasteboardTypeString)
        except Exception:
            old = None
        try:
            pb.clearContents()
            pb.setString_forType_(text, AppKit.NSPasteboardTypeString)
            time.sleep(0.03)
            self.hotkey("cmd+v")
            time.sleep(0.15)
        finally:
            # 尽量恢复用户原剪贴板
            if old is not None:
                try:
                    time.sleep(0.05)
                    pb.clearContents()
                    pb.setString_forType_(old, AppKit.NSPasteboardTypeString)
                except Exception:
                    pass

    def type_text(self, text: str) -> None:
        if self.dry_run or not text:
            return
        text = str(text)
        # 纯 ASCII 短文本用 unicode 键盘事件（不污染剪贴板）；中文/长文本走剪贴板粘贴
        is_ascii = all(32 <= ord(ch) < 127 for ch in text)
        if is_ascii and "\n" not in text and len(text) <= 60:
            for ch in text:
                try:
                    kc, shift = _resolve_key(ch.lower() if ch.isalpha() else ch)
                except ValueError:
                    self._paste_text(ch)
                    continue
                flags = Quartz.kCGEventFlagMaskShift if (shift or ch.isupper()) else 0
                self._post_key(kc, True, flags)
                time.sleep(0.008)
                self._post_key(kc, False, flags)
                time.sleep(0.012)
            return
        self._paste_text(text)

    # ---------- 应用 ----------
    def open_app(self, name: str) -> bool:
        if self.dry_run:
            return True
        name = str(name).strip()
        if not name:
            return False
        for cmd in (["open", "-a", name], ["open", name]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
                if r.returncode == 0:
                    return True
            except Exception:
                continue
        return False

    # ---------- 紧急释放 ----------
    def release_all(self) -> None:
        try:
            for k in list(self._held):
                self.key_up(k)
        except Exception:
            pass
        if self._mouse_down:
            try:
                self.release_mouse(self._mouse_down)
            except Exception:
                pass
        self._held.clear()

    # ---------- 高层步骤执行 ----------
    def describe_step(self, step: dict[str, Any]) -> str:
        do = str(step.get("do", "")).lower()
        if do in ("click", "double_click", "right_click", "move"):
            return f"{do} ({round(float(step.get('x', 0)))},{round(float(step.get('y', 0)))})"
        if do == "drag":
            return f"drag ({round(float(step.get('x', 0)))},{round(float(step.get('y', 0)))})→({round(float(step.get('to_x', 0)))},{round(float(step.get('to_y', 0)))})"
        if do == "scroll":
            return f"scroll {step.get('direction', 'down')} x{step.get('notches', 1)} at ({round(float(step.get('x', 0)))},{round(float(step.get('y', 0)))})"
        if do == "type_text":
            t = str(step.get("text", ""))
            return "type_text " + (t if len(t) <= 40 else t[:40] + "…")
        if do == "hotkey":
            return f"hotkey {step.get('keys', '')}"
        if do in ("open_app", "task", "take_note", "pause", "wait"):
            return f"{do} {step.get('name') or step.get('text') or step.get('ms', '')}".strip()
        if do in ("hold", "release"):
            return f"{do} {step.get('keys') or step.get('button') or 'left'}"
        return str(do)

    def execute_step(self, step: dict[str, Any], to_points) -> dict[str, Any]:
        """执行单个 act 步骤。to_points(mx,my)->(gx,gy)。返回 {ok, desc, wait?}"""
        do = str(step.get("do", "")).lower()
        desc = self.describe_step(step)
        try:
            if do == "move":
                x, y = to_points(float(step.get("x", 0)), float(step.get("y", 0)))
                self.move(x, y, duration=min(0.3, float(step.get("ms", 120)) / 1000.0))
            elif do in ("click", "double_click", "right_click"):
                x, y = to_points(float(step.get("x", 0)), float(step.get("y", 0)))
                if do == "click":
                    self.click(x, y)
                elif do == "double_click":
                    self.click(x, y, count=2)
                else:
                    self.click(x, y, button="right")
            elif do == "drag":
                x, y = to_points(float(step.get("x", 0)), float(step.get("y", 0)))
                tx, ty = to_points(float(step.get("to_x", step.get("x", 0))), float(step.get("to_y", step.get("y", 0))))
                self.drag(x, y, tx, ty)
            elif do == "scroll":
                x, y = to_points(float(step.get("x", 0)), float(step.get("y", 0)))
                self.scroll(x, y, str(step.get("direction", "down")), int(step.get("notches", 1)))
            elif do == "type_text":
                self.type_text(str(step.get("text", "")))
            elif do == "hotkey":
                self.hotkey(str(step.get("keys", "")))
            elif do == "hold":
                keys = step.get("keys")
                button = step.get("button")
                if keys and str(keys).strip():
                    for k in str(keys).replace("+", " ").split():
                        self.key_down(k)
                elif button and str(button).strip():
                    self.hold_mouse(str(button))
                else:
                    self.hold_mouse("left")
            elif do == "release":
                keys = step.get("keys")
                button = step.get("button")
                if keys and str(keys).strip():
                    for k in str(keys).replace("+", " ").split():
                        self.key_up(k)
                elif button and str(button).strip():
                    self.release_mouse(str(button))
                else:
                    self.release_mouse("left")
            elif do == "open_app":
                ok = self.open_app(str(step.get("name", "")))
                if not ok:
                    return {"ok": False, "desc": desc, "error": f"无法打开应用: {step.get('name')}"}
            elif do == "pause":
                ms = max(0, min(12000, int(step.get("ms", 300))))
                time.sleep(ms / 1000.0)
            elif do == "wait":
                return {"ok": True, "desc": desc, "wait": "step"}
            elif do == "task":
                return {"ok": True, "desc": desc, "task": str(step.get("name", ""))}
            elif do == "take_note":
                return {"ok": True, "desc": desc, "note": str(step.get("text", ""))}
            else:
                return {"ok": False, "desc": desc, "error": f"不支持的步骤: {do}"}
            return {"ok": True, "desc": desc}
        except Exception as exc:
            return {"ok": False, "desc": desc, "error": f"{type(exc).__name__}: {exc}"}
