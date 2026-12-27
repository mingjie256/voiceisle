# Contributing to 声屿 · VoiceIsle

Thank you for helping improve **声屿 · VoiceIsle**!

## Development Setup

```powershell
git clone https://github.com/mingjie256/voiceisle.git
cd voiceisle
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python scripts/download_models.py --vad-only   # or omit --vad-only to include ERes2NetV2 voiceprint model
```

Copy `.env.example` to `.env` (or configure directly in the UI) with your own OpenAI-compatible gateway and ASR interface.

## Module Architecture

| Module | Responsibility |
| :--- | :--- |
| `voiceisle.py` | Clean top-level launcher |
| `voiceisle_ui.py` | HiDPI dark settings panel, minimize-to-tray lifecycle, DPAPI key management |
| `voiceisle_island.py` | Native Win32 `UpdateLayeredWindow` per-pixel alpha AI Dynamic Island & System Tray |
| `voiceisle_bridge.py` | Local HTTP/WebSocket bridge, gateway router, SSE normalizer, circuit breaker |
| `voiceisle_asr.py` | Pluggable zero-secret ASR client (OpenAI-compatible HTTP + custom WebSocket) |
| `voiceisle_audio.py` | Streaming neural `FireRedVAD`, 260ms speculative EOU, `ERes2NetV2` voiceprint, Windows SAPI TTS |
| `voiceisle_fastlane.py` | 1ms deterministic OS/browser fast-lane, Read-Only hard lock, per-app scoped notes |
| `voiceisle_win32.py` | DPAPI, Win32 `JobObject`, UWP `CoreWindow` penetration, 50ms single-point UIA guard, `TimelineLedger` |

## Checks Before Opening a PR

```powershell
python -m py_compile voiceisle.py voiceisle_asr.py voiceisle_audio.py voiceisle_bridge.py voiceisle_fastlane.py voiceisle_island.py voiceisle_ui.py voiceisle_win32.py scripts/download_models.py
python -m unittest discover -s tests -v
```

Please make sure your PR contains **zero API keys, private IPs, personal paths, or logs**.
