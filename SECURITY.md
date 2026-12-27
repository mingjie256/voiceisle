# Security Policy

## Privacy & Local Security Design

**声屿 · VoiceIsle** is engineered with strict local-first security guarantees:

- **Zero Hardcoded Credentials or Endpoints**: Neither vision-gateway API keys nor ASR API keys/endpoints are embedded in the source code. Users configure their own OpenAI-compatible gateway and ASR interface.
- **Windows DPAPI Local Encryption**: On Windows, `GATEWAY_API_KEY`, `ASR_API_KEY`, and your 192-dim personal voiceprint embedding are encrypted with Windows DPAPI (`CryptProtectData`, bound to the current Windows user account) into `.gateway_key.dpapi`, `.asr_key.dpapi`, and `models/voiceprint.dpapi`. Plaintext secrets are scrubbed from `.env`.
- **50ms Local-Only UIA Guard**: High-risk click/Enter/password checks use single-point `IUIAutomation` (`TreeScope_Element`) on an isolated MTA COM worker with a strict 50ms timeout. No accessibility tree enumeration or UIA text is ever uploaded to any cloud model.
- **Read-Only Hard Lock**: When the user asks to only view, highlight, or explain, mutating `act` steps (`click`, `drag`, `type_text`, `hotkey`, `scroll`, `open_app`) are stripped server-side before reaching `sayhand.exe`.
- **Lock-Screen Auto-Mute & Capture Exclusion**: Automatically stops microphone ingestion when Windows is locked (`Win+L`) and hides VoiceIsle's own UI from DXGI screenshots via `WDA_EXCLUDEFROMCAPTURE`.
- **Desensitized Latency Timelines**: `logs/timelines/*.jsonl` records only stage timings (`cmd_id`, `stage`, `at_ms`, `delta_ms`, `ms`) without speech transcripts, screenshots, or coordinates.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories or email `asd550511919@gmail.com`. Do not open public issues containing live API keys, tokens, or personal audio logs.
