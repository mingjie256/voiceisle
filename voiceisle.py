# -*- coding: utf-8 -*-
"""Top-level launcher for 声屿 · VoiceIsle (Windows + macOS)."""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
for _p in (_ROOT / ".deps", _ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def main() -> None:
    if sys.platform == "darwin":
        from voiceisle_mac_app import main as mac_main
        mac_main()
    elif sys.platform == "win32":
        from voiceisle_ui import main as win_main
        win_main()
    else:
        raise SystemExit("声屿 · VoiceIsle 目前仅支持 Windows 与 macOS。")
    return None


if __name__ == "__main__":
    main()
