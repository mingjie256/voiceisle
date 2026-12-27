# -*- coding: utf-8 -*-
"""Standalone unit tests for 声屿 · VoiceIsle core modules."""
from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
import socket
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np

import voiceisle_asr as asr
import voiceisle_audio as au
import voiceisle_fastlane as fl
import voiceisle_island as isl
import voiceisle_win32 as sw


class TestFastLaneAndGuards(unittest.TestCase):
    def test_scroll_repeat_browser_and_exclusions(self) -> None:
        m = fl.FastLaneMatcher()
        hit = m.match("向下滚", screen_size=(1638, 1022), fg_proc="notepad.exe")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit[0], [{"do": "scroll", "x": 819, "y": 511, "direction": "down", "notches": 6}])

        rep = m.match("再滚一点", screen_size=(1638, 1022), fg_proc="notepad.exe")
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertEqual(rep[0][0]["notches"], 3)

        # Browser-only shortcut gated by foreground process
        self.assertIsNotNone(m.match("刷新", screen_size=(1638, 1022), fg_proc="chrome.exe"))
        self.assertIsNone(m.match("刷新", screen_size=(1638, 1022), fg_proc="notepad.exe"))

        # Ambiguity & multi-clause safety exclusions
        self.assertIsNone(m.match("撤回", screen_size=(1638, 1022), fg_proc="WeChat.exe"))
        undo = m.match("撤销", screen_size=(1638, 1022), fg_proc="notepad.exe")
        expected_undo = "cmd+z" if sys.platform == "darwin" else "ctrl+z"
        self.assertEqual(undo[0] if undo else None, [{"do": "hotkey", "keys": expected_undo}])
        self.assertIsNone(m.match("向下滚然后打开浏览器", screen_size=(1638, 1022), fg_proc="chrome.exe"))

        # One-shot synthetic done() follow-up
        evts = m.build_sse_events(fn_name="act", args_obj={"steps": hit[0]}, mark_pending_done=True)
        cid = evts[1]["item"]["call_id"]
        self.assertTrue(m.match_followup_done(True, [(cid, "done")]))
        self.assertFalse(m.match_followup_done(True, [(cid, "done")]))

    def test_readonly_hard_lock(self) -> None:
        ro = fl.ReadOnlyGuard()
        self.assertTrue(ro.update_from_speech("帮我框出来设置按钮"))
        safe, blocked = ro.sanitize_act_args(
            json.dumps({"steps": [{"do": "click", "x": 10, "y": 20}, {"do": "highlight", "x": 10, "y": 20}]})
        )
        self.assertTrue(blocked)
        self.assertEqual(json.loads(safe)["steps"], [{"do": "highlight", "x": 10, "y": 20}])

        only_click, blocked2 = ro.sanitize_act_args(json.dumps({"steps": [{"do": "click", "x": 10, "y": 20}]}))
        self.assertTrue(blocked2)
        self.assertEqual(json.loads(only_click)["steps"], [{"do": "wait"}])

        self.assertFalse(ro.update_from_speech("帮我点一下确定"))

    def test_app_notes_scoped_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = fl.AppNotesStore(Path(td) / "notes.json")
            store.save({"chrome.exe": "Ctrl+L 聚焦地址栏"})
            self.assertIn("[当前应用备忘(chrome.exe)]", store.match("Chrome.exe", "Google Chrome"))
            self.assertEqual(store.match("notepad.exe", "无标题 - 记事本"), "")


class TestAudioAndVAD(unittest.TestCase):
    def test_speculative_eou_probe_and_merge(self) -> None:
        vad = au.SmartUtteranceVAD(use_neural=False, acoustic_mode="quiet", eou_probe_ms=260, hangover_ms=500)
        loud = (np.sin(np.linspace(0, 20, au.CHUNK_SAMPLES)) * 6000).astype("<i2").tobytes()
        silent = bytes(au.CHUNK_BYTES)

        evs = [vad.feed(loud)[0] for _ in range(12)]
        self.assertIn("onset", evs)
        probe_evs = [vad.feed(silent)[0] for _ in range(13)]
        self.assertEqual(probe_evs[-1], "eou_probe")
        self.assertEqual(probe_evs.count("eou_probe"), 1)

        # Resume speaking -> resets probe cleanly
        for _ in range(3):
            self.assertEqual(vad.feed(loud)[0], "speaking")
        self.assertFalse(vad._probe_fired)

        tail = [vad.feed(silent)[0] for _ in range(25)]
        self.assertEqual(tail[12], "eou_probe")
        self.assertEqual(tail[-1], "end")

    def test_acoustic_presets(self) -> None:
        vad = au.SmartUtteranceVAD(use_neural=False, acoustic_mode="auto")
        for mode in ("quiet", "auto", "nearfield"):
            vad.apply_acoustic_mode(mode)
            self.assertEqual(vad.acoustic_mode, mode)
            self.assertEqual(vad.neural_threshold, au.ACOUSTIC_PRESETS[mode]["neural_threshold"])


class TestUniversalASR(unittest.TestCase):
    def test_resample_and_wav_wrap(self) -> None:
        # 24kHz stereo -> 16kHz mono
        frames_24k = 2400
        samples = []
        for i in range(frames_24k):
            v = int(math.sin(i * 0.05) * 8000)
            samples.extend([v, v])
        raw = struct.pack(f"<{len(samples)}h", *samples)
        pcm16 = asr.convert_pcm16_mono_16k(raw, sample_rate=24000, channels=2)
        self.assertEqual(len(pcm16) // 2, 1600)
        wav = asr.pcm16_to_wav_bytes(pcm16, sample_rate=16000, channels=1)
        self.assertTrue(wav.startswith(b"RIFF"))

    def test_http_asr_unconfigured_and_mocked(self) -> None:
        c_empty = asr.UniversalASRClient(asr.ASRConfig(url=""))
        res0 = asyncio.run(c_empty.recognize(b"\x00\x00" * 1600))
        self.assertEqual(res0.text, "")
        self.assertIsNotNone(res0.error)

        c_http = asr.UniversalASRClient(
            asr.ASRConfig(url="https://example.invalid/v1/audio/transcriptions", model="whisper-1", api_key="demo")
        )

        class _FakeResp:
            status_code = 200
            headers = {"content-type": "application/json"}
            text = '{"text":"打开浏览器"}'

            def json(self):
                return {"text": "打开浏览器"}

        with patch.object(c_http, "_ensure_http") as mock_get:
            fake_cli = AsyncMock()
            fake_cli.post.return_value = _FakeResp()
            mock_get.return_value = fake_cli
            res1 = asyncio.run(c_http.recognize(b"\x00\x00" * 1600))
            self.assertEqual(res1.text, "打开浏览器")
            self.assertIsNone(res1.error)


class TestWin32AndIsland(unittest.TestCase):
    def test_uia_risk_rules_and_timeline(self) -> None:
        probe = sw.UiaRiskProbe(enabled=False)
        self.assertIsNotNone(sw._match_risk_keyword("立即付款"))
        self.assertIsNone(sw._match_risk_keyword("支付方式设置"))
        self.assertIsNotNone(sw._match_risk_keyword("永久删除"))

        with tempfile.TemporaryDirectory() as td:
            tl = sw.TimelineLedger(Path(td))
            tl.record("vad_onset", cmd_id=1, tag="FireRedVAD")
            tl.record("vlm_done", cmd_id=1, tag="VISION", ms=420)
            rows = [json.loads(l) for l in tl._path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["ms"], 420)
            self.assertNotIn("text", rows[1])

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen(1)
        try:
            shifted = sw.find_free_loopback_port(port, span=5)
            self.assertNotEqual(shifted, port)
        finally:
            s.close()
        del probe

    def test_island_renderer_smoke(self) -> None:
        r = isl.DynamicIslandRenderer(dpi_scale=1.0)
        snap = isl.IslandSnapshot(running=True, live_ws=True, speech_active=True, mic_level=0.6, heard="测试")
        mode, _ = r.step_physics(snap, hovered=False, dt=0.033)
        im = r.render_rgba(snap, mode=mode, hovered=False)
        self.assertEqual(im.mode, "RGBA")
        self.assertEqual(im.size, (r.env_w, r.env_h))


if __name__ == "__main__":
    unittest.main()
