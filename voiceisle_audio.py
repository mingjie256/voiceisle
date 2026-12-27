# -*- coding: utf-8 -*-
"""SayHand Pro Professional Audio Stack (FireRedVAD + ERes2NetV2 Voiceprint + Native Windows TTS).

Clean, standalone, zero-bloat audio engineering modules:
  1. `FireRedStreamingVAD`: Real-time 16 kHz streaming neural VAD (`firered_vad.onnx` + `cmvn.json`)
     paired with an adaptive EnergyVAD + noise-escape fallback (<0.5ms CPU per 20ms frame).
  2. `PersonalVoiceprint`: 3D-Speaker `ERes2NetV2` (192-dim Chinese/multilingual 16 kHz ONNX)
     speaker verification + 10-second microphone enrollment. Rejects room chatter & videos at the
     neural acoustic layer without brittle keyword allowlists.
  3. `WindowsNativeTTS`: Zero-cost Windows SAPI voice output on an isolated COM STA thread,
     instantly interruptible when the user speaks or presses Esc.
"""
from __future__ import annotations

import ctypes
import json
import math
import queue
import struct
import sys
import threading
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import numpy as np
try:  # macOS 上允许不装 onnxruntime：自动退回 EnergyVAD，声纹功能不可用但不影响使用
    import onnxruntime as ort
except Exception:  # pragma: no cover
    ort = None  # type: ignore[assignment]

SAMPLE_RATE = 16_000
CHUNK_MS = 20
CHUNK_SAMPLES = SAMPLE_RATE * CHUNK_MS // 1000  # 320 samples
CHUNK_BYTES = CHUNK_SAMPLES * 2  # 640 bytes (PCM16 mono)

MODELS_DIR = Path(__file__).resolve().parent / "models"
FIRERED_ONNX = MODELS_DIR / "firered_vad.onnx"
FIRERED_CMVN = MODELS_DIR / "cmvn.json"
ERES2NET_ONNX = MODELS_DIR / "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx"
VOICEPRINT_FILE = MODELS_DIR / "voiceprint.json"
VOICEPRINT_DPAPI = MODELS_DIR / "voiceprint.dpapi"

try:
    import voiceisle_platform as _sw
except Exception:
    _sw = None

EMBEDDING_DIM = 192
DEFAULT_VP_THRESHOLD = 0.48

# Feature #5: 3-Mode Acoustic Calibration Presets (StarDive `mic_calibration.py`-inspired)
ACOUSTIC_PRESETS: dict[str, dict[str, Any]] = {
    "quiet": {"label": "安静房间", "neural_threshold": 0.42, "rms_threshold": 220.0, "onset_chunks": 2, "adaptive": False},
    "auto": {"label": "自动自适应", "neural_threshold": 0.50, "rms_threshold": 340.0, "onset_chunks": 3, "adaptive": True},
    "nearfield": {"label": "嘈杂近场", "neural_threshold": 0.62, "rms_threshold": 560.0, "onset_chunks": 4, "adaptive": True},
}


def is_windows_screen_locked() -> bool:
    """Fast (<0.1ms) Win32 check: True when workstation is locked (Win+L / LockApp / Secure Desktop)."""
    if sys.platform != "win32":
        try:
            return bool(_sw.is_screen_locked()) if _sw is not None else False
        except Exception:
            return False
    try:
        user32 = ctypes.windll.user32
        hdesk = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not hdesk:
            return True  # Secure Desktop / Lock screen blocks OpenInputDesktop
        try:
            buf = ctypes.create_unicode_buffer(128)
            needed = ctypes.c_uint32(0)
            if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                if buf.value.lower() in ("winlogon", "screen-saver"):
                    return True
        finally:
            user32.CloseDesktop(hdesk)
        # Also detect Windows 10/11 LockApp foreground window
        fg = user32.GetForegroundWindow()
        if fg == 0:
            return False
        tbuf = ctypes.create_unicode_buffer(64)
        user32.GetWindowTextW(fg, tbuf, 64)
        if tbuf.value.strip() in ("Windows 默认锁屏界面", "Windows Default Lock Screen"):
            return True
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Kaldi-Compatible 80-dim 16 kHz Log-Mel Filterbank (Shared by FireRedVAD & ERes2NetV2)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _mel_tables() -> tuple[np.ndarray, np.ndarray]:
    bins = 1127.0 * np.log1p(np.arange(257, dtype=np.float64) * (16000.0 / 512.0) / 700.0)
    edges = np.linspace(1127.0 * np.log1p(20.0 / 700.0), bins[-1], 82)
    # Triangular Mel filters across 80 bands
    low = edges[:-2]
    center = edges[1:-1]
    high = edges[2:]
    up = (bins[:, None] - low[None, :]) / np.maximum(center - low, 1e-12)[None, :]
    down = (high[None, :] - bins[:, None]) / np.maximum(high - center, 1e-12)[None, :]
    filters = np.maximum(0.0, np.minimum(up, down)).astype(np.float32)
    window = (np.hanning(400) ** 0.85).astype(np.float32)
    return window, filters


def extract_fbank_80(samples_f32: np.ndarray) -> np.ndarray:
    """Compute Kaldi-style 80-dim log-Mel filterbanks (25ms frame, 10ms hop)."""
    if len(samples_f32) < 400:
        return np.empty((0, 80), dtype=np.float32)
    window, filters = _mel_tables()
    frames = np.lib.stride_tricks.sliding_window_view(samples_f32, 400)[::160].copy()
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1]
    frames[:, 0] *= 0.03
    spec = np.fft.rfft(frames * window, n=512)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)
    return np.log(np.maximum(power @ filters, np.finfo(np.float32).eps))


def pcm16_rms(chunk: bytes) -> float:
    n = len(chunk) // 2
    if n == 0:
        return 0.0
    arr = np.frombuffer(chunk[: n * 2], dtype="<i2").astype(np.float32)
    return float(np.sqrt(np.mean(arr * arr)))


def pcm16_dbfs(chunk: bytes) -> float:
    r = pcm16_rms(chunk)
    return -120.0 if r <= 1e-6 else 20.0 * math.log10(r / 32768.0)


# ---------------------------------------------------------------------------
# 1. Streaming Neural FireRedVAD (+ Adaptive Energy Noise-Escape Fallback)
# ---------------------------------------------------------------------------

class _FireRedEngine:
    """Low-level stateful ONNX runner for streaming FireRedVAD (20ms PCM16 chunks)."""

    def __init__(self, onnx_path: Path = FIRERED_ONNX, cmvn_path: Path = FIRERED_CMVN) -> None:
        stats = json.loads(cmvn_path.read_text(encoding="utf-8"))
        self._means = np.asarray(stats["means"], dtype=np.float32)
        self._scale = np.asarray(stats["inv_stddevs"], dtype=np.float32)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self._sess = ort.InferenceSession(str(onnx_path), opts, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self) -> None:
        self._overlap = np.zeros(240, dtype=np.float32)
        self._cache = {f"cache_{i}": np.zeros((1, 128, 10), dtype=np.float32) for i in range(8)}

    def prob(self, pcm20: bytes) -> float:
        if len(pcm20) != CHUNK_BYTES:
            return 0.0
        cur = np.frombuffer(pcm20, dtype="<i2").astype(np.float32)
        samples = np.concatenate((self._overlap, cur))
        feats = (extract_fbank_80(samples) - self._means) * self._scale
        outputs = self._sess.run(None, {"feat": feats[None], **self._cache})
        probs = outputs[0]
        for i in range(8):
            self._cache[f"cache_{i}"] = outputs[i + 1]
        self._overlap[:] = samples[-240:]
        return float(probs[0, -1, 0])


class SmartUtteranceVAD:
    """Utterance detector powered by neural FireRedVAD + 3-mode acoustics + speculative EOU probe.

    Yields ('idle'|'onset'|'speaking'|'eou_probe'|'end'|'cancel', pcm_or_None) per 20ms 16kHz PCM16 chunk.
    """

    def __init__(
        self,
        *,
        use_neural: bool = True,
        acoustic_mode: str = "auto",
        neural_threshold: float | None = None,
        rms_threshold: float | None = None,
        preroll_chunks: int = 12,  # 240ms preroll
        onset_chunks: int | None = None,
        eou_probe_ms: int = 260,   # Feature #4: speculative early EOU probe at 260ms silence
        hangover_ms: int = 500,    # StarDive-benchmarked 500ms full hangover
        max_utterance_s: float = 28.0,
    ) -> None:
        self.use_neural = use_neural
        self.acoustic_mode = acoustic_mode if acoustic_mode in ACOUSTIC_PRESETS else "auto"
        preset = ACOUSTIC_PRESETS[self.acoustic_mode]
        self.neural_threshold = float(preset["neural_threshold"] if neural_threshold is None else neural_threshold)
        self.rms_threshold = float(preset["rms_threshold"] if rms_threshold is None else rms_threshold)
        self.onset_chunks = int(preset["onset_chunks"] if onset_chunks is None else onset_chunks)
        self.adaptive_floor = bool(preset["adaptive"])
        self.eou_probe_chunks = max(1, round(eou_probe_ms / CHUNK_MS))
        self.silence_chunks = max(1, round(hangover_ms / CHUNK_MS))
        self.max_chunks = int(max_utterance_s * 1000 / CHUNK_MS)
        self._preroll: deque[bytes] = deque(maxlen=preroll_chunks)

        self._neural: _FireRedEngine | None = None
        if FIRERED_ONNX.is_file() and FIRERED_CMVN.is_file():
            try:
                self._neural = _FireRedEngine()
            except Exception:
                self._neural = None

        self.active = False
        self.voiced_run = 0
        self.silence_run = 0
        self.voiced_total = 0
        self.total_chunks = 0
        self.last_prob = 0.0
        self.noise_floor_rms = max(100.0, self.rms_threshold * 0.42)
        self.peak_db = -120.0
        self._steady_low_run = 0
        self._probe_fired = False
        self._buf = bytearray()

    def apply_acoustic_mode(self, mode: str) -> None:
        m = mode if mode in ACOUSTIC_PRESETS else "auto"
        self.acoustic_mode = m
        p = ACOUSTIC_PRESETS[m]
        self.neural_threshold = float(p["neural_threshold"])
        self.rms_threshold = float(p["rms_threshold"])
        self.onset_chunks = int(p["onset_chunks"])
        self.adaptive_floor = bool(p["adaptive"])
        self.noise_floor_rms = max(100.0, self.rms_threshold * 0.42)

    @property
    def backend_name(self) -> str:
        return "FireRedVAD" if (self.use_neural and self._neural is not None) else "EnergyVAD"

    def reset(self, *, reset_neural: bool = False) -> None:
        self.active = False
        self.voiced_run = 0
        self.silence_run = 0
        self.voiced_total = 0
        self.total_chunks = 0
        self.peak_db = -120.0
        self._steady_low_run = 0
        self._probe_fired = False
        self._buf.clear()
        if reset_neural and self._neural is not None:
            self._neural.reset()

    def _is_voiced(self, chunk: bytes) -> bool:
        rms = pcm16_rms(chunk)
        # Adaptive ambient floor calibration during idle silence (handles AC/fan noise smoothly)
        base_gate = max(95.0, self.rms_threshold * 0.45)
        if self.adaptive_floor:
            min_gate = max(base_gate, min(self.noise_floor_rms * 1.9, 900.0))
        else:
            min_gate = base_gate

        if self.use_neural and self._neural is not None:
            p = self._neural.prob(chunk)
            self.last_prob = p
            voiced = (p >= self.neural_threshold) and (rms >= min_gate)
            if not voiced and not self.active:
                self.noise_floor_rms = 0.97 * self.noise_floor_rms + 0.03 * rms
            return voiced

        dyn = max(self.rms_threshold, min(self.noise_floor_rms * 2.2, 1500.0))
        if rms < dyn:
            self.noise_floor_rms = 0.96 * self.noise_floor_rms + 0.04 * rms
            self.last_prob = 0.0
            return False
        self.last_prob = 1.0
        return True

    def feed(self, chunk: bytes) -> tuple[str, bytes | None]:
        voiced = self._is_voiced(chunk)
        db = pcm16_dbfs(chunk)

        if not self.active:
            self._preroll.append(chunk)
            if voiced:
                self.voiced_run += 1
                if self.voiced_run >= self.onset_chunks:
                    self.active = True
                    self.silence_run = 0
                    self.voiced_total = self.voiced_run
                    self.total_chunks = len(self._preroll)
                    self.peak_db = db
                    self._steady_low_run = 0
                    self._probe_fired = False
                    self._buf = bytearray(b"".join(self._preroll))
                    return "onset", bytes(self._buf)
            else:
                self.voiced_run = 0
            return "idle", None

        self._buf.extend(chunk)
        self.total_chunks += 1
        if db > self.peak_db:
            self.peak_db = db

        if db < self.peak_db - 10.0 and not voiced:
            self._steady_low_run += 1
        else:
            self._steady_low_run = 0

        if voiced:
            self.silence_run = 0
            self._probe_fired = False  # User resumed speaking -> cancel probe & keep merging!
            self.voiced_total += 1
            if self.total_chunks >= self.max_chunks:
                pcm = bytes(self._buf)
                self.reset()
                return "end", pcm
            return "speaking", chunk

        self.silence_run += 1
        if self.silence_run >= self.silence_chunks or self._steady_low_run >= 38:
            pcm = bytes(self._buf)
            voiced_ms = self.voiced_total * CHUNK_MS
            self.reset()
            if voiced_ms >= 140:
                return "end", pcm
            return "cancel", None

        # Feature #4: Speculative EOU probe at 260ms silence (fires once per pause, keeps listening for merge!)
        if not self._probe_fired and self.silence_run == self.eou_probe_chunks and (self.voiced_total * CHUNK_MS) >= 180:
            self._probe_fired = True
            return "eou_probe", bytes(self._buf)

        return "speaking", chunk


# ---------------------------------------------------------------------------
# 2. Personal Voiceprint Lock (3D-Speaker ERes2NetV2 192-dim ONNX)
# ---------------------------------------------------------------------------

class PersonalVoiceprint:
    """10-second personal speaker enrollment & real-time cosine verification via ERes2NetV2."""

    def __init__(self, *, threshold: float = DEFAULT_VP_THRESHOLD) -> None:
        self.threshold = threshold
        self._sess: ort.InferenceSession | None = None
        self._lock = threading.Lock()
        self._profile: np.ndarray | None = None
        self._enrolled_at: str = ""
        self.last_score: float = 0.0
        self._load_profile()

    @property
    def model_available(self) -> bool:
        return ERES2NET_ONNX.is_file()

    @property
    def enrolled(self) -> bool:
        return self._profile is not None

    @property
    def enrolled_at(self) -> str:
        return self._enrolled_at

    def _ensure_session(self) -> ort.InferenceSession:
        with self._lock:
            if self._sess is None:
                if not ERES2NET_ONNX.is_file():
                    raise FileNotFoundError(f"Missing speaker model: {ERES2NET_ONNX}")
                if ort is None:
                    raise RuntimeError("onnxruntime 未安装，无法使用声纹功能（pip install onnxruntime）")
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 2
                opts.inter_op_num_threads = 1
                opts.log_severity_level = 3
                self._sess = ort.InferenceSession(str(ERES2NET_ONNX), opts, providers=["CPUExecutionProvider"])
            return self._sess

    def _load_profile(self) -> None:
        raw_text = ""
        if VOICEPRINT_DPAPI.is_file() and _sw is not None:
            try:
                raw_text = _sw.dpapi_unprotect(VOICEPRINT_DPAPI.read_bytes()).decode("utf-8")
            except Exception:
                raw_text = ""
        if not raw_text and VOICEPRINT_FILE.is_file():
            try:
                raw_text = VOICEPRINT_FILE.read_text(encoding="utf-8")
                # Auto-migrate legacy plaintext voiceprint.json to Windows DPAPI encrypted blob
                if raw_text and _sw is not None and sys.platform in ("win32", "darwin"):
                    try:
                        enc = _sw.dpapi_protect(raw_text.encode("utf-8"), description="VoiceIsleVoiceprint")
                        VOICEPRINT_DPAPI.write_bytes(enc)
                        if _sw.dpapi_unprotect(VOICEPRINT_DPAPI.read_bytes()).decode("utf-8") == raw_text:
                            VOICEPRINT_FILE.unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                raw_text = ""
        if not raw_text:
            return
        try:
            d = json.loads(raw_text)
            vec = np.asarray(d["embedding"], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if vec.shape == (EMBEDDING_DIM,) and np.isfinite(norm) and norm > 0:
                self._profile = vec / norm
                self._enrolled_at = str(d.get("enrolled_at", ""))
        except Exception:
            self._profile = None

    def clear_profile(self) -> None:
        self._profile = None
        self._enrolled_at = ""
        self.last_score = 0.0
        for p in (VOICEPRINT_DPAPI, VOICEPRINT_FILE):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def extract_embedding(self, pcm16: bytes, *, min_s: float = 0.45) -> np.ndarray | None:
        """Compute L2-normalized 192-dim speaker embedding from 16 kHz mono PCM16 bytes."""
        n = len(pcm16) // 2
        if n < int(SAMPLE_RATE * min_s):
            return None
        samples = np.frombuffer(pcm16[: n * 2], dtype="<i2").astype(np.float32) / 32768.0
        # Trim leading/trailing silence
        active = np.flatnonzero(np.abs(samples) > 0.008)
        if active.size < int(SAMPLE_RATE * min_s * 0.5):
            return None
        speech = samples[max(0, int(active[0]) - 800) : min(len(samples), int(active[-1]) + 800)]
        if len(speech) < int(SAMPLE_RATE * min_s):
            return None

        feats = extract_fbank_80(speech)
        if feats.shape[0] < 25:
            return None
        # Model metadata: feature_normalize_type = "global-mean"
        feats = feats - feats.mean(axis=0, keepdims=True)
        sess = self._ensure_session()
        in_name = sess.get_inputs()[0].name
        emb = sess.run(None, {in_name: feats[None, :, :]})[0].reshape(-1).astype(np.float32)
        norm = float(np.linalg.norm(emb))
        if emb.shape != (EMBEDDING_DIM,) or not np.isfinite(norm) or norm <= 0:
            return None
        return emb / norm

    def verify_pcm(self, pcm16: bytes) -> tuple[bool, float]:
        """Verify utterance PCM against enrolled voiceprint.

        Returns `(accepted, similarity_score)`. Very short utterances (<0.55s, e.g. '停'/'确认')
        cannot yield reliable speaker embeddings and are returned as `(True, -1.0)` so instant
        emergency stop/confirm commands are never blocked!
        """
        if self._profile is None:
            return True, 1.0
        # Never block sub-0.55s urgent single-word stops/confirms
        if len(pcm16) < int(SAMPLE_RATE * 2 * 0.55):
            return True, -1.0
        emb = self.extract_embedding(pcm16, min_s=0.45)
        if emb is None:
            return True, -1.0
        score = float(np.clip(np.dot(self._profile, emb), -1.0, 1.0))
        self.last_score = score
        return (score >= self.threshold), score

    def enroll_from_pcm(self, pcm16: bytes) -> dict[str, Any]:
        """Validate voiced duration with FireRedVAD, compute & save 192-dim voiceprint."""
        # Count real voiced speech seconds using FireRedVAD if available
        voiced_ms = 0
        if FIRERED_ONNX.is_file() and FIRERED_CMVN.is_file():
            vad = _FireRedEngine()
            for off in range(0, len(pcm16) - CHUNK_BYTES + 1, CHUNK_BYTES):
                if vad.prob(pcm16[off : off + CHUNK_BYTES]) >= 0.50:
                    voiced_ms += CHUNK_MS
        else:
            for off in range(0, len(pcm16) - CHUNK_BYTES + 1, CHUNK_BYTES):
                if pcm16_rms(pcm16[off : off + CHUNK_BYTES]) >= 350.0:
                    voiced_ms += CHUNK_MS

        if voiced_ms < 1800:
            raise ValueError(f"有效人声不足（仅检测到 {voiced_ms / 1000:.1f} 秒，请对着麦克风正常朗读至少 3 秒）")

        emb = self.extract_embedding(pcm16, min_s=1.8)
        if emb is None:
            raise ValueError("未能提取有效声纹，请靠近麦克风重试")

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"model": ERES2NET_ONNX.name, "dim": EMBEDDING_DIM, "enrolled_at": now_str, "embedding": emb.tolist()})
        if _sw is not None and sys.platform in ("win32", "darwin"):
            VOICEPRINT_DPAPI.write_bytes(_sw.dpapi_protect(payload.encode("utf-8"), description="VoiceIsleVoiceprint"))
            VOICEPRINT_FILE.unlink(missing_ok=True)
        else:
            VOICEPRINT_FILE.write_text(payload, encoding="utf-8")
        self._profile = emb
        self._enrolled_at = now_str
        return {"ok": True, "voiced_s": round(voiced_ms / 1000.0, 2), "enrolled_at": now_str}

    def enroll_from_mic(self, *, duration_s: float = 8.0, on_progress: Callable[[float], None] | None = None) -> dict[str, Any]:
        """Record `duration_s` seconds from Windows default microphone and enroll voiceprint."""
        import sounddevice as sd

        total_frames = int(SAMPLE_RATE * duration_s)
        chunks: list[np.ndarray] = []
        collected = 0

        def _cb(indata, frames, _t, _status):
            nonlocal collected
            chunks.append(indata.copy())
            collected += frames
            if on_progress:
                on_progress(min(1.0, collected / max(1, total_frames)))

        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16", blocksize=CHUNK_SAMPLES, callback=_cb):
            deadline = time.monotonic() + duration_s + 0.3
            while collected < total_frames and time.monotonic() < deadline:
                time.sleep(0.05)

        if not chunks:
            raise RuntimeError("无法采集麦克风音频，请检查麦克风权限")
        pcm = np.concatenate(chunks, axis=0).reshape(-1)[:total_frames].astype("<i2").tobytes()
        return self.enroll_from_pcm(pcm)


# ---------------------------------------------------------------------------
# 3. Zero-Cost Windows Native SAPI TTS (Async, Instantly Interruptible)
# ---------------------------------------------------------------------------

class WindowsNativeTTS:
    """本机 TTS：Windows 用 SAPI，macOS 用 `say`（类名保留以兼容原代码）。"""

    def __init__(self, *, enabled: bool = False, rate: int = 2) -> None:
        self.enabled = enabled
        self.rate = rate  # SAPI rate: -10..+10 (2 = brisk natural Mandarin)
        self._q: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=16)
        self._alive = True
        self._mac = None
        if sys.platform == "darwin" and _sw is not None:
            try:
                self._mac = _sw.NativeTTS(enabled=enabled, rate=rate)
            except Exception:
                self._mac = None
        if sys.platform == "win32":
            threading.Thread(target=self._worker, daemon=True).start()

    def speak(self, text: str) -> None:
        if self._mac is not None:
            self._mac.enabled = self.enabled
            self._mac.speak(text)
            return
        if not self.enabled or sys.platform != "win32":
            return
        clean = " ".join((text or "").strip().split())
        if not clean:
            return
        try:
            self._q.put_nowait(("speak", clean[:160]))
        except queue.Full:
            pass

    def stop(self) -> None:
        if self._mac is not None:
            self._mac.stop()
            return
        if sys.platform != "win32":
            return
        try:
            while not self._q.empty():
                self._q.get_nowait()
        except Exception:
            pass
        try:
            self._q.put_nowait(("stop", ""))
        except queue.Full:
            pass

    def close(self) -> None:
        if self._mac is not None:
            self._mac.close()
            return
        self._alive = False
        try:
            self._q.put_nowait(("quit", ""))
        except Exception:
            pass

    def _worker(self) -> None:
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            voice.Rate = self.rate
            SVSFlagsAsync = 1
            SVSFPurgeBeforeSpeak = 2
            while self._alive:
                cmd, payload = self._q.get()
                if cmd == "quit":
                    break
                if cmd == "stop":
                    try:
                        voice.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                    except Exception:
                        pass
                elif cmd == "speak" and self.enabled:
                    try:
                        voice.Rate = self.rate
                        voice.Speak(payload, SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                import pythoncom
                pythoncom.CoUninitialize()
            except Exception:
                pass
