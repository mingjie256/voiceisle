# -*- coding: utf-8 -*-
"""macOS 任务进行中语音屏蔽 + 插话按钮行为测试（无需真实麦克风/模型）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

if sys.platform != "darwin":
    raise unittest.SkipTest("macOS-only test")

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / ".deps", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import AppKit  # noqa: E402

import voiceisle_mac_app as app_mod  # noqa: E402
from voiceisle_mac_hud import IslandView  # noqa: E402


class FakeAgent:
    def __init__(self):
        self.busy = False
        self.speeches: list[str] = []
        self.dry: list[bool] = []

    def is_busy(self):
        return self.busy

    def submit_speech(self, text):
        self.speeches.append(text)

    def set_dry_run(self, value):
        self.dry.append(value)


class FakeVoice:
    def __init__(self):
        self.live_active = False
        self.available = True
        self._muted = False
        self.live_starts = 0
        self.live_stops = 0

    def start_live(self):
        self.live_active = True
        self.live_starts += 1
        return True

    def stop_live(self):
        if self.live_active:
            self.live_stops += 1
        self.live_active = False

    def stop_ptt(self):
        pass

    def start_ptt(self):
        raise AssertionError("任务进行中不应打开 PTT 录音")


class FakeHUD:
    def __init__(self):
        self.task_busy = None
        self.armed = None
        self.states: list[tuple] = []

    def set_task_busy(self, busy):
        self.task_busy = bool(busy)

    def set_interject_armed(self, armed):
        self.armed = bool(armed)

    def set_state(self, *args):
        self.states.append(args)


class TaskGuardTests(unittest.TestCase):
    def setUp(self):
        AppKit.NSApplication.sharedApplication()
        self._orig_call_after = app_mod.AppHelper.callAfter
        app_mod.AppHelper.callAfter = lambda fn, *args: fn(*args)
        app = app_mod.VoiceIsleMacApp.alloc().init()
        app._log_view = None
        app._status_label = None
        app._mi_live = None
        app._btn_live = None
        app.agent = FakeAgent()
        app.voice = FakeVoice()
        app.hud = FakeHUD()
        app._interject_armed = False
        app._interject_timer = None
        app._live_was_active_before_task = False
        app._live_before_ptt = False
        app._readonly_default = False
        app.bridge_url = "http://127.0.0.1:1"
        app._asr_configured = lambda: True
        self.app = app

    def tearDown(self):
        try:
            self.app._cancel_interject_timer()
        finally:
            app_mod.AppHelper.callAfter = self._orig_call_after

    def test_voice_is_ignored_while_busy(self):
        self.app.agent.busy = True
        self.app._on_speech_text("随便说一句")
        self.assertEqual(self.app.agent.speeches, [])
        self.assertEqual(self.app.agent.dry, [])

    def test_ptt_blocked_while_busy(self):
        self.app.agent.busy = True
        self.app._ptt_down()
        self.assertEqual(self.app.agent.speeches, [])
        self.assertFalse(self.app._live_before_ptt)

    def test_interject_button_arms_and_queues_without_stopping_task(self):
        self.app.agent.busy = True
        self.app._on_interject_clicked()
        self.assertTrue(self.app._interject_armed)
        self.assertTrue(self.app.hud.armed)
        self.assertTrue(self.app.voice.live_active)
        self.app._on_speech_text("顺便把音量开到一半")
        self.assertEqual(self.app.agent.speeches, ["顺便把音量开到一半"])
        self.assertFalse(self.app._interject_armed)
        self.assertTrue(self.app.agent.busy)  # 没打断当前任务
        self.assertFalse(self.app.voice.live_active)

    def test_busy_start_pauses_live_and_end_resumes(self):
        self.app.voice.live_active = True
        self.app._on_agent_busy(True)
        self.assertTrue(self.app.hud.task_busy)
        self.assertFalse(self.app.voice.live_active)
        self.assertTrue(self.app._live_was_active_before_task)
        self.app._on_agent_busy(False)
        self.assertFalse(self.app.hud.task_busy)
        self.assertTrue(self.app.voice.live_active)

    def test_hud_shows_interject_button_only_when_busy(self):
        AppKit.NSApplication.sharedApplication()
        view = IslandView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 520, 48))
        self.assertNotIn("interject", view._buttonRects())
        view.setBusy_(True)
        rects = view._buttonRects()
        self.assertIn("interject", rects)
        self.assertEqual(rects["interject"].size.width, 60)
        view.setInterjectArmed_(True)
        self.assertTrue(view._interject_armed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
