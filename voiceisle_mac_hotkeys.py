# -*- coding: utf-8 -*-
"""macOS 全局热键监听（CGEventTap）：
- 按住 F8 或 按住 Option+Space：按住说话（PTT）
- F9：切换连续聆听
- 连按两次 Esc：急停
需要“辅助功能”权限；权限缺失时会回调 on_error。
"""
from __future__ import annotations

import threading
import time
from typing import Callable

KEY_ESC = 53
KEY_SPACE = 49
KEY_F8 = 100
KEY_F9 = 101


class HotkeyMonitor:
    def __init__(
        self,
        *,
        on_ptt_down: Callable[[], None],
        on_ptt_up: Callable[[], None],
        on_toggle_live: Callable[[], None],
        on_emergency: Callable[[], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.on_ptt_down = on_ptt_down
        self.on_ptt_up = on_ptt_up
        self.on_toggle_live = on_toggle_live
        self.on_emergency = on_emergency
        self.on_error = on_error
        self._tap = None
        self._runloop = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._ptt_key: int | None = None
        self._last_esc = 0.0

    # ------------------------------------------------------------------ 状态
    @staticmethod
    def trusted() -> bool:
        try:
            import Quartz
            fn = getattr(Quartz, "AXIsProcessTrusted", None)
            if fn is None:
                return True
            return bool(fn())
        except Exception:
            return True

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> bool:
        if self._running:
            return True
        try:
            import Quartz
            import CoreFoundation as CF
        except Exception as exc:
            self._err(f"pyobjc 不可用: {exc}")
            return False
        if not self.trusted():
            self._err("未获得“辅助功能”权限：请在 系统设置 → 隐私与安全性 → 辅助功能 中勾选 VoiceIsle")
        self._running = True
        self._thread = threading.Thread(target=self._run, args=(Quartz, CF), name="voiceisle-hotkeys", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        # 只设置停止标志并唤醒热键线程的 RunLoop；
        # CGEventTap 的启用/禁用必须留在创建它的线程里做，否则会和事件回调并发崩溃。
        self._running = False
        rl = self._runloop
        if rl is not None:
            try:
                import CoreFoundation as CF
                CF.CFRunLoopStop(rl)
            except Exception:
                pass

    def _err(self, message: str) -> None:
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                pass

    # ------------------------------------------------------------------ 运行
    def _run(self, Quartz, CF) -> None:
        mask = (1 << Quartz.kCGEventKeyDown) | (1 << Quartz.kCGEventKeyUp)
        try:
            tap = Quartz.CGEventTapCreate(
                Quartz.kCGSessionEventTap,
                Quartz.kCGHeadInsertEventTap,
                Quartz.kCGEventTapOptionDefault,
                mask,
                self._make_callback(Quartz),
                None,
            )
        except Exception as exc:
            self._running = False
            self._err(f"创建事件监听失败: {exc}")
            return
        if tap is None:
            self._running = False
            self._err("无法创建事件监听：请在 系统设置 → 隐私与安全性 → 辅助功能 中授权 VoiceIsle 后重试")
            return
        self._tap = tap
        try:
            source = CF.CFMachPortCreateRunLoopSource(None, tap, 0)
            runloop = CF.CFRunLoopGetCurrent()
            self._runloop = runloop
            CF.CFRunLoopAddSource(runloop, source, CF.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(tap, True)
            CF.CFRunLoopRun()
        except Exception as exc:
            self._err(f"热键监听异常: {exc}")
        finally:
            self._running = False
            self._runloop = None
            try:
                Quartz.CGEventTapEnable(tap, False)
            except Exception:
                pass
            self._tap = None

    def _make_callback(self, Quartz):
        def callback(proxy, etype, event, refcon):
            consume = False
            try:
                consume = bool(self._handle(Quartz, etype, event))
            except Exception:
                consume = False
            # 返回 None 表示吞掉该按键事件，避免 Option+Space 在输入框里插入空格
            return None if consume else event
        return callback

    def _handle(self, Quartz, etype, event) -> bool:
        if etype == Quartz.kCGEventTapDisabledByTimeout or etype == Quartz.kCGEventTapDisabledByUserInput:
            tap = self._tap
            if tap is not None and self._running:
                try:
                    Quartz.CGEventTapEnable(tap, True)
                except Exception:
                    pass
            return False
        keycode = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
        flags = int(Quartz.CGEventGetFlags(event))
        alt = bool(flags & Quartz.kCGEventFlagMaskAlternate)
        repeat = bool(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat))

        if etype == Quartz.kCGEventKeyDown:
            if keycode == KEY_ESC:
                now = time.time()
                if now - self._last_esc <= 0.5:
                    self._last_esc = 0.0
                    self.on_emergency()
                else:
                    self._last_esc = now
                return False
            if self._ptt_key is not None:
                return False
            if keycode == KEY_F8 or (keycode == KEY_SPACE and alt):
                if repeat:
                    return True
                self._ptt_key = keycode
                self.on_ptt_down()
                return True
            elif keycode == KEY_F9:
                if not repeat:
                    self.on_toggle_live()
                return True
        elif etype == Quartz.kCGEventKeyUp:
            if self._ptt_key is not None and keycode == self._ptt_key:
                self._ptt_key = None
                self.on_ptt_up()
                return True
        return False
