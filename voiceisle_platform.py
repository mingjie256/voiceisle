# -*- coding: utf-8 -*-
"""跨平台平台层选择器。

Windows -> voiceisle_win32（原始实现，保持行为不变）
macOS   -> voiceisle_macos（macOS 原生实现）
其他    -> 抛出明确错误（可由 voiceisle_macos 的通用部分兜底导入，但不受支持）
"""
from __future__ import annotations

import sys

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

if IS_WINDOWS:
    import voiceisle_win32 as _impl
elif IS_MACOS:
    import voiceisle_macos as _impl
else:
    raise SystemExit("声屿 VoiceIsle 目前仅支持 Windows 与 macOS。")


def __getattr__(name: str):
    return getattr(_impl, name)


def get_foreground_context() -> tuple[str, str, str]:
    """返回 (hint_line, fg_proc, fg_title)。Windows 下由 bridge 自行使用 Win32 实现。"""
    if IS_WINDOWS:
        return "", "", ""
    return _impl.get_foreground_context()
