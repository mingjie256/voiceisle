# -*- coding: utf-8 -*-
"""macOS 语音采集：按住说话（PTT）与连续聆听，转写走桥接 /v1/audio/transcriptions。"""
from __future__ import annotations

import io
import threading
import time
import wave
from typing import Callable

import httpx

from voiceisle_audio import SmartUtteranceVAD, SAMPLE_RATE


def _to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


class VoiceEngine:
    def __init__(
        self,
        bridge_url: str,
        bridge_key: str,
        *,
        on_text: Callable[[str], None],
        on_error: Callable[[str], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        on_state: Callable[[str], None] | None = None,
    ) -> None:
        self.bridge_url = bridge_url.rstrip("/")
        self.bridge_key = bridge_key
        self.on_text = on_text
        self.on_error = on_error
        self.on_level = on_level
        self.on_state = on_state
        self._sd = None
        self._stream = None
        self._lock = threading.RLock()
        self._ptt_buf = bytearray()
        self._ptt_active = False
        self._live = False
        self._muted = False
        self._vad = None
        self._vad_reset_lock = threading.Lock()
        self._last_level_ts = 0.0
        self._httpx = httpx.Client(timeout=httpx.Timeout(connect=5.0, read=90.0, write=15.0, pool=5.0))

    # ------------------------------------------------------------ 基础
    def _ensure_sd(self):
        if self._sd is None:
            try:
                import sounddevice as sd  # type: ignore
            except Exception as exc:
                raise RuntimeError(f"sounddevice 未安装或无法加载: {exc}") from exc
            self._sd = sd
        return self._sd

    @property
    def available(self) -> bool:
        try:
            self._ensure_sd()
            self._sd.query_devices(kind="input")
            return True
        except Exception:
            return False

    @property
    def device_info(self) -> dict | None:
        try:
            sd = self._ensure_sd()
            d = sd.query_devices(kind="input")
            return {"name": d.get("name"), "samplerate": d.get("default_samplerate"), "channels": d.get("max_input_channels")}
        except Exception:
            return None

    def _emit(self, cb, *args):
        if cb:
            try:
                cb(*args)
            except Exception:
                pass

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted:
            self.stop_ptt()
            self._set_live(False)

    # ------------------------------------------------------------ PTT
    def start_ptt(self) -> bool:
        with self._lock:
            if self._ptt_active or self._live:
                return False
            try:
                sd = self._ensure_sd()
            except Exception as exc:
                self._emit(self.on_error, str(exc))
                return False
            self._ptt_buf = bytearray()
            self._ptt_active = True
            try:
                self._stream = sd.InputStream(
                    samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                    blocksize=800, callback=self._ptt_callback,
                )
                self._stream.start()
            except Exception as exc:
                self._ptt_active = False
                self._stream = None
                self._emit(self.on_error, f"打开麦克风失败: {exc}")
                return False
            self._emit(self.on_state, "recording")
            return True

    def _ptt_callback(self, indata, frames, time_info, status) -> None:
        if not self._ptt_active:
            return
        try:
            data = bytes(indata)
        except Exception:
            return
        with self._lock:
            if not self._ptt_active:
                return
            self._ptt_buf.extend(data)
            # 防止无限增长（最多 60 秒）
            if len(self._ptt_buf) > SAMPLE_RATE * 2 * 60:
                self._ptt_buf = self._ptt_buf[-SAMPLE_RATE * 2 * 30:]
        self._report_level(data)

    def stop_ptt(self) -> None:
        with self._lock:
            if not self._ptt_active:
                return
            self._ptt_active = False
            stream = self._stream
            self._stream = None
            pcm = bytes(self._ptt_buf)
            self._ptt_buf = bytearray()
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        self._emit(self.on_state, "idle")
        if len(pcm) < SAMPLE_RATE * 2 * 0.25:
            return
        if self._muted:
            return
        threading.Thread(target=self._transcribe_and_emit, args=(pcm,), name="voiceisle-asr-ptt", daemon=True).start()

    # ------------------------------------------------------------ 连续聆听
    def start_live(self) -> bool:
        with self._lock:
            if self._live or self._ptt_active:
                return False
            try:
                sd = self._ensure_sd()
            except Exception as exc:
                self._emit(self.on_error, str(exc))
                return False
            try:
                self._vad = SmartUtteranceVAD(use_neural=True, acoustic_mode="auto", preroll_chunks=12, eou_probe_ms=260, hangover_ms=500)
            except Exception:
                self._vad = SmartUtteranceVAD(use_neural=False, acoustic_mode="auto", preroll_chunks=12, eou_probe_ms=260, hangover_ms=500)
            self._live = True
            try:
                self._stream = sd.InputStream(
                    samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                    blocksize=320, callback=self._live_callback,
                )
                self._stream.start()
            except Exception as exc:
                self._live = False
                self._stream = None
                self._emit(self.on_error, f"打开麦克风失败: {exc}")
                return False
            self._emit(self.on_state, "live")
            return True

    def _live_callback(self, indata, frames, time_info, status) -> None:
        with self._lock:
            if not self._live or self._vad is None:
                return
            data = bytes(indata)
        self._report_level(data)
        if self._muted:
            return
        try:
            with self._vad_reset_lock:
                state, pcm = self._vad.feed(data)
        except Exception:
            return
        if state == "onset":
            self._emit(self.on_state, "speech")
            self._emit(self.on_level, 1.0)
        if state == "end" and pcm and len(pcm) > SAMPLE_RATE * 2 * 0.25:
            threading.Thread(target=self._transcribe_and_emit, args=(pcm,), name="voiceisle-asr-live", daemon=True).start()

    def _set_live(self, on: bool) -> None:
        with self._lock:
            if on and not self._live:
                self.start_live()
            elif not on and self._live:
                self._live = False
                stream = self._stream
                self._stream = None
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
                self._emit(self.on_state, "idle")

    def stop_live(self) -> None:
        self._set_live(False)

    @property
    def live_active(self) -> bool:
        return self._live

    # ------------------------------------------------------------ 转写
    def _report_level(self, pcm: bytes) -> None:
        if not self.on_level:
            return
        now = time.time()
        if now - self._last_level_ts < 0.06:
            return
        self._last_level_ts = now
        try:
            import array
            arr = array.array("h")
            arr.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
            if not arr:
                return
            rms = (sum(x * x for x in arr) / len(arr)) ** 0.5
            self._emit(self.on_level, min(1.0, rms / 4000.0))
        except Exception:
            pass

    def _transcribe_and_emit(self, pcm: bytes) -> None:
        text = self.transcribe(pcm)
        if text:
            self._emit(self.on_text, text)

    def transcribe(self, pcm: bytes) -> str:
        wav = _to_wav(pcm)
        try:
            headers = {}
            if self.bridge_key:
                headers["Authorization"] = f"Bearer {self.bridge_key}"
            r = self._httpx.post(
                f"{self.bridge_url}/v1/audio/transcriptions",
                files={"file": ("audio.wav", wav, "audio/wav")},
                headers=headers,
            )
            if r.status_code != 200:
                self._emit(self.on_error, f"ASR HTTP {r.status_code}: {r.text[:120]}")
                return ""
            data = r.json()
            return str(data.get("text") or "").strip()
        except Exception as exc:
            self._emit(self.on_error, f"ASR 失败: {type(exc).__name__}: {exc}")
            return ""

    def close(self) -> None:
        self._set_live(False)
        self.stop_ptt()
        try:
            self._httpx.close()
        except Exception:
            pass
