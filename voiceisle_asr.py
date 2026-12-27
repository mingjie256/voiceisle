# -*- coding: utf-8 -*-
"""VoiceIsle Pluggable Universal ASR Client (Zero Hardcoded Keys / Zero Proprietary Endpoints).

Supports ANY user-supplied speech-to-text interface:
  1. OpenAI-Compatible HTTP Transcription Endpoint (`http://` or `https://`):
     - OpenAI Whisper (`https://api.openai.com/v1/audio/transcriptions`, model `whisper-1`)
     - SiliconFlow SenseVoice (`https://api.siliconflow.cn/v1/audio/transcriptions`, model `FunAudioLLM/SenseVoiceSmall`)
     - Groq Whisper (`https://api.groq.com/openai/v1/audio/transcriptions`, model `whisper-large-v3-turbo`)
     - Local keyless Faster-Whisper / FunASR / Whisper.cpp (`http://127.0.0.1:8178/v1/audio/transcriptions`)
  2. Custom WebSocket Streaming Endpoint (`ws://` or `wss://`):
     - Sends raw 16kHz mono PCM16 binary frames, followed by JSON `{"type": "end"}`.
     - Reads JSON messages containing `{"text": "..."}` or `{"delta": "..."}` for partial/final transcripts.
     - Optional Bearer auth header when `api_key` is provided.

No API keys, endpoints, or device identifiers are hardcoded anywhere in this module.
"""
from __future__ import annotations

import array
import asyncio
import base64
from dataclasses import dataclass
import inspect
import io
import json
import os
import sys
import time
from typing import Any, Callable
import wave

import httpx

TARGET_RATE = 16_000


def convert_pcm16_mono_16k(
    pcm: bytes,
    *,
    sample_rate: int = TARGET_RATE,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    """Convert raw PCM bytes of any sample rate / channel count to 16kHz mono 16-bit LE PCM."""
    if not pcm:
        return b""
    if sample_width != 2:
        raise ValueError(f"Only 16-bit PCM (sample_width=2) is supported directly, got {sample_width * 8}-bit")
    if sample_rate <= 0 or channels < 1:
        raise ValueError(f"Invalid audio parameters: rate={sample_rate}, channels={channels}")

    usable = len(pcm) - (len(pcm) % (2 * channels))
    if usable <= 0:
        return b""
    if sample_rate == TARGET_RATE and channels == 1:
        return pcm[:usable]

    src = array.array("h")
    src.frombytes(pcm[:usable])
    if sys.byteorder == "big":
        src.byteswap()

    if channels > 1:
        n_frames = len(src) // channels
        if channels == 2:
            mono = array.array("h", ((src[i] + src[i + 1]) >> 1 for i in range(0, n_frames * 2, 2)))
        else:
            mono = array.array(
                "h",
                (sum(src[i : i + channels]) // channels for i in range(0, n_frames * channels, channels)),
            )
    else:
        mono = src

    if sample_rate == TARGET_RATE:
        if sys.byteorder == "big":
            mono.byteswap()
        return mono.tobytes()

    n_in = len(mono)
    n_out = max(1, int(n_in * TARGET_RATE / sample_rate))
    if sample_rate > TARGET_RATE and sample_rate % TARGET_RATE == 0:
        step = sample_rate // TARGET_RATE
        out = mono[: n_out * step : step]
    else:
        out = array.array("h", [0]) * n_out
        step_f = sample_rate / float(TARGET_RATE)
        last = n_in - 1
        for i in range(n_out):
            pos = i * step_f
            j = int(pos)
            if j >= last:
                out[i] = mono[last]
                continue
            a = mono[j]
            b = mono[j + 1]
            out[i] = int(a + (b - a) * (pos - j))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def pcm16_to_wav_bytes(pcm16: bytes, *, sample_rate: int = TARGET_RATE, channels: int = 1) -> bytes:
    """Wrap raw 16-bit LE PCM bytes into a standard RIFF/WAV container in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16)
    return buf.getvalue()


def _normalize_http_asr_url(url: str) -> str:
    """Accept either full `/v1/audio/transcriptions` URL or a base `/v1` URL."""
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    low = u.lower()
    if low.startswith(("ws://", "wss://")):
        return u
    if low.endswith("/audio/transcriptions"):
        return u
    if low.endswith("/v1"):
        return f"{u}/audio/transcriptions"
    return u


def _mimo_chat_endpoint(url: str) -> str:
    """Resolve a MiMo-V2.5-ASR ``/v1/chat/completions`` endpoint from a user-supplied URL."""
    u = (url or "").strip().rstrip("/")
    low = u.lower()
    if low.endswith("/chat/completions"):
        return u
    if low.endswith("/audio/transcriptions"):
        return u[: -len("/audio/transcriptions")] + "/chat/completions"
    if low.endswith("/v1"):
        return f"{u}/chat/completions"
    return f"{u}/v1/chat/completions"


def _invoke_cb(cb: Callable[[str], Any] | None, text: str) -> None:
    if cb is None:
        return
    try:
        res = cb(text)
        if inspect.isawaitable(res):
            asyncio.create_task(res)
    except Exception:
        pass


@dataclass
class ASRConfig:
    url: str = ""
    model: str = "whisper-1"
    api_key: str = ""
    language: str = "zh"
    timeout_s: float = 15.0

    @classmethod
    def from_env(cls, *, fallback_api_key: str = "") -> "ASRConfig":
        return cls(
            url=os.environ.get("VOICEISLE_ASR_URL", "").strip(),
            model=os.environ.get("VOICEISLE_ASR_MODEL", "whisper-1").strip() or "whisper-1",
            api_key=os.environ.get("ASR_API_KEY", "").strip() or fallback_api_key,
            language=os.environ.get("VOICEISLE_ASR_LANGUAGE", "zh").strip() or "zh",
        )

    @property
    def normalized_url(self) -> str:
        return _normalize_http_asr_url(self.url)

    @property
    def is_websocket(self) -> bool:
        return self.normalized_url.lower().startswith(("ws://", "wss://"))

    @property
    def is_configured(self) -> bool:
        return bool(self.normalized_url)

    @property
    def is_mimo_chat(self) -> bool:
        model = (self.model or "").strip().lower()
        proto = os.environ.get("VOICEISLE_ASR_PROTOCOL", "").strip().lower()
        return (
            proto in ("mimo-chat", "mimo_chat", "mimo")
            or model.startswith("mimo") and "asr" in model
            or self.normalized_url.lower().endswith("/chat/completions")
        )

    @property
    def mode_name(self) -> str:
        if not self.is_configured:
            return "unconfigured"
        if self.is_websocket:
            return "custom-ws"
        return "mimo-chat" if self.is_mimo_chat else "openai-http"


@dataclass
class ASRResult:
    text: str
    error: str | None = None
    latency_ms: float = 0.0
    endpoint: str = ""

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class StreamingSession:
    """Unified streaming session supporting both OpenAI-compatible HTTP ASR and custom WebSocket ASR."""

    def __init__(
        self,
        client: "UniversalASRClient",
        *,
        fmt: str = "pcm",
        sample_rate: int = TARGET_RATE,
        channels: int = 1,
        language: str | None = None,
        on_partial: Callable[[str], Any] | None = None,
    ) -> None:
        self._client = client
        self.cfg = client.cfg
        self.fmt = fmt
        self.sample_rate = sample_rate
        self.channels = channels
        self.language = (language or self.cfg.language or "zh").strip()
        self.on_partial = on_partial

        self._pcm_buf = bytearray()
        self._ws: Any = None
        self._recv_task: asyncio.Task | None = None
        self._done_ev = asyncio.Event()
        self._latest = ""
        self._error: str | None = None
        self._closed = False
        self._t0 = 0.0

    async def __aenter__(self) -> "StreamingSession":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if not self._closed:
            if exc_type is not None:
                await self.cancel()
            else:
                await self.finish()

    async def start(self) -> None:
        self._t0 = time.perf_counter()
        if not self.cfg.is_configured:
            self._error = "ASR endpoint not configured (set VOICEISLE_ASR_URL in Settings or .env)"
            return
        if self.cfg.is_websocket:
            try:
                import websockets

                extra_headers = {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}
                sig = inspect.signature(websockets.connect)
                kw: dict[str, Any] = {"open_timeout": min(6.0, self.cfg.timeout_s)}
                if extra_headers:
                    if "additional_headers" in sig.parameters:
                        kw["additional_headers"] = extra_headers
                    elif "extra_headers" in sig.parameters:
                        kw["extra_headers"] = extra_headers
                self._ws = await websockets.connect(self.cfg.normalized_url, **kw)
                self._recv_task = asyncio.create_task(self._ws_recv_loop())
            except Exception as exc:
                self._error = f"ASR WebSocket connect failed: {exc}"
                self._ws = None

    async def _ws_recv_loop(self) -> None:
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    txt = raw.decode("utf-8", errors="ignore").strip()
                    if txt:
                        self._latest = txt
                        _invoke_cb(self.on_partial, self._latest)
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    txt = str(raw).strip()
                    if txt:
                        self._latest = txt
                        _invoke_cb(self.on_partial, self._latest)
                    continue
                if isinstance(d, dict):
                    if d.get("error"):
                        self._error = str(d["error"])
                    if isinstance(d.get("text"), str) and d["text"].strip():
                        self._latest = d["text"].strip()
                        _invoke_cb(self.on_partial, self._latest)
                    elif isinstance(d.get("delta"), str) and d["delta"]:
                        self._latest = (self._latest + d["delta"]).strip()
                        _invoke_cb(self.on_partial, self._latest)
                    if d.get("is_final") or d.get("final") or str(d.get("type") or "").lower() in ("final", "done", "completed"):
                        self._done_ev.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._done_ev.set()

    async def feed(self, chunk: bytes, *, flush: bool = False) -> None:
        del flush
        if self._closed or not chunk:
            return
        if self.fmt == "pcm" and (self.sample_rate != TARGET_RATE or self.channels != 1):
            chunk = convert_pcm16_mono_16k(chunk, sample_rate=self.sample_rate, channels=self.channels)
        self._pcm_buf.extend(chunk)
        if self._ws is not None:
            try:
                await self._ws.send(chunk)
            except Exception as exc:
                self._error = f"ASR WebSocket send failed: {exc}"

    async def finish(self, *, timeout_s: float | None = None) -> ASRResult:
        if self._closed:
            return self._build_result()
        self._closed = True
        wait_s = timeout_s if timeout_s is not None else self.cfg.timeout_s

        if not self.cfg.is_configured:
            return self._build_result()

        if self._ws is not None:
            try:
                await self._ws.send(json.dumps({"type": "end", "language": self.language, "model": self.cfg.model}))
                try:
                    await asyncio.wait_for(self._done_ev.wait(), timeout=max(0.5, wait_s))
                except asyncio.TimeoutError:
                    pass
            except Exception as exc:
                if not self._latest and not self._error:
                    self._error = str(exc)
            finally:
                await self._teardown_ws()
            return self._build_result()

        # OpenAI-compatible HTTP transcription fallback / default path
        if len(self._pcm_buf) < 640:
            return self._build_result()
        res = await self._client._transcribe_http(
            bytes(self._pcm_buf),
            language=self.language,
            timeout_s=max(2.0, wait_s),
        )
        self._latest = res.text
        self._error = res.error
        return self._build_result()

    async def cancel(self) -> None:
        self._closed = True
        self._pcm_buf.clear()
        await self._teardown_ws()

    async def _teardown_ws(self) -> None:
        if self._recv_task is not None and not self._recv_task.done():
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._ws is not None:
            ws, self._ws = self._ws, None
            try:
                await ws.close()
            except Exception:
                pass

    def _build_result(self) -> ASRResult:
        dt = (time.perf_counter() - self._t0) * 1000.0 if self._t0 else 0.0
        return ASRResult(
            text=self._latest.strip(),
            error=self._error if not self._latest.strip() else None,
            latency_ms=round(dt, 1),
            endpoint=self.cfg.normalized_url,
        )


class UniversalASRClient:
    """Reusable client for any user-supplied HTTP (OpenAI-compatible) or WebSocket ASR API."""

    def __init__(self, cfg: ASRConfig | None = None) -> None:
        self.cfg = cfg or ASRConfig.from_env()
        self._http: httpx.AsyncClient | None = None

    @property
    def mode_name(self) -> str:
        return self.cfg.mode_name

    def update_config(
        self,
        *,
        url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        language: str | None = None,
    ) -> None:
        if url is not None:
            self.cfg.url = url.strip()
        if model is not None:
            self.cfg.model = model.strip() or "whisper-1"
        if api_key is not None:
            self.cfg.api_key = api_key.strip()
        if language is not None:
            self.cfg.language = language.strip() or "zh"

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.cfg.timeout_s, connect=5.0),
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
            )
        return self._http

    def warm(self) -> None:
        """No-op hook kept for symmetrical lifecycle management."""
        return None

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    def stream(
        self,
        *,
        fmt: str = "pcm",
        sample_rate: int = TARGET_RATE,
        channels: int = 1,
        language: str | None = None,
        on_partial: Callable[[str], Any] | None = None,
    ) -> StreamingSession:
        return StreamingSession(
            self,
            fmt=fmt,
            sample_rate=sample_rate,
            channels=channels,
            language=language,
            on_partial=on_partial,
        )

    async def recognize(
        self,
        audio: bytes,
        *,
        fmt: str = "pcm",
        sample_rate: int = TARGET_RATE,
        channels: int = 1,
        language: str | None = None,
        on_partial: Callable[[str], Any] | None = None,
    ) -> ASRResult:
        if not audio:
            return ASRResult(text="", endpoint=self.cfg.normalized_url)
        if not self.cfg.is_configured:
            return ASRResult(
                text="",
                error="ASR endpoint not configured (set VOICEISLE_ASR_URL in Settings or .env)",
            )
        pcm16 = (
            convert_pcm16_mono_16k(audio, sample_rate=sample_rate, channels=channels)
            if fmt == "pcm"
            else audio
        )
        if self.cfg.is_websocket:
            async with self.stream(
                fmt="pcm",
                sample_rate=TARGET_RATE,
                channels=1,
                language=language,
                on_partial=on_partial,
            ) as sess:
                await sess.feed(pcm16)
                return await sess.finish()
        return await self._transcribe_http(
            pcm16,
            language=(language or self.cfg.language or "zh").strip(),
            timeout_s=self.cfg.timeout_s,
        )

    async def _transcribe_http(self, pcm16: bytes, *, language: str, timeout_s: float) -> ASRResult:
        t0 = time.perf_counter()
        url = self.cfg.normalized_url
        if not url:
            return ASRResult(text="", error="ASR endpoint not configured")
        wav_bytes = pcm16_to_wav_bytes(pcm16, sample_rate=TARGET_RATE, channels=1)
        if self.cfg.is_mimo_chat:
            return await self._transcribe_mimo_chat(wav_bytes, language=language, timeout_s=max(timeout_s, 30.0), t0=t0)
        headers: dict[str, str] = {}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        data: dict[str, str] = {"model": self.cfg.model or "whisper-1"}
        if language and language.lower() != "auto":
            data["language"] = language.split("-")[0].lower()
        try:
            client = self._ensure_http()
            r = await client.post(
                url,
                headers=headers,
                data=data,
                files={"file": ("audio.wav", wav_bytes, "audio/wav")},
                timeout=timeout_s,
            )
            dt = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return ASRResult(
                    text="",
                    error=f"HTTP {r.status_code}: {r.text[:200]}",
                    latency_ms=round(dt, 1),
                    endpoint=url,
                )
            ctype = (r.headers.get("content-type") or "").lower()
            if "json" in ctype:
                payload = r.json()
                txt = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
            else:
                txt = r.text.strip()
            return ASRResult(text=txt, latency_ms=round(dt, 1), endpoint=url)
        except Exception as exc:
            dt = (time.perf_counter() - t0) * 1000.0
            return ASRResult(text="", error=f"{type(exc).__name__}: {exc}", latency_ms=round(dt, 1), endpoint=url)

    async def _transcribe_mimo_chat(self, wav_bytes: bytes, *, language: str, timeout_s: float, t0: float) -> ASRResult:
        """MiMo-V2.5-ASR uses ``/v1/chat/completions`` with an ``input_audio`` content part."""
        url = _mimo_chat_endpoint(self.cfg.normalized_url)
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        audio_b64 = base64.b64encode(wav_bytes).decode("ascii")
        body: dict[str, Any] = {
            "model": self.cfg.model or "mimo-v2.5-asr",
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": "data:audio/wav;base64," + audio_b64},
                }],
            }],
        }
        if language and language.lower() != "auto":
            body["asr_options"] = {"language": language.split("-")[0].lower()}
        try:
            client = self._ensure_http()
            r = await client.post(url, headers=headers, json=body, timeout=timeout_s)
            dt = (time.perf_counter() - t0) * 1000.0
            if r.status_code != 200:
                return ASRResult(text="", error=f"HTTP {r.status_code}: {r.text[:200]}", latency_ms=round(dt, 1), endpoint=url)
            payload = r.json()
            txt = ""
            choices = payload.get("choices") if isinstance(payload, dict) else None
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    txt = "".join(
                        (c.get("text") if isinstance(c, dict) else c)
                        for c in content
                        if isinstance(c, (dict, str)) and (isinstance(c, str) or isinstance(c.get("text"), str))
                    )
                elif isinstance(content, str):
                    txt = content
            return ASRResult(text=txt.strip(), latency_ms=round(dt, 1), endpoint=url)
        except Exception as exc:
            dt = (time.perf_counter() - t0) * 1000.0
            return ASRResult(text="", error=f"{type(exc).__name__}: {exc}", latency_ms=round(dt, 1), endpoint=url)
