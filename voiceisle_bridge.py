# -*- coding: utf-8 -*-
"""VoiceIsle Local Smart Bridge (http://127.0.0.1:18779)

Pure, zero-bloat fusion of:
  1. Native Rust `sayhand.exe` kernel (DXGI 30fps, 14px native grid, show_press red-ring zoom,
     Pointer Lease virtual cursor, Direct2D annotations, 5-layer pre-click guard).
  2. StarDive-class local audio engineering (`sayhand_audio.py`):
     - Streaming neural `FireRedVAD` (+ adaptive EnergyVAD noise-escape fallback, 500ms hangover)
     - 192-dim `ERes2NetV2` personal voiceprint lock (parallelized with ASR -> ~0ms added latency)
     - Win32 physical keyboard typing-noise gate (1.35s)
     - Optional zero-cost Windows native SAPI TTS spoken replies (`Esc`/speech interrupts instantly)
  3. Pluggable Custom ASR (`voiceisle_asr.py`: OpenAI-compatible HTTP Whisper/SenseVoice/Local or custom WS).
  4. Universal Multi-Tier Gateway Router (live catalog sync + 300s circuit breaker + SSE protocol
     normalization for `act` verbs, `look_closer` 4-field boxes, and duplicate-spam dedup).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import io
import json
import os
import re
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

import httpx
from aiohttp import web

# Enable Per-Monitor DPI Awareness v2 so physical UIA point probes match 1:1 on HiDPI displays
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

# Load local audio stack + pluggable universal ASR client
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# All VoiceIsle modules are self-contained in ROOT.

import voiceisle_asr as ml
import voiceisle_audio as sa
import voiceisle_fastlane as fl
import voiceisle_platform as sw


def _autoload_dotenv() -> None:
    env_p = ROOT / ".env"
    if not env_p.is_file():
        return
    try:
        for raw in env_p.read_text(encoding="utf-8-sig").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


_autoload_dotenv()


def _configure_system_proxy() -> None:
    """On macOS use the system HTTP(S) proxy when no proxy env var is configured."""
    if sys.platform != "darwin":
        return
    if any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")):
        return
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=3).stdout
        host = port = ""
        if re.search(r"HTTPSEnable\s*:\s*1", out):
            h = re.search(r"HTTPSProxy\s*:\s*(\S+)", out)
            p = re.search(r"HTTPSPort\s*:\s*(\d+)", out)
            if h and p:
                host, port = h.group(1), p.group(1)
        if not host and re.search(r"HTTPEnable\s*:\s*1", out):
            h = re.search(r"HTTPProxy\s*:\s*(\S+)", out)
            p = re.search(r"HTTPPort\s*:\s*(\d+)", out)
            if h and p:
                host, port = h.group(1), p.group(1)
        if host and port:
            proxy = f"http://{host}:{port}"
            os.environ.setdefault("HTTPS_PROXY", proxy)
            os.environ.setdefault("HTTP_PROXY", proxy)
            os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost,::1")
            os.environ.setdefault("no_proxy", "127.0.0.1,localhost,::1")
    except Exception:
        pass


_configure_system_proxy()


def _normalize_gateway_base(url: str) -> str:
    clean = (url or "https://api.openai.com").strip().rstrip("/")
    if clean.lower().endswith("/v1"):
        clean = clean[:-3].rstrip("/")
    return clean or "https://api.openai.com"


def _parse_model_aliases(raw: str) -> dict[str, str]:
    """Parse VOICEISLE_MODEL_MAP: JSON object or `a=b,c=d` pairs."""
    raw = (raw or "").strip()
    if not raw:
        return {}
    out: dict[str, str] = {}
    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if str(k).strip() and str(v).strip():
                        out[str(k).strip()] = str(v).strip()
            return out
        except Exception:
            return {}
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out[k.strip()] = v.strip()
    return out


def _localize_model_chain(
    chain: list[tuple[str, str]],
    aliases: dict[str, str],
    catalog: set[str],
) -> list[tuple[str, str]]:
    """Map VoiceIsle's internal model ids onto models the configured gateway actually serves."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for model, effort in chain:
        base = model
        if base.startswith("cn:"):
            base = base[3:]
        elif base.startswith("global:"):
            base = base[7:]
        target = aliases.get(model) or aliases.get(base)
        if not target:
            if not catalog or model in catalog:
                target = model
            elif base in catalog:
                target = base
            else:
                target = model
        if target in seen:
            continue
        seen.add(target)
        out.append((target, effort))
    return out


GATEWAY_BASE = _normalize_gateway_base(os.environ.get("VOICEISLE_GATEWAY_URL", "https://api.openai.com"))
MODEL_ALIASES = _parse_model_aliases(os.environ.get("VOICEISLE_MODEL_MAP", ""))
GATEWAY_KEY = sw.load_gateway_key_dpapi(root=ROOT)
ASR_URL = os.environ.get("VOICEISLE_ASR_URL", "").strip()
ASR_MODEL = os.environ.get("VOICEISLE_ASR_MODEL", "whisper-1").strip() or "whisper-1"
ASR_KEY = sw.load_asr_key_dpapi(root=ROOT) or GATEWAY_KEY

SAMPLE_RATE_IN = 24_000
SAMPLE_RATE_ASR = 16_000
CHUNK_MS = 20
CHUNK_BYTES_16K = SAMPLE_RATE_ASR * 2 * CHUNK_MS // 1000  # 640 bytes


def _log(msg: str) -> None:
    print(f"[bridge {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Win32 Physical Keyboard Typing-Noise Guard & Lightweight Foreground Focus
# ---------------------------------------------------------------------------

_TYPING_VKS = (
    [0x08, 0x09, 0x0D, 0x20]
    + list(range(0x30, 0x3A))
    + list(range(0x41, 0x5B))
    + list(range(0xBA, 0xC1))
    + list(range(0xDB, 0xE0))
)


def _any_typing_key_down() -> bool:
    if sys.platform != "win32":
        return False
    try:
        fn = ctypes.windll.user32.GetAsyncKeyState
        for vk in _TYPING_VKS:
            if fn(vk) & 0x8000:
                return True
    except Exception:
        pass
    return False


_IGNORE_WIN_TITLES = {
    "Program Manager",
    "Windows Input Experience",
    "Windows 输入体验",
    "Settings",
    "设置",
    "VoiceIsle",
    "声屿 · VoiceIsle",
    "声屿 VoiceIsle",
    "声屿 VoiceIsle Island",
    "Microsoft Text Input Application",
}


def _get_proc_basename(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = ctypes.c_uint32(260)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                return Path(buf.value).name
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _get_windows_context_full() -> tuple[str, str, str]:
    """Return `(hint_line, fg_proc, fg_title)` of active Win32 foreground window & top visible apps (<2ms)."""
    if sys.platform != "win32":
        try:
            return sw.get_foreground_context()
        except Exception:
            return "", "", ""
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        fg_hwnd = user32.GetForegroundWindow()
        fg_title, fg_proc = "", ""
        if fg_hwnd:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(fg_hwnd, buf, 256)
            fg_title = buf.value.strip()[:48]
            # Penetrate UWP / Store ApplicationFrameHost -> real CoreWindow process!
            _, fg_proc = sw.resolve_window_owner(int(fg_hwnd))

        others: list[str] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_cb(hwnd, _lparam):
            if len(others) >= 6:
                return False
            if hwnd == fg_hwnd or not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindowLongW(hwnd, -20) & 0x00000080:  # WS_EX_TOOLWINDOW
                return True
            buf = ctypes.create_unicode_buffer(128)
            if user32.GetWindowTextW(hwnd, buf, 128) > 0:
                t = buf.value.strip()
                if t and t not in _IGNORE_WIN_TITLES and not t.startswith(("SayHand", "声屿", "VoiceIsle")):
                    short = t[:32]
                    if short not in others:
                        others.append(short)
            return True

        user32.EnumWindows(_enum_cb, 0)
        fg_part = f"{fg_title or '桌面'}" + (f" ({fg_proc})" if fg_proc else "")
        hint = f"[Win焦点] 当前激活: {fg_part}" + (f" | 已开窗口: {' / '.join(others)}" if others else "")
        return hint, fg_proc, fg_title
    except Exception:
        return "", "", ""


def _get_windows_context_hint() -> str:
    return _get_windows_context_full()[0]


# ---------------------------------------------------------------------------
# Clean Universal Voice Intent Scorer (No Task-Specific Keyword Hacks!)
# ---------------------------------------------------------------------------

_STOP_OR_CONFIRM_RE = re.compile(
    r"(?:停下|停一下|停止|别动|住手|取消|不对|错了|算了|等等|等一下|先别|别点|不要发|不确认|确认发送|确认删除|确认)"
)
_FILLER_ONLY_RE = re.compile(r"^[嗯啊呃哦哎哈哼喂唉额呢吧嘛啦呀哟噢好行对是的,，。！？.!?、\s]+$")
_INCOMPLETE_TAIL_RE = re.compile(r"(?:然后|并且|而且|但是|因为|所以|把|在|去|帮我|给我|打开|输入|搜索|查找)$")
_COMPLEX_CUE_RE = re.compile(r"(?:然后|并且|接着|先.+再|对比|比较|整理|总结|分析|编写|制作|搭建|配置|安装)")


def _is_urgent_stop_or_confirm(text: str) -> bool:
    """True ONLY for concise (<=8 chars) unambiguous stop/confirm commands — never long background chatter!"""
    clean = re.sub(r"[，,。！？!?、；;：:\s]+", "", (text or "").strip())
    return bool(clean) and len(clean) <= 8 and bool(_STOP_OR_CONFIRM_RE.search(clean))


def _score_utterance(text: str, *, is_final: bool, is_probe: bool = False) -> tuple[float, float, str]:
    """Universal intent scoring: rejects pure filler grunts, detects stop/confirm & multi-step complexity."""
    s = text.strip()
    if not s:
        return 0.05, 0.0, "none"
    if _is_urgent_stop_or_confirm(s):
        return 0.98, 0.96, "direct"
    clean = re.sub(r"[，,。！？!?、；;：:\s]+", "", s)
    if not clean or _FILLER_ONLY_RE.match(s) or (len(clean) == 1 and clean not in ("停", "开", "关")):
        return 0.10, 0.05, "none"

    is_complex = bool(_COMPLEX_CUE_RE.search(s)) or (len(clean) >= 20 and len(re.findall(r"[，,、；;]", s)) >= 1)
    how = "think" if is_complex else "direct"
    if is_probe:
        return 0.85, 0.72, how
    if not is_final:
        return 0.85, 0.30, how
    return 0.96, 0.95, how


# ---------------------------------------------------------------------------
# Pure Structural SSE Normalizer (`act` verbs, `look_closer` 4-field box, spam dedup)
# ---------------------------------------------------------------------------

_DO_ALIAS = {
    "type": "type_text",
    "input": "type_text",
    "write": "type_text",
    "text": "type_text",
    "key": "hotkey",
    "press": "hotkey",
    "press_key": "hotkey",
    "shortcut": "hotkey",
    "dblclick": "double_click",
    "doubleclick": "double_click",
    "double-click": "double_click",
    "rclick": "right_click",
    "rightclick": "right_click",
    "right-click": "right_click",
    "sleep": "pause",
    "open": "open_app",
    "launch_app": "open_app",
    "launch": "open_app",
    "note": "take_note",
}


def _normalize_step_obj(step: Any) -> Any:
    if not isinstance(step, dict):
        return step
    out = dict(step)
    do_val = out.get("do")
    if isinstance(do_val, str):
        mapped = _DO_ALIAS.get(do_val.strip().lower())
        if mapped:
            out["do"] = mapped
            do_val = mapped
    if do_val == "hotkey":
        if "keys" not in out:
            for alt in ("key", "combo", "shortcut", "text"):
                if isinstance(out.get(alt), str):
                    out["keys"] = out.pop(alt)
                    break
        if isinstance(out.get("keys"), str):
            kmap = {
                "return": "enter", "control": "ctrl", "escape": "esc",
                "command": "win", "cmd": "win", "super": "win", "meta": "win",
                "windows": "win", "option": "alt", "del": "delete",
            }
            parts = [p.strip().lower() for p in re.split(r"[+\s]+", out["keys"]) if p.strip()]
            out["keys"] = "+".join(kmap.get(p, p) for p in parts)
    elif do_val == "type_text" and "text" not in out:
        for alt in ("content", "value", "input"):
            if isinstance(out.get(alt), str):
                out["text"] = out.pop(alt)
                break
    elif do_val == "open_app" and "name" not in out:
        for alt in ("app", "target", "text"):
            if isinstance(out.get(alt), str):
                out["name"] = out.pop(alt)
                break
    return out


def _normalize_act_arguments_json(args_str: str) -> str:
    try:
        obj = json.loads(args_str)
    except Exception:
        return args_str
    if not isinstance(obj, dict) or not isinstance(obj.get("steps"), list):
        return args_str
    raw_steps = [_normalize_step_obj(s) for s in obj["steps"]]
    deduped: list[Any] = []
    for st in raw_steps:
        if (
            deduped
            and isinstance(st, dict)
            and isinstance(deduped[-1], dict)
            and st.get("do") in ("click", "double_click", "right_click", "drag")
            and st == deduped[-1]
        ):
            continue
        deduped.append(st)
    obj["steps"] = deduped
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _normalize_act_delta_stream(buf: str) -> tuple[str, str]:
    def _repl_do(m: re.Match[str]) -> str:
        val = m.group(1).strip().lower()
        return f'"do":"{_DO_ALIAS.get(val, val)}"'

    fixed = re.sub(r'"do"\s*:\s*"([A-Za-z_-]+)"', _repl_do, buf)
    fixed = re.sub(r'"key"\s*:\s*"', '"keys":"', fixed)
    fixed = re.sub(r'"keys"\s*:\s*"return"', '"keys":"enter"', fixed, flags=re.I)
    fixed = re.sub(r'"keys"\s*:\s*"control\+', '"keys":"ctrl+', fixed, flags=re.I)
    fixed = re.sub(r'"keys"\s*:\s*"escape"', '"keys":"esc"', fixed, flags=re.I)

    m_tail = re.search(r'"(?:d(?:o"?(?:\s*:?\s*"?[A-Za-z_-]*)?)?|k(?:e(?:y"?(?:\s*:?\s*"?[A-Za-z_+-]*)?)?)?)$', fixed)
    if m_tail and len(fixed) - m_tail.start() <= 28:
        return fixed[: m_tail.start()], fixed[m_tail.start() :]
    return fixed, ""


def _normalize_box_arguments_json(args_str: str) -> str:
    """Repair `look_closer` JSON args (duplicate `to_x` -> `to_y`, aliases, missing `to_y`)."""
    raw = (args_str or "").strip()
    if not raw or raw == "{}":
        return args_str
    try:
        pairs = json.loads(raw, object_pairs_hook=list)
    except Exception:
        return args_str
    if not isinstance(pairs, list):
        return args_str

    out: dict[str, Any] = {}
    for k, v in pairs:
        kl = str(k).strip().lower()
        if kl == "to_x" and "to_x" in out and "to_y" not in out:
            out["to_y"] = v
        elif kl == "x" and "x" in out and "to_x" not in out:
            out["to_x"] = v
        elif kl == "y" and "y" in out and "to_y" not in out:
            out["to_y"] = v
        else:
            out[kl] = v

    for canon, alts in (("x", ("x1", "left")), ("y", ("y1", "top")), ("to_x", ("x2", "right")), ("to_y", ("y2", "bottom"))):
        if canon not in out:
            for a in alts:
                if a in out:
                    out[canon] = out.pop(a)
                    break

    def _as_int(val: Any) -> int | None:
        try:
            return int(round(float(val)))
        except Exception:
            return None

    x, y, to_x, to_y = _as_int(out.get("x")), _as_int(out.get("y")), _as_int(out.get("to_x")), _as_int(out.get("to_y"))
    if x is not None and y is not None:
        if to_x is None:
            to_x = min(1630, x + 360)
        if to_y is None:
            to_y = min(1015, y + 260)
        if to_x < x:
            x, to_x = to_x, x
        if to_y < y:
            y, to_y = to_y, y
        if to_x - x < 40:
            to_x = x + 120
        if to_y - y < 40:
            to_y = y + 120
        return json.dumps({"x": x, "y": y, "to_x": to_x, "to_y": to_y}, ensure_ascii=False, separators=(",", ":"))
    return args_str


# ---------------------------------------------------------------------------
# Universal Multi-Tier Gateway Router (Zero App-Specific Hacks!)
# ---------------------------------------------------------------------------

def _inspect_request_context(body: dict[str, Any]) -> tuple[bool, bool, bool]:
    """Return `(is_quick, is_think, has_red_ring)`."""
    inp = body.get("input")
    is_quick = isinstance(inp, str)
    eff = str(((body.get("reasoning") or {}).get("effort")) or "low").lower()
    is_think = eff in ("medium", "high", "max")
    has_red_ring = False
    if isinstance(inp, list) and inp:
        last_item = inp[-1]
        if isinstance(last_item, dict) and isinstance(last_item.get("content"), list):
            for part in last_item["content"]:
                if isinstance(part, dict) and part.get("type") == "input_text":
                    txt = str(part.get("text") or "")
                    if "middle of the red ring" in txt or "红圈" in txt:
                        has_red_ring = True
                        break
    return is_quick, is_think, has_red_ring


def _select_model_chain(req_model: str, *, is_quick: bool, is_think: bool, has_red_ring: bool) -> list[tuple[str, str]]:
    """Return ordered list of `(gateway_model_id, reasoning_effort)` with automatic failover."""
    m = (req_model or "gateway-pro").strip().lower()

    if is_quick:
        return [
            ("global:deepseek-v4.1-flash", "none"),
            ("cn:deepseek-v4.1-flash", "none"),
        ]

    if ":" in m:
        eff = "low" if is_think else "none"
        return [
            (req_model.strip(), eff),
            ("cn:kimi-k3.2-flash", "low"),
            ("global:kimi-k3.2-flash", "low"),
            ("global:deepseek-v4.1-flash", "none"),
        ]

    # Precision miss recovery (`show_press` red-circle 3x zoom crop) -> Kimi 1.1px sub-pixel sniper!
    if has_red_ring:
        return [
            ("cn:kimi-k3.2-flash", "low"),
            ("global:kimi-k3.2-flash", "low"),
            ("cn:glm-5.4", "low"),
            ("global:glm-5.4", "low"),
            ("cn:deepseek-v4.1-flash", "none"),
            ("global:deepseek-v4.1-flash", "none"),
        ]

    if m == "gateway-kimi":
        eff = "low" if is_think else "none"
        return [
            ("cn:kimi-k3.2-flash", eff),
            ("global:kimi-k3.2-flash", eff),
            ("cn:glm-5.4", "low"),
            ("global:glm-5.4", "low"),
            ("cn:deepseek-v4.1-flash", "none"),
        ]

    if m == "gateway-fast":
        if is_think:
            return [
                ("cn:kimi-k3.2-flash", "low"),
                ("global:kimi-k3.2-flash", "low"),
                ("cn:deepseek-v4.1-flash", "low"),
                ("global:glm-5.4", "low"),
            ]
        return [
            ("global:deepseek-v4.1-flash", "none"),
            ("cn:deepseek-v4.1-flash", "none"),
            ("cn:kimi-k3.2-flash", "none"),
        ]

    # Default `gateway-pro`: CN DeepSeek v4.1 Flash primary + Kimi 1.1px planning/red-ring + free Flash failover
    if is_think:
        return [
            ("cn:kimi-k3.2-flash", "low"),
            ("cn:deepseek-v4.1-flash", "low"),
            ("global:kimi-k3.2-flash", "low"),
            ("cn:glm-5.4", "low"),
            ("global:glm-5.4", "low"),
        ]
    return [
        ("cn:deepseek-v4.1-flash", "none"),
        ("global:deepseek-v4.1-flash", "none"),
        ("cn:kimi-k3.2-flash", "none"),
        ("global:kimi-k3.2-flash", "none"),
    ]


def _sanitize_body_for_model(
    orig_body: dict[str, Any],
    target_model: str,
    effort: str,
    *,
    strip_reasoning_history: bool,
    win_ctx: str = "",
) -> dict[str, Any]:
    body = json.loads(json.dumps(orig_body))
    body["model"] = target_model
    body.pop("service_tier", None)
    body.pop("store", None)
    body["reasoning"] = {"effort": effort}

    inp = body.get("input")
    if isinstance(inp, list):
        if strip_reasoning_history:
            inp = [it for it in inp if not (isinstance(it, dict) and it.get("type") == "reasoning")]
        last_user_idx = -1
        for i, it in enumerate(inp):
            if isinstance(it, dict) and it.get("role") == "user":
                last_user_idx = i
        # Prune stale images from earlier user turns (keep 100% of images in the latest turn)
        for i, it in enumerate(inp):
            if i < last_user_idx and isinstance(it, dict) and it.get("role") == "user" and isinstance(it.get("content"), list):
                it["content"] = [
                    {"type": "input_text", "text": "[previous frame omitted]"}
                    if (isinstance(part, dict) and part.get("type") == "input_image")
                    else part
                    for part in it["content"]
                ]
        # Place lightweight [Win焦点] right before "Screen now, WxH pixels:" on the latest user turn (100% KV-cache friendly)
        if win_ctx and last_user_idx >= 0:
            last_u = inp[last_user_idx]
            if isinstance(last_u.get("content"), list):
                img_pos = next(
                    (idx for idx, p in enumerate(last_u["content"]) if isinstance(p, dict) and p.get("type") == "input_image"),
                    len(last_u["content"]),
                )
                if img_pos > 0:
                    prev_p = last_u["content"][img_pos - 1]
                    if isinstance(prev_p, dict) and prev_p.get("type") == "input_text" and "pixels:" in str(prev_p.get("text") or ""):
                        img_pos -= 1
                last_u["content"].insert(img_pos, {"type": "input_text", "text": win_ctx})
        body["input"] = inp
    return body


# ---------------------------------------------------------------------------
# Bridge Server (HTTP + WebSocket via aiohttp)
# ---------------------------------------------------------------------------

class VoiceIsleBridge:
    def __init__(self, *, gateway_url: str, gateway_key: str) -> None:
        self.gateway_url = _normalize_gateway_base(gateway_url)
        self.gateway_key = gateway_key
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(45.0, connect=6.0),
            http2=False,
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=120.0),
        )
        self.asr = ml.UniversalASRClient(
            ml.ASRConfig(url=ASR_URL, model=ASR_MODEL, api_key=ASR_KEY, language="zh")
        )
        self.voiceprint = sa.PersonalVoiceprint()
        self.tts = sa.WindowsNativeTTS(enabled=False)
        self.fast_lane = fl.FastLaneMatcher()
        self.readonly_guard = fl.ReadOnlyGuard()
        self.app_notes = fl.AppNotesStore()
        self.uia_probe = sw.UiaRiskProbe(enabled=True, budget_ms=50)
        self.timeline = sw.TimelineLedger()

        self._last_visual_model: str = ""
        self._req_counter = 0
        self._fast_lane_hits = 0
        self._uia_guard_hits = 0
        self._model_cooldowns: dict[str, float] = {}
        self._live_catalog: set[str] = set()
        self._catalog_ts: float = 0.0

        # Live runtime preferences
        self._prefs_path = ROOT / "ui_prefs.json"
        self.muted: bool = False
        self.screen_locked: bool = False
        self.acoustic_mode: str = "auto"
        self.vad_rms: float = sa.ACOUSTIC_PRESETS["auto"]["rms_threshold"]
        self.neural_vad: bool = True
        self.voiceprint_enabled: bool = True
        self.fast_lane_enabled: bool = True
        self.uia_risk_guard: bool = True
        self.typing_gate: bool = True
        self.window_context_enabled: bool = True
        self.tts_enabled: bool = False
        self._load_prefs()
        self.tts.enabled = self.tts_enabled
        self.uia_probe.enabled = self.uia_risk_guard

        # Live telemetry for Desktop UI
        self.live_ws_connected: bool = False
        self.mic_level: float = 0.0
        self.speech_active: bool = False
        self.vad_backend: str = "FireRedVAD" if (self.neural_vad and sa.FIRERED_ONNX.is_file()) else "EnergyVAD"
        self.last_heard: str = ""
        self.last_rejected: str = ""
        self.last_model: str = ""
        self.last_tag: str = ""
        self.last_ttft_ms: int = 0
        self.last_total_ms: int = 0
        self.last_event_ts: float = time.time()
        self._active_vad: sa.SmartUtteranceVAD | None = None
        self._enrolling: bool = False

    def _load_prefs(self) -> None:
        try:
            if self._prefs_path.is_file():
                d = json.loads(self._prefs_path.read_text(encoding="utf-8-sig"))
                am = str(d.get("acoustic_mode", self.acoustic_mode))
                if am in sa.ACOUSTIC_PRESETS:
                    self.acoustic_mode = am
                    self.vad_rms = float(sa.ACOUSTIC_PRESETS[am]["rms_threshold"])
                if "vad_rms" in d:
                    self.vad_rms = float(d["vad_rms"])
                self.neural_vad = bool(d.get("neural_vad", self.neural_vad))
                self.voiceprint_enabled = bool(d.get("voiceprint_enabled", self.voiceprint_enabled))
                self.fast_lane_enabled = bool(d.get("fast_lane_enabled", self.fast_lane_enabled))
                self.uia_risk_guard = bool(d.get("uia_risk_guard", self.uia_risk_guard))
                self.typing_gate = bool(d.get("typing_gate", self.typing_gate))
                self.window_context_enabled = bool(d.get("window_context_enabled", self.window_context_enabled))
                self.tts_enabled = bool(d.get("tts_enabled", self.tts_enabled))
                if "voiceprint_threshold" in d:
                    self.voiceprint.threshold = max(0.30, min(0.80, float(d["voiceprint_threshold"])))
        except Exception:
            pass

    def _save_prefs(self) -> None:
        try:
            existing: dict[str, Any] = {}
            if self._prefs_path.is_file():
                try:
                    existing = json.loads(self._prefs_path.read_text(encoding="utf-8-sig"))
                except Exception:
                    existing = {}
            existing.update({
                "acoustic_mode": self.acoustic_mode,
                "vad_rms": round(self.vad_rms, 1),
                "neural_vad": self.neural_vad,
                "voiceprint_enabled": self.voiceprint_enabled,
                "voiceprint_threshold": round(self.voiceprint.threshold, 2),
                "fast_lane_enabled": self.fast_lane_enabled,
                "uia_risk_guard": self.uia_risk_guard,
                "typing_gate": self.typing_gate,
                "window_context_enabled": self.window_context_enabled,
                "tts_enabled": self.tts_enabled,
            })
            existing.pop("gateway_prompt_enabled", None)
            existing.pop("bystander_filter", None)
            self._prefs_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    async def _refresh_catalog(self) -> None:
        try:
            r = await self.http.get(
                f"{self.gateway_url}/v1/models",
                headers={"Authorization": f"Bearer {self.gateway_key}"},
                timeout=6.0,
            )
            if r.status_code == 200:
                ids = {str(m.get("id") or "") for m in r.json().get("data", []) if m.get("id")}
                if ids:
                    self._live_catalog = ids
                    self._catalog_ts = time.monotonic()
                    _log(f"Gateway live catalog synced: {len(ids)} models active")
        except Exception:
            pass

    async def start(self) -> None:
        self.asr.warm()
        asyncio.create_task(self._refresh_catalog())
        _log(
            f"Bridge ready -> gateway={self.gateway_url} | ASR={self.asr.mode_name}({self.asr.cfg.model}) | VAD={self.vad_backend} | "
            f"Voiceprint={'ON(enrolled)' if (self.voiceprint_enabled and self.voiceprint.enrolled) else 'standby'}"
        )

    async def close(self) -> None:
        self.tts.close()
        await self.http.aclose()
        await self.asr.close()

    # ---- Health, Status, Control, Voiceprint & TTS Endpoints ----
    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "gateway": self.gateway_url, "asr": self.asr.mode_name, "vad": self.vad_backend})

    async def handle_status(self, request: web.Request) -> web.Response:
        now_m = time.monotonic()
        active_cd = {m: round(until - now_m) for m, until in self._model_cooldowns.items() if until > now_m}
        return web.json_response({
            "ok": True,
            "gateway": self.gateway_url,
            "asr_configured": self.asr.cfg.is_configured,
            "asr_mode": self.asr.mode_name,
            "asr_model": self.asr.cfg.model,
            "live_ws": self.live_ws_connected,
            "muted": self.muted,
            "screen_locked": self.screen_locked,
            "mic_level": round(self.mic_level, 3),
            "speech_active": self.speech_active,
            "vad_backend": self.vad_backend,
            "acoustic_mode": self.acoustic_mode,
            "neural_vad": self.neural_vad,
            "vad_rms": round(self.vad_rms, 1),
            "fast_lane_enabled": self.fast_lane_enabled,
            "fast_lane_hits": self._fast_lane_hits,
            "uia_risk_guard": self.uia_risk_guard,
            "uia_guard_hits": self._uia_guard_hits,
            "readonly_active": self.readonly_guard.active,
            "app_notes_count": len(self.app_notes.load()),
            "voiceprint_available": self.voiceprint.model_available,
            "voiceprint_enrolled": self.voiceprint.enrolled,
            "voiceprint_enrolled_at": self.voiceprint.enrolled_at,
            "voiceprint_enabled": self.voiceprint_enabled,
            "voiceprint_threshold": round(self.voiceprint.threshold, 2),
            "voiceprint_last_score": round(self.voiceprint.last_score, 2),
            "enrolling": self._enrolling,
            "typing_gate": self.typing_gate,
            "window_context_enabled": self.window_context_enabled,
            "tts_enabled": self.tts_enabled,
            "heard": self.last_heard,
            "rejected": self.last_rejected,
            "last_model": self.last_model,
            "last_tag": self.last_tag,
            "last_ttft_ms": self.last_ttft_ms,
            "last_total_ms": self.last_total_ms,
            "requests": self._req_counter,
            "cooldowns": active_cd,
            "ts": self.last_event_ts,
        })

    async def handle_control(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        changed = False
        if "muted" in body:
            self.muted = bool(body["muted"])
            if self.muted:
                self.tts.stop()
                self.readonly_guard.reset()
        if "acoustic_mode" in body and str(body["acoustic_mode"]) in sa.ACOUSTIC_PRESETS:
            self.acoustic_mode = str(body["acoustic_mode"])
            self.vad_rms = float(sa.ACOUSTIC_PRESETS[self.acoustic_mode]["rms_threshold"])
            if self._active_vad is not None:
                self._active_vad.apply_acoustic_mode(self.acoustic_mode)
            changed = True
        if "vad_rms" in body and "acoustic_mode" not in body:
            self.vad_rms = max(160.0, min(1200.0, float(body["vad_rms"])))
            if self._active_vad is not None:
                self._active_vad.rms_threshold = self.vad_rms
            changed = True
        if "fast_lane_enabled" in body:
            self.fast_lane_enabled = bool(body["fast_lane_enabled"])
            changed = True
        if "uia_risk_guard" in body:
            self.uia_risk_guard = bool(body["uia_risk_guard"])
            self.uia_probe.enabled = self.uia_risk_guard
            changed = True
        if "neural_vad" in body:
            self.neural_vad = bool(body["neural_vad"])
            if self._active_vad is not None:
                self._active_vad.use_neural = self.neural_vad
                self.vad_backend = self._active_vad.backend_name
            changed = True
        if "voiceprint_enabled" in body:
            self.voiceprint_enabled = bool(body["voiceprint_enabled"])
            changed = True
        if "voiceprint_threshold" in body:
            self.voiceprint.threshold = max(0.30, min(0.80, float(body["voiceprint_threshold"])))
            changed = True
        if "typing_gate" in body:
            self.typing_gate = bool(body["typing_gate"])
            changed = True
        if "window_context_enabled" in body:
            self.window_context_enabled = bool(body["window_context_enabled"])
            changed = True
        if "tts_enabled" in body:
            self.tts_enabled = bool(body["tts_enabled"])
            self.tts.enabled = self.tts_enabled
            if not self.tts_enabled:
                self.tts.stop()
            changed = True
        if "asr_url" in body or "asr_model" in body:
            self.asr.update_config(
                url=str(body["asr_url"]) if "asr_url" in body else None,
                model=str(body["asr_model"]) if "asr_model" in body else None,
            )
        if body.get("clear_cooldowns"):
            self._model_cooldowns.clear()
            asyncio.create_task(self._refresh_catalog())
        if changed:
            self._save_prefs()
        return await self.handle_status(request)

    async def handle_voiceprint_enroll(self, request: web.Request) -> web.Response:
        if self._enrolling:
            return web.json_response({"ok": False, "error": "正在录制声纹中"}, status=409)
        self._enrolling = True
        was_muted = self.muted
        self.muted = True  # Pause live commands during enrollment
        self.tts.stop()
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        duration_s = max(4.0, min(12.0, float(body.get("duration_s", 8.0))))
        try:
            res = await asyncio.to_thread(self.voiceprint.enroll_from_mic, duration_s=duration_s)
            self.voiceprint_enabled = True
            self._save_prefs()
            _log(f"Personal voiceprint enrolled OK: {res}")
            return web.json_response(res)
        except Exception as exc:
            _log(f"Voiceprint enroll failed: {exc}")
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        finally:
            self.muted = was_muted
            self._enrolling = False

    async def handle_voiceprint_clear(self, request: web.Request) -> web.Response:
        self.voiceprint.clear_profile()
        _log("Personal voiceprint cleared")
        return await self.handle_status(request)

    async def handle_tts_stop(self, request: web.Request) -> web.Response:
        self.tts.stop()
        return web.json_response({"ok": True})

    async def handle_app_notes_get(self, request: web.Request) -> web.Response:
        _, fg_proc, fg_title = _get_windows_context_full()
        return web.json_response({"notes": self.app_notes.load(), "current_proc": fg_proc, "current_title": fg_title})

    async def handle_app_notes_post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        notes = body.get("notes")
        if not isinstance(notes, dict):
            return web.json_response({"error": "notes must be an object"}, status=400)
        saved = self.app_notes.save(notes)
        _log(f"App notes updated: {len(saved)} app(s)")
        return web.json_response({"ok": True, "notes": saved})

    async def handle_gateway_models(self, request: web.Request) -> web.Response:
        try:
            r = await self.http.get(
                f"{self.gateway_url}/v1/models",
                headers={"Authorization": f"Bearer {self.gateway_key}"},
                timeout=8.0,
            )
            if r.status_code != 200:
                return web.json_response({"models": [], "error": f"HTTP {r.status_code}"})
            out = []
            for m in sorted(r.json().get("data", []), key=lambda x: x.get("id", "")):
                mods = (m.get("modalities") or {}).get("input") or []
                if "image" in mods:
                    out.append({"id": m.get("id", ""), "credits": str(m.get("credits", ""))})
            return web.json_response({"models": out})
        except Exception as exc:
            return web.json_response({"models": [], "error": str(exc)[:120]})

    async def handle_models(self, request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": "gateway-pro"}, {"id": "gateway-fast"}, {"id": "gateway-kimi"}]})

    # ---- Pluggable Custom ASR for Push-to-Talk ----
    async def handle_transcribe(self, request: web.Request) -> web.Response:
        t0 = time.perf_counter()
        audio_bytes = b""
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name in ("file", "audio") or (part.filename or "").lower().endswith((".wav", ".pcm", ".mp3")):
                audio_bytes = await part.read(decode=False)
            else:
                await part.read()
        if not audio_bytes:
            return web.json_response({"error": "missing audio file"}, status=400)
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as w:
                sr, ch, raw_pcm = w.getframerate(), w.getnchannels(), w.readframes(w.getnframes())
        except Exception:
            sr, ch, raw_pcm = SAMPLE_RATE_IN, 1, audio_bytes
        res = await self.asr.recognize(raw_pcm, fmt="pcm", sample_rate=sr, channels=ch, language="zh")
        txt = (res.text or "").strip()
        _log(f"PTT ASR [{self.asr.mode_name}] ({(time.perf_counter() - t0)*1000:.0f}ms): {txt!r}")
        if res.error and not txt:
            return web.json_response({"error": res.error}, status=502)
        return web.json_response({"text": txt})

    # ---- Full-Duplex Hands-Free Live WebSocket (/live/sessions) ----
    async def handle_live_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=15.0, max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        _log("Live WS connected from sayhand.exe")

        started_at = time.monotonic()
        vad = sa.SmartUtteranceVAD(
            use_neural=self.neural_vad,
            acoustic_mode=self.acoustic_mode,
            preroll_chunks=12,
            eou_probe_ms=260,
            hangover_ms=500,
        )
        self._active_vad = vad
        self.vad_backend = vad.backend_name
        self.live_ws_connected = True

        typing_mute_until = 0.0
        last_lock_check = 0.0
        asr_sess: Any = None
        asr_opening = False
        asr_finishing = False
        latest_partial = ""
        emitted_text = ""
        last_decision_len = 0
        pending_chunks: list[bytes] = []
        audio_ms_total = 0

        async def _send_json(obj: dict[str, Any]) -> None:
            if not ws.closed:
                try:
                    await ws.send_str(json.dumps(obj, ensure_ascii=False))
                except Exception:
                    pass

        async def _emit_delta_and_decision(new_delta: str, full_text: str, *, is_final: bool, is_probe: bool = False) -> None:
            nonlocal last_decision_len
            p_addr, p_act, how = _score_utterance(full_text, is_final=is_final, is_probe=is_probe)
            if is_final and p_addr < 0.5:
                return
            if is_final:
                self.last_heard = full_text
                self.last_rejected = ""
                self.last_event_ts = time.time()
            if new_delta:
                await _send_json({"type": "session.input_transcript.delta", "delta": new_delta, "end_ms": audio_ms_total})
            if is_final or new_delta or len(full_text) >= last_decision_len + 3:
                last_decision_len = len(full_text)
                await _send_json({
                    "type": "decision.event",
                    "delegation_id": None,
                    "event": {
                        "decision": {
                            "answers": [
                                {"name": "addressed", "probability": p_addr},
                                {"name": "actionable", "probability": p_act},
                                {"name": "how", "choice": how},
                            ]
                        }
                    },
                })
                if is_final:
                    self.timeline.record("asr_final", tag=how)
                    _log(f"LIVE FINAL [{self.vad_backend}]: {full_text!r} -> addr={p_addr:.2f} how={how}")

        def _on_partial(text: str) -> None:
            nonlocal latest_partial, emitted_text
            if asr_finishing or asr_sess is None:
                return
            clean = text.strip()
            if not clean:
                return
            latest_partial = clean
            # Adaptive hangover: extend slightly if sentence pauses on a conjunction/verb
            vad.silence_chunks = max(40, round(800 / CHUNK_MS)) if _INCOMPLETE_TAIL_RE.search(clean.rstrip("，,、… ")) else max(1, round(500 / CHUNK_MS))

            # Immediate 0ms emit ONLY for concise (<=8 chars) unambiguous stop/confirm interrupts
            if _is_urgent_stop_or_confirm(clean):
                if clean.startswith(emitted_text) and len(clean) > len(emitted_text):
                    delta = clean[len(emitted_text):]
                    emitted_text = clean
                    asyncio.create_task(_emit_delta_and_decision(delta, clean, is_final=False))

        async def _open_asr(initial_pcm: bytes) -> None:
            nonlocal asr_sess, asr_opening, asr_finishing, latest_partial, emitted_text, last_decision_len
            if asr_sess is not None or asr_opening:
                return
            self.tts.stop()  # Immediately silence TTS when user begins speaking
            asr_opening = True
            asr_finishing = False
            latest_partial = ""
            emitted_text = ""
            last_decision_len = 0
            pending_chunks.clear()
            try:
                sess = self.asr.stream(fmt="pcm", sample_rate=SAMPLE_RATE_ASR, channels=1, language="zh", on_partial=_on_partial)
                await sess.start()
                if initial_pcm:
                    await sess.feed(initial_pcm)
                for p in pending_chunks:
                    await sess.feed(p)
                pending_chunks.clear()
                asr_sess = sess
            except Exception as exc:
                _log(f"ASR stream open error: {exc}")
                asr_sess = None
            finally:
                asr_opening = False

        async def _finish_asr(full_pcm: bytes | None = None) -> None:
            nonlocal asr_sess, asr_finishing, latest_partial, emitted_text
            asr_finishing = True
            if asr_sess is None and asr_opening:
                for _ in range(7):
                    await asyncio.sleep(0.05)
                    if asr_sess is not None or not asr_opening:
                        break
            sess, asr_sess = asr_sess, None
            fallback = latest_partial
            emitted_before = emitted_text
            pending_chunks.clear()

            async def _run_asr() -> str:
                txt = ""
                if sess is not None:
                    res = await sess.finish(timeout_s=12.0 if not self.asr.cfg.is_websocket else (0.75 if fallback else 1.5))
                    txt = (res.text or fallback).strip()
                    if res.error and not txt:
                        _log(f"ASR error [{self.asr.mode_name}]: {res.error}")
                if not txt and full_pcm and len(full_pcm) >= CHUNK_BYTES_16K * 6 and self.asr.cfg.is_websocket:
                    try:
                        res2 = await self.asr.recognize(full_pcm, fmt="pcm", sample_rate=SAMPLE_RATE_ASR, channels=1, language="zh")
                        txt = (res2.text or "").strip()
                    except Exception:
                        pass
                return txt

            async def _run_vp() -> tuple[bool, float]:
                if self.voiceprint_enabled and self.voiceprint.enrolled and full_pcm:
                    return await asyncio.to_thread(self.voiceprint.verify_pcm, full_pcm)
                return True, 1.0

            try:
                # Run ASR finalization and ERes2NetV2 voiceprint verification IN PARALLEL (~0ms added latency!)
                final_text, (vp_ok, vp_score) = await asyncio.gather(_run_asr(), _run_vp())
                if not final_text:
                    return
                if not vp_ok and not _is_urgent_stop_or_confirm(final_text):
                    self.last_rejected = f"非本人声纹 ({vp_score:.2f}): {final_text}"
                    self.last_event_ts = time.time()
                    _log(f"VOICEPRINT REJECTED (score={vp_score:.2f} < {self.voiceprint.threshold:.2f}): {final_text!r}")
                    return

                if final_text.startswith(emitted_before):
                    tail = final_text[len(emitted_before):]
                elif not emitted_before:
                    tail = final_text
                else:
                    lcp = 0
                    for a, b in zip(emitted_before, final_text):
                        if a == b:
                            lcp += 1
                        else:
                            break
                    # Avoid duplicating long sentences when final ASR merely adds punctuation or digit formatting
                    if lcp >= max(1, len(emitted_before) - 4) or (len(emitted_before) >= 12 and lcp >= int(len(emitted_before) * 0.65)):
                        tail = final_text[lcp:]
                    else:
                        tail = f"（{final_text}）"
                await _emit_delta_and_decision(tail, final_text, is_final=True)
            finally:
                latest_partial = ""
                emitted_text = ""
                asr_finishing = False

        async def _handle_eou_probe(probe_pcm: bytes) -> None:
            """Feature #4: 260ms speculative EOU probe (starts SayHand ~240ms early; merges if user keeps speaking)."""
            nonlocal emitted_text
            if asr_finishing or asr_sess is None:
                return
            cand = latest_partial.strip()
            clean = re.sub(r"[，,。！？!?、；;：:\s]+", "", cand)
            if len(clean) < 3 or _INCOMPLETE_TAIL_RE.search(cand.rstrip("，,、… ")):
                return
            if not cand.startswith(emitted_text) or len(cand) <= len(emitted_text):
                return
            # If voiceprint lock is active, verify probe audio before speculative emit so bystander speech never leaks!
            if self.voiceprint_enabled and self.voiceprint.enrolled:
                ok, _sc = await asyncio.to_thread(self.voiceprint.verify_pcm, probe_pcm)
                if not ok:
                    return
            if asr_finishing or not cand.startswith(emitted_text):
                return
            delta = cand[len(emitted_text):]
            emitted_text = cand
            await _emit_delta_and_decision(delta, cand, is_final=False, is_probe=True)

        async def _cancel_asr() -> None:
            nonlocal asr_sess, asr_finishing, latest_partial, emitted_text
            asr_finishing = True
            sess, asr_sess = asr_sess, None
            latest_partial, emitted_text = "", ""
            pending_chunks.clear()
            if sess is not None:
                asyncio.create_task(sess.cancel())
            asr_finishing = False

        try:
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    continue
                try:
                    ev = json.loads(msg.data)
                except Exception:
                    continue
                et = ev.get("type", "")
                if et == "session.start":
                    started_at = time.monotonic()
                    await _send_json({"type": "session.started"})
                    _log(f"Live WS session.started -> {self.vad_backend} + ASR({self.asr.mode_name}) ACTIVE")
                elif et == "session.close":
                    await _cancel_asr()
                    await _send_json({"type": "session.closed", "usage": {"seconds": round(time.monotonic() - started_at, 2)}})
                    break
                elif et == "session.input_audio.append":
                    b64 = ev.get("audio") or ""
                    if not b64:
                        continue
                    raw24 = base64.b64decode(b64)
                    audio_ms_total += int(round(len(raw24) / (SAMPLE_RATE_IN * 2) * 1000))
                    now = time.monotonic()
                    # Feature #5: Windows lock-screen auto-mute (checked every 0.8s, <0.1ms Win32 call)
                    if (now - last_lock_check) >= 0.8:
                        last_lock_check = now
                        self.screen_locked = sa.is_windows_screen_locked()
                    if self.muted or self._enrolling or self.screen_locked:
                        self.mic_level, self.speech_active = 0.0, False
                        if vad.active or asr_sess is not None:
                            vad.reset()
                            await _cancel_asr()
                        continue
                    if self.typing_gate and _any_typing_key_down():
                        typing_mute_until = now + 1.35
                    if now < typing_mute_until:
                        self.mic_level, self.speech_active = 0.0, False
                        if vad.active or asr_sess is not None:
                            vad.reset()
                            await _cancel_asr()
                        continue

                    pcm16 = ml.convert_pcm16_mono_16k(raw24, sample_rate=SAMPLE_RATE_IN, channels=1)
                    self.mic_level = min(1.0, sa.pcm16_rms(pcm16) / 2400.0)
                    for off in range(0, len(pcm16), CHUNK_BYTES_16K):
                        c20 = pcm16[off : off + CHUNK_BYTES_16K]
                        if len(c20) < CHUNK_BYTES_16K:
                            break
                        state, payload = vad.feed(c20)
                        self.speech_active = vad.active
                        if state == "onset" and payload:
                            self.timeline.record("vad_onset", tag=self.vad_backend)
                            asyncio.create_task(_open_asr(payload))
                        elif state == "speaking" and payload:
                            if asr_sess is not None:
                                try:
                                    await asr_sess.feed(payload)
                                except Exception:
                                    pass
                            elif asr_opening:
                                pending_chunks.append(payload)
                        elif state == "eou_probe" and payload:
                            self.timeline.record("eou_probe")
                            asyncio.create_task(_handle_eou_probe(payload))
                        elif state == "end":
                            self.speech_active = False
                            await _finish_asr(payload)
                        elif state == "cancel":
                            self.speech_active = False
                            await _cancel_asr()
        finally:
            await _cancel_asr()
            self.live_ws_connected = False
            self.speech_active = False
            self.mic_level = 0.0
            if self._active_vad is vad:
                self._active_vad = None
            _log("Live WS closed cleanly")
        return ws

    # ---- Clean Universal Gateway /v1/responses Router ----
    async def handle_responses(self, request: web.Request) -> web.StreamResponse:
        self._req_counter += 1
        rid = self._req_counter
        try:
            orig_body = await request.json()
        except Exception as exc:
            return web.json_response({"error": f"invalid json: {exc}"}, status=400)

        if time.monotonic() - self._catalog_ts > 300.0:
            asyncio.create_task(self._refresh_catalog())

        req_model = str(orig_body.get("model") or "gateway-pro")
        is_quick, is_think, has_red_ring = _inspect_request_context(orig_body)
        win_hint, fg_proc, fg_title = _get_windows_context_full() if not is_quick else ("", "", "")

        # Features #1 & #2: Turn inspection, Read-Only Hard Lock, and 1ms Deterministic Fast-Lane!
        ro_active = False
        screen_sz = (1638, 1022)
        already_confirmed = False
        if not is_quick:
            fresh_speech, nothing_new, screen_sz, tool_outputs = fl.extract_turn_meta(orig_body)
            ro_active = self.readonly_guard.update_from_speech(fresh_speech)
            # If SayHand just confirmed a risky step (`the user confirmed; do exactly this step now, once`), do not re-block!
            already_confirmed = any("the user confirmed" in out.lower() for _, out in tool_outputs[-3:])

            if self.fast_lane_enabled and not has_red_ring:
                # 1a) Instant 1ms `done()` follow-up after a 1-shot fast-lane command succeeded
                if self.fast_lane.match_followup_done(nothing_new, tool_outputs):
                    self.timeline.record("fast_lane_done", cmd_id=rid, ms=1)
                    return await self._emit_synthetic_sse(
                        request,
                        self.fast_lane.build_sse_events(fn_name="done", args_obj={}),
                        label="fast-lane:done",
                        rid=rid,
                    )
                # 1b) Instant 1ms local execution of unambiguous OS/browser command
                fl_hit = self.fast_lane.match(fresh_speech, screen_size=screen_sz, fg_proc=fg_proc, readonly=ro_active)
                if fl_hit is not None:
                    steps, label = fl_hit
                    self._fast_lane_hits += 1
                    self.timeline.record("fast_lane", cmd_id=rid, tag=label, ms=1)
                    return await self._emit_synthetic_sse(
                        request,
                        self.fast_lane.build_sse_events(fn_name="act", args_obj={"steps": steps}, mark_pending_done=True),
                        label=f"fast-lane:{label}",
                        rid=rid,
                    )

        chain = _select_model_chain(req_model, is_quick=is_quick, is_think=is_think, has_red_ring=has_red_ring)
        chain = _localize_model_chain(chain, MODEL_ALIASES, self._live_catalog)
        tag = "QUICK" if is_quick else ("READONLY" if ro_active else ("RED_RING" if has_red_ring else ("THINK" if is_think else "VISION")))

        # Build concise context line for latest turn only (Feature #2 readonly + Feature #3 per-app notes + [Win焦点])
        ctx_parts: list[str] = []
        if not is_quick:
            if self.window_context_enabled and win_hint:
                ctx_parts.append(win_hint)
            app_note = self.app_notes.match(fg_proc, fg_title)
            if app_note:
                ctx_parts.append(app_note)
            if ro_active:
                ctx_parts.append("[只读硬锁] 用户要求只看/标注/讲解：本轮已硬锁定禁止点击或键盘输入，请仅使用 draw/label/reply/look_closer/wait。")
        win_ctx = "\n".join(ctx_parts)
        headers = {
            "Authorization": f"Bearer {self.gateway_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        url = f"{self.gateway_url}/v1/responses"

        now_cb = time.monotonic()
        cat = self._live_catalog
        healthy = [(m, e) for (m, e) in chain if self._model_cooldowns.get(m, 0.0) <= now_cb and (not cat or m in cat)]
        cooling = [(m, e) for (m, e) in chain if (m, e) not in healthy]
        ordered_chain = healthy + cooling

        resp_stream: web.StreamResponse | None = None
        last_err = "no models available"

        for target_model, effort in ordered_chain:
            strip_hist = (not is_quick) and (bool(self._last_visual_model) and self._last_visual_model != target_model)
            fwd_body = _sanitize_body_for_model(orig_body, target_model, effort, strip_reasoning_history=strip_hist, win_ctx=win_ctx)
            t0 = time.perf_counter()
            ttft_ms = 0.0
            try:
                async with self.http.stream("POST", url, headers=headers, json=fwd_body) as up:
                    if up.status_code != 200:
                        err_txt = (await up.aread()).decode("utf-8", errors="replace")[:260]
                        last_err = f"HTTP {up.status_code} ({target_model}): {err_txt}"
                        if any(k in err_txt.lower() for k in ("no_healthy_account", "model_unavailable", "model_blocked")):
                            self._model_cooldowns[target_model] = time.monotonic() + 300.0
                        _log(f"#{rid} [{tag}] FAILOVER {target_model} -> {last_err[:120]}")
                        continue

                    act_item_ids: set[str] = set()
                    box_item_ids: set[str] = set()
                    held_act_added: dict[str, dict[str, Any]] = {}
                    rewritten_to_confirm: dict[str, str] = {}
                    delta_holdbacks: dict[str, str] = {}
                    box_buffers: dict[str, str] = {}
                    buffer_act_for_guard = (not is_quick) and (ro_active or (self.uia_risk_guard and not already_confirmed))
                    prepared = False
                    failed_before_emit = False

                    async for raw_line in up.aiter_lines():
                        if not raw_line or not raw_line.startswith("data: "):
                            continue
                        data_str = raw_line[6:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        try:
                            ev = json.loads(data_str)
                        except Exception:
                            continue

                        et = ev.get("type", "")
                        if et in ("error", "response.failed") and not prepared:
                            err_s = json.dumps(ev, ensure_ascii=False)[:220]
                            last_err = f"{target_model}: {err_s}"
                            if any(k in err_s.lower() for k in ("no_healthy_account", "model_unavailable", "model_blocked")):
                                self._model_cooldowns[target_model] = time.monotonic() + 300.0
                            _log(f"#{rid} [{tag}] IN-STREAM FAILOVER {target_model} -> {last_err[:120]}")
                            failed_before_emit = True
                            break

                        if not prepared:
                            resp_stream = web.StreamResponse(
                                status=200,
                                headers={"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache", "Connection": "keep-alive"},
                            )
                            await resp_stream.prepare(request)
                            prepared = True

                        if et == "response.output_item.added":
                            it = ev.get("item") or {}
                            if it.get("type") == "function_call":
                                iid, fname = str(it.get("id") or ""), str(it.get("name") or "")
                                if iid and fname == "act":
                                    act_item_ids.add(iid)
                                    delta_holdbacks[iid] = ""
                                    if buffer_act_for_guard:
                                        # Hold `output_item.added` briefly so UIA guard can cleanly rewrite to `ask_confirm` if risky!
                                        held_act_added[iid] = ev
                                        continue
                                elif iid and fname == "look_closer":
                                    box_item_ids.add(iid)
                                    box_buffers[iid] = ""
                        elif et == "response.function_call_arguments.delta":
                            if ttft_ms == 0.0:
                                ttft_ms = (time.perf_counter() - t0) * 1000.0
                            iid = str(ev.get("item_id") or "")
                            if iid in act_item_ids:
                                if iid in held_act_added:
                                    delta_holdbacks[iid] = delta_holdbacks.get(iid, "") + str(ev.get("delta") or "")
                                    continue
                                combined = delta_holdbacks.get(iid, "") + str(ev.get("delta") or "")
                                emit_now, hold = _normalize_act_delta_stream(combined)
                                delta_holdbacks[iid] = hold
                                if not emit_now:
                                    continue
                                ev["delta"] = emit_now
                            elif iid in box_item_ids:
                                box_buffers[iid] = box_buffers.get(iid, "") + str(ev.get("delta") or "")
                                continue
                        elif et == "response.function_call_arguments.done":
                            iid = str(ev.get("item_id") or "")
                            if iid in act_item_ids:
                                if iid in held_act_added:
                                    added_ev = held_act_added.pop(iid)
                                    raw_act = delta_holdbacks.pop(iid, "") or str(ev.get("arguments") or "")
                                    norm_a = _normalize_act_arguments_json(raw_act)
                                    final_args = norm_a
                                    if ro_active:
                                        final_args, was_blk = self.readonly_guard.sanitize_act_args(norm_a)
                                        if was_blk:
                                            self.timeline.record("readonly_block", cmd_id=rid)
                                            _log(f"#{rid} [READONLY] Hard-blocked mutating act steps on wire")
                                    elif self.uia_risk_guard and not already_confirmed:
                                        t_uia = time.perf_counter()
                                        risk_q, uia_diag = await asyncio.to_thread(
                                            self.uia_probe.evaluate_act_json, norm_a, screen_size=screen_sz
                                        )
                                        uia_ms = int(round((time.perf_counter() - t_uia) * 1000))
                                        if uia_diag:
                                            self.timeline.record("uia_probe", cmd_id=rid, tag=uia_diag, ms=uia_ms)
                                        if risk_q:
                                            self._uia_guard_hits += 1
                                            confirm_json = json.dumps({"what": risk_q}, ensure_ascii=False, separators=(",", ":"))
                                            rewritten_to_confirm[iid] = confirm_json
                                            added_ev["item"]["name"] = "ask_confirm"
                                            final_args = confirm_json
                                            _log(f"#{rid} [UIA-GUARD {uia_ms}ms] High-risk act -> ask_confirm ({uia_diag})")
                                        elif uia_diag.startswith("disabled("):
                                            _log(f"#{rid} [UIA-PROBE {uia_ms}ms] Landing note: {uia_diag}")
                                    assert resp_stream is not None
                                    await resp_stream.write(f"data: {json.dumps(added_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                                    await resp_stream.write(f"data: {json.dumps({'type': 'response.function_call_arguments.delta', 'item_id': iid, 'delta': final_args}, ensure_ascii=False)}\n\n".encode("utf-8"))
                                    ev["arguments"] = final_args
                                else:
                                    rem = delta_holdbacks.pop(iid, "")
                                    if rem and resp_stream is not None:
                                        rem_fixed, _ = _normalize_act_delta_stream(rem + " ")
                                        rem_fixed = rem_fixed[:-1]
                                        if rem_fixed:
                                            await resp_stream.write(f"data: {json.dumps({'type': 'response.function_call_arguments.delta', 'item_id': iid, 'delta': rem_fixed}, ensure_ascii=False)}\n\n".encode("utf-8"))
                                    if isinstance(ev.get("arguments"), str):
                                        ev["arguments"] = _normalize_act_arguments_json(ev["arguments"])
                            elif iid in box_item_ids:
                                raw_box = box_buffers.pop(iid, "") or str(ev.get("arguments") or "")
                                fixed_box = _normalize_box_arguments_json(raw_box)
                                if fixed_box and resp_stream is not None:
                                    await resp_stream.write(f"data: {json.dumps({'type': 'response.function_call_arguments.delta', 'item_id': iid, 'delta': fixed_box}, ensure_ascii=False)}\n\n".encode("utf-8"))
                                ev["arguments"] = fixed_box
                        elif et == "response.output_item.done":
                            out_it = ev.get("item")
                            if isinstance(out_it, dict) and out_it.get("type") == "function_call":
                                iid = str(out_it.get("id") or "")
                                if iid in held_act_added:
                                    # Fallback flush if upstream skipped `arguments.done`
                                    added_ev = held_act_added.pop(iid)
                                    assert resp_stream is not None
                                    await resp_stream.write(f"data: {json.dumps(added_ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                                if iid in rewritten_to_confirm:
                                    out_it["name"] = "ask_confirm"
                                    out_it["arguments"] = rewritten_to_confirm[iid]
                                else:
                                    fname, args_s = out_it.get("name"), out_it.get("arguments")
                                    if fname == "act" and isinstance(args_s, str):
                                        norm_a = _normalize_act_arguments_json(args_s)
                                        if ro_active:
                                            norm_a, _ = self.readonly_guard.sanitize_act_args(norm_a)
                                        out_it["arguments"] = norm_a
                                    elif fname == "look_closer" and isinstance(args_s, str):
                                        out_it["arguments"] = _normalize_box_arguments_json(args_s)
                        elif et == "response.completed":
                            resp_obj = ev.get("response") or {}
                            for out_it in resp_obj.get("output") or []:
                                if isinstance(out_it, dict) and out_it.get("type") == "function_call":
                                    iid = str(out_it.get("id") or "")
                                    if iid in rewritten_to_confirm:
                                        out_it["name"] = "ask_confirm"
                                        out_it["arguments"] = rewritten_to_confirm[iid]
                                        continue
                                    fname = out_it.get("name")
                                    args_s = out_it.get("arguments")
                                    if fname == "act" and isinstance(args_s, str):
                                        norm_a = _normalize_act_arguments_json(args_s)
                                        if ro_active:
                                            norm_a, _ = self.readonly_guard.sanitize_act_args(norm_a)
                                        out_it["arguments"] = norm_a
                                    elif fname == "look_closer" and isinstance(args_s, str):
                                        out_it["arguments"] = _normalize_box_arguments_json(args_s)
                                    elif fname == "reply" and isinstance(args_s, str) and self.tts_enabled:
                                        try:
                                            r_txt = str(json.loads(args_s).get("text") or "")
                                            if r_txt:
                                                self.tts.speak(r_txt)
                                        except Exception:
                                            pass
                            if not is_quick:
                                self._last_visual_model = target_model
                            tot_ms = (time.perf_counter() - t0) * 1000.0
                            self.last_model, self.last_tag = target_model, tag
                            self.last_ttft_ms, self.last_total_ms = int(round(ttft_ms or tot_ms)), int(round(tot_ms))
                            self.last_event_ts = time.time()
                            self.timeline.record("vlm_done", cmd_id=rid, tag=f"{tag}:{target_model}", ms=int(round(tot_ms)))
                            u = resp_obj.get("usage") or {}
                            _log(f"#{rid} [{tag}] {target_model} (eff={effort}) | ttft={ttft_ms:.0f}ms tot={tot_ms:.0f}ms in={u.get('input_tokens', 0)} out={u.get('output_tokens', 0)}")

                        assert resp_stream is not None
                        await resp_stream.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))

                    if failed_before_emit:
                        continue
                    if prepared and resp_stream is not None:
                        await resp_stream.write_eof()
                        return resp_stream
            except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
                return resp_stream or web.Response(status=499)
            except Exception as exc:
                if "closing transport" in str(exc).lower() or "reset" in str(exc).lower():
                    return resp_stream or web.Response(status=499)
                last_err = f"{target_model} exception: {type(exc).__name__}: {exc}"
                _log(f"#{rid} [{tag}] EXC FAILOVER -> {last_err[:140]}")
                if resp_stream is not None:
                    try:
                        await resp_stream.write(f"data: {json.dumps({'type': 'error', 'message': last_err}, ensure_ascii=False)}\n\n".encode("utf-8"))
                        await resp_stream.write_eof()
                    except Exception:
                        pass
                    return resp_stream

        return web.json_response({"error": {"message": last_err}}, status=502)

    async def _emit_synthetic_sse(self, request: web.Request, events: list[dict[str, Any]], *, label: str, rid: int) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache", "Connection": "keep-alive"},
        )
        await resp.prepare(request)
        for ev in events:
            await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        await resp.write_eof()
        self.last_model, self.last_tag = label, "FAST"
        self.last_ttft_ms, self.last_total_ms = 1, 1
        self.last_event_ts = time.time()
        _log(f"#{rid} [FAST-LANE 1ms] {label} (0 tokens!)")
        return resp


async def run_server(host: str, port: int) -> None:
    loop = asyncio.get_running_loop()
    orig_handler = loop.get_exception_handler()

    def _quiet_win_reset(lp, ctx):
        exc = ctx.get("exception")
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, OSError)) and getattr(exc, "winerror", None) in (10054, 10053, 64):
            return
        if orig_handler:
            orig_handler(lp, ctx)
        else:
            lp.default_exception_handler(ctx)

    loop.set_exception_handler(_quiet_win_reset)

    bridge = VoiceIsleBridge(gateway_url=GATEWAY_BASE, gateway_key=GATEWAY_KEY)
    await bridge.start()

    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.router.add_get("/health", bridge.handle_health)
    app.router.add_get("/status", bridge.handle_status)
    app.router.add_post("/control", bridge.handle_control)
    app.router.add_post("/voiceprint/enroll", bridge.handle_voiceprint_enroll)
    app.router.add_post("/voiceprint/clear", bridge.handle_voiceprint_clear)
    app.router.add_post("/tts/stop", bridge.handle_tts_stop)
    app.router.add_get("/app-notes", bridge.handle_app_notes_get)
    app.router.add_post("/app-notes", bridge.handle_app_notes_post)
    app.router.add_get("/gateway-models", bridge.handle_gateway_models)
    app.router.add_get("/v1/models", bridge.handle_models)
    app.router.add_get("/models", bridge.handle_models)
    app.router.add_post("/v1/responses", bridge.handle_responses)
    app.router.add_post("/responses", bridge.handle_responses)
    app.router.add_post("/v1/audio/transcriptions", bridge.handle_transcribe)
    app.router.add_post("/audio/transcriptions", bridge.handle_transcribe)
    app.router.add_post("/v1/tools/asr", bridge.handle_transcribe)
    app.router.add_get("/live/sessions", bridge.handle_live_ws)
    app.router.add_get("/v1/live/sessions", bridge.handle_live_ws)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    _log(f"声屿 · VoiceIsle Bridge listening on http://{host}:{port}")

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.cleanup()
        await bridge.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="VoiceIsle Bridge (Native SayHand + StarDive Audio + Gateway Router)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18779)
    args = ap.parse_args()
    try:
        asyncio.run(run_server(args.host, args.port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
