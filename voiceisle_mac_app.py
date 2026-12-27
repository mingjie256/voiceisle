# -*- coding: utf-8 -*-
"""声屿 · VoiceIsle macOS 应用入口（状态栏 + 悬浮岛 + 设置窗 + 桥接/代理/语音/热键接线）。

流程：
  1. 选可用端口启动 voiceisle_bridge.py 子进程，并把 settings.toml 里各 provider 的
     url 更新到该端口；
  2. 桥接就绪后创建 VoiceIsleAgent（替代 Windows 的 sayhand.exe）、VoiceEngine、HotkeyMonitor；
  3. HUD 悬浮岛显示状态/确认/标注，状态栏菜单提供设置、连续聆听、急停、退出。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for _p in (ROOT / ".deps", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import httpx  # noqa: E402
import AppKit  # noqa: E402
import objc  # noqa: E402
from PyObjCTools import AppHelper  # noqa: E402

import voiceisle_platform as sw  # noqa: E402
from voiceisle_mac_hud import HUDController  # noqa: E402

BRIDGE_SCRIPT = ROOT / "voiceisle_bridge.py"
ENV_PATH = ROOT / ".env"
SETTINGS_PATH = ROOT / "settings.toml"
PREFS_PATH = ROOT / ".mac_prefs.json"
DEFAULT_PORT = 18779

READONLY_RE = re.compile(
    r"只看|别点|不要点|不要操作|别操作|别动鼠标|不用点|不要帮我点|框出来|标出来|标一下|指给我看|指一下|指出|在哪里|在哪儿|教我怎么|教我做|怎么弄"
)
PROVIDERS = ["gateway_pro", "gateway_fast", "gateway_kimi", "gateway_ptt"]
PROVIDER_LABELS = {
    "gateway_pro": "gateway_pro（推荐·高精平衡）",
    "gateway_fast": "gateway_fast（极速）",
    "gateway_kimi": "gateway_kimi（亚像素精准）",
    "gateway_ptt": "gateway_ptt（按住说话）",
}

# ---------------------------------------------------------------------------
# 配置读写
# ---------------------------------------------------------------------------


def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    try:
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            s = raw.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                data[k.strip()] = v.strip()
    except Exception:
        pass
    return data


def update_env(updates: dict[str, str], path: Path = ENV_PATH) -> None:
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                out.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        out.append(raw)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def load_ui_prefs() -> dict:
    try:
        if PREFS_PATH.is_file():
            d = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def save_ui_prefs(prefs: dict) -> None:
    try:
        PREFS_PATH.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def set_bridge_port(port: int, provider: str | None = None) -> None:
    try:
        text = SETTINGS_PATH.read_text(encoding="utf-8")
    except Exception:
        return
    text = re.sub(
        r'(url\s*=\s*"http://127\.0\.0\.1:)\d+((?:/v1)?")',
        lambda m: f"{m.group(1)}{port}{m.group(2)}",
        text,
    )
    if provider:
        text = re.sub(r'(?m)^(\s*provider\s*=\s*")[^"]*(")', lambda m: f"{m.group(1)}{provider}{m.group(2)}", text, count=1)
    SETTINGS_PATH.write_text(text, encoding="utf-8")


def current_provider() -> str:
    try:
        text = SETTINGS_PATH.read_text(encoding="utf-8")
        m = re.search(r'(?ms)^\[model\].*?^\s*provider\s*=\s*"([^"]+)"', text)
        if m and m.group(1) in PROVIDERS:
            return m.group(1)
    except Exception:
        pass
    return "gateway_pro"


# ---------------------------------------------------------------------------
# 应用
# ---------------------------------------------------------------------------


class VoiceIsleMacApp(AppKit.NSObject):
    WIN_W = 560
    WIN_H = 640

    # ------------------------------------------------------------------ 生命周期
    def applicationDidFinishLaunching_(self, notification):
        try:
            self._bootstrap()
        except Exception:
            import traceback
            traceback.print_exc()

    @objc.python_method
    def _bootstrap(self):
        AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        self.bridge_port = DEFAULT_PORT
        self.bridge_url = f"http://127.0.0.1:{self.bridge_port}"
        self.bridge_key = "local-bridge-ok"
        self.bridge_proc: subprocess.Popen | None = None
        self.agent = None
        self.voice = None
        self.hotkeys = None
        self._starting = False
        self._stopping = False
        self._readonly_default = False
        self._live_on_start = False
        self._live_before_ptt = False
        self._live_was_active_before_task = False
        self._interject_armed = False
        self._interject_timer = None
        self._status_item = None
        self._mi_live = None
        self._window = None
        self._fields: dict[str, AppKit.NSView] = {}
        self._status_label: AppKit.NSTextField | None = None
        self._command_field: AppKit.NSTextField | None = None
        self._log_view: AppKit.NSTextView | None = None
        self._tts_check: AppKit.NSButton | None = None
        self._dry_check: AppKit.NSButton | None = None
        self._live_start_check: AppKit.NSButton | None = None

        self.hud = HUDController.shared()
        self.hud.on_emergency = self._emergency_stop
        self.hud.on_mute = self._on_mute_changed
        self.hud.on_confirm = self._confirm_yes
        self.hud.on_cancel = self._confirm_no
        self.hud.on_open = self._show_window
        self.hud.on_interject = self._on_interject_clicked
        self.hud.start()

        self._build_status_item()
        self._build_settings_window()
        self._apply_prefs_to_ui()
        self._hud_state("idle", "声屿 · 随时待命", "正在启动引擎…")
        self._start_engine(show_window=not bool(self.bridge_key and self._has_gateway_key()))

    def applicationWillTerminate_(self, notification):
        self._stop_engine()
        try:
            self.hotkeys.stop()
        except Exception:
            pass
        try:
            self.voice.close()
        except Exception:
            pass
        try:
            self.hud.stop()
        except Exception:
            pass

    @objc.python_method
    def _has_gateway_key(self) -> bool:
        try:
            if sw.load_gateway_key_dpapi(root=ROOT):
                return True
        except Exception:
            pass
        return bool(read_env().get("GATEWAY_API_KEY", "").strip())

    # ------------------------------------------------------------------ 状态栏
    @objc.python_method
    def _build_status_item(self):
        bar = AppKit.NSStatusBar.systemStatusBar()
        item = bar.statusItemWithLength_(-1.0)
        try:
            item.button().setTitle_("声屿")
            item.button().setToolTip_("声屿 VoiceIsle · 语音控制 macOS")
        except Exception:
            pass
        menu = AppKit.NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        def add(title, action, key=""):
            mi = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
            mi.setTarget_(self)
            menu.addItem_(mi)
            return mi

        add("设置…", "showSettings:", ",")
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        mi_live = add("连续聆听（F9）", "toggleLiveMenu:", "l")
        self._mi_live = mi_live
        mi_live.setState_(0)
        add("急停（连按 Esc 两次）", "emergencyMenu:", "e")
        add("显示权限检查…", "showPermissions:", "p")
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        add("退出声屿", "quitApp:", "q")
        item.setMenu_(menu)
        self._status_item = item

    @objc.python_method
    def _refresh_live_menu(self):
        live = bool(self.voice is not None and self.voice.live_active)
        if self._mi_live is not None:
            self._mi_live.setState_(1 if live else 0)

    # ------------------------------------------------------------------ 设置窗
    @objc.python_method
    def _build_settings_window(self):
        W, H = self.WIN_W, self.WIN_H
        style = AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable | AppKit.NSWindowStyleMaskMiniaturizable
        win = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            AppKit.NSMakeRect(120, 120, W, H), style, AppKit.NSBackingStoreBuffered, False
        )
        # 灰白黑极简主题：设置窗口强制深色外观、低对比灰底
        try:
            win.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
            win.setBackgroundColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.085, 1.0))
        except Exception:
            pass
        win.setTitle_("声屿 · VoiceIsle — macOS")
        win.setReleasedWhenClosed_(False)
        win.center()
        content = AppKit.NSView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, W, H))
        win.setContentView_(content)
        self._window = win

        def label(text, x, top, w=110, h=20, *, bold=False, size=12, color=None, align=None):
            tf = AppKit.NSTextField.labelWithString_(text)
            tf.setFrame_(AppKit.NSMakeRect(x, H - top - h, w, h))
            f = AppKit.NSFont.boldSystemFontOfSize_(size) if bold else AppKit.NSFont.systemFontOfSize_(size)
            tf.setFont_(f)
            if color is not None:
                tf.setTextColor_(color)
            if align is not None:
                tf.setAlignment_(align)
            tf.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
            content.addSubview_(tf)
            return tf

        def field(x, top, w, h=24, *, value="", placeholder="", secure=False):
            cls = AppKit.NSSecureTextField if secure else AppKit.NSTextField
            tf = cls.alloc().initWithFrame_(AppKit.NSMakeRect(x, H - top - h, w, h))
            tf.setFont_(AppKit.NSFont.systemFontOfSize_(12))
            tf.setStringValue_(value or "")
            if placeholder:
                try:
                    tf.setPlaceholderString_(placeholder)
                except Exception:
                    pass
            content.addSubview_(tf)
            return tf

        def button(title, x, top, w, h=26, action="", target=None, bezel=None, size=12):
            b = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(x, H - top - h, w, h))
            b.setTitle_(title)
            b.setFont_(AppKit.NSFont.systemFontOfSize_(size))
            b.setBezelStyle_(bezel if bezel is not None else AppKit.NSBezelStyleRounded)
            if action:
                b.setTarget_(target or self)
                b.setAction_(action)
            content.addSubview_(b)
            return b

        label("声屿 · VoiceIsle", 16, 14, 300, 26, bold=True, size=18)
        label("macOS 版 · 授权后按住 F8 或 Option+空格说话，F9 切换连续聆听", 16, 42, 520, 18, size=11, color=AppKit.NSColor.secondaryLabelColor())

        self._status_label = label("正在启动…", 16, 66, 528, 32, size=11, color=AppKit.NSColor.secondaryLabelColor())
        self._status_label.setMaximumNumberOfLines_(2)
        self._status_label.setLineBreakMode_(AppKit.NSLineBreakByCharWrapping)

        # ---- 网关 ----
        label("网关 Base URL", 16, 110, 120)
        self._fields["gw_url"] = field(140, 106, 404, placeholder="https://api.openai.com")
        label("网关 API Key", 16, 140, 120)
        self._fields["gw_key"] = field(140, 136, 404, placeholder="留空则保持不变（存钥匙串）", secure=True)
        label("ASR URL", 16, 170, 120)
        self._fields["asr_url"] = field(140, 166, 404, placeholder="https://api.openai.com/v1/audio/transcriptions")
        label("ASR 模型", 16, 200, 120)
        self._fields["asr_model"] = field(140, 196, 180, placeholder="whisper-1")
        label("语言", 332, 200, 40)
        self._fields["asr_lang"] = field(376, 196, 168, placeholder="zh")
        label("ASR API Key", 16, 230, 120)
        self._fields["asr_key"] = field(140, 226, 404, placeholder="留空则保持不变（存钥匙串）", secure=True)

        # ---- 档位与开关 ----
        label("对话档位", 16, 262, 120)
        pop = AppKit.NSPopUpButton.alloc().initWithFrame_pullsDown_(AppKit.NSMakeRect(140, H - 260 - 28, 250, 28), False)
        pop.addItemsWithTitles_([PROVIDER_LABELS[p] for p in PROVIDERS])
        content.addSubview_(pop)
        self._fields["provider"] = pop

        dry = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(404, H - 262 - 22, 150, 22))
        dry.setButtonType_(AppKit.NSButtonTypeSwitch)
        dry.setTitle_("只读（不点击/输入）")
        dry.setFont_(AppKit.NSFont.systemFontOfSize_(11))
        content.addSubview_(dry)
        self._dry_check = dry

        live_chk = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(404, H - 286 - 22, 150, 22))
        live_chk.setButtonType_(AppKit.NSButtonTypeSwitch)
        live_chk.setTitle_("启动时自动连续聆听")
        live_chk.setFont_(AppKit.NSFont.systemFontOfSize_(11))
        content.addSubview_(live_chk)
        self._live_start_check = live_chk

        tts_chk = AppKit.NSButton.alloc().initWithFrame_(AppKit.NSMakeRect(140, H - 286 - 22, 150, 22))
        tts_chk.setButtonType_(AppKit.NSButtonTypeSwitch)
        tts_chk.setTitle_("语音播报（TTS）")
        tts_chk.setFont_(AppKit.NSFont.systemFontOfSize_(11))
        content.addSubview_(tts_chk)
        self._tts_check = tts_chk

        # ---- 按钮 ----
        button("保存并重启引擎", 16, 322, 140, action="saveSettings:")
        self._btn_live = button("开始连续聆听", 166, 322, 130, action="toggleLive:")
        button("发送后保持", 306, 322, 0, action="")  # placeholder removed below
        content.subviews()[-1].removeFromSuperview()
        button("显示权限检查", 306, 322, 110, action="showPermissions:")
        button("停止引擎", 426, 322, 110, action="stopEngine:")

        # ---- 文本指令 ----
        label("文本指令", 16, 360, 120)
        self._command_field = field(140, 356, 310, placeholder="输入文字指令，回车发送（等同于说给声屿）")
        self._command_field.setTarget_(self)
        self._command_field.setAction_("sendCommand:")
        button("发送", 460, 356, 76, h=24, action="sendCommand:")

        label("提示", 16, 392, 120, size=11, color=AppKit.NSColor.secondaryLabelColor())
        hint = label(
            "热键：按住 F8 或 Option+空格 说话 · F9 连续聆听 · 连按两次 Esc 急停。\n"
            "首次使用需在 系统设置→隐私与安全性 授权“辅助功能”“屏幕录制”“麦克风”。",
            140, 388, 406, 34, size=11, color=AppKit.NSColor.secondaryLabelColor())
        hint.setMaximumNumberOfLines_(2)
        hint.setLineBreakMode_(AppKit.NSLineBreakByCharWrapping)

        # ---- 日志 ----
        scroll = AppKit.NSScrollView.alloc().initWithFrame_(AppKit.NSMakeRect(16, H - 600, 528, 200))
        scroll.setBorderType_(AppKit.NSBezelBorder)
        scroll.setHasVerticalScroller_(True)
        tv = AppKit.NSTextView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, 528, 200))
        tv.setEditable_(False)
        tv.setFont_(AppKit.NSFont.monospacedSystemFontOfSize_weight_(11, 0.0))
        tv.setAutomaticQuoteSubstitutionEnabled_(False)
        scroll.setDocumentView_(tv)
        content.addSubview_(scroll)
        self._log_view = tv

    @objc.python_method
    def _apply_prefs_to_ui(self):
        env = read_env()
        prefs = load_ui_prefs()
        f = self._fields
        try:
            f["gw_url"].setStringValue_(env.get("VOICEISLE_GATEWAY_URL", "https://api.openai.com"))
            f["asr_url"].setStringValue_(env.get("VOICEISLE_ASR_URL", ""))
            f["asr_model"].setStringValue_(env.get("VOICEISLE_ASR_MODEL", "whisper-1"))
            f["asr_lang"].setStringValue_(env.get("VOICEISLE_ASR_LANGUAGE", "zh"))
            provider = current_provider()
            idx = PROVIDERS.index(provider) if provider in PROVIDERS else 0
            f["provider"].selectItemAtIndex_(idx)
        except Exception:
            pass
        try:
            if sw.load_gateway_key_dpapi(root=ROOT):
                f["gw_key"].setStringValue_("${saved:gateway_key}")
                f["gw_key"].setPlaceholderString_("已保存（留空保持不变）")
            if sw.load_asr_key_dpapi(root=ROOT):
                f["asr_key"].setStringValue_("${saved:asr_key}")
                f["asr_key"].setPlaceholderString_("已保存（留空保持不变）")
        except Exception:
            pass
        self._dry_check.setState_(1 if prefs.get("dry_run") else 0)
        self._live_on_start = bool(prefs.get("live_on_start", False))
        self._live_start_check.setState_(1 if self._live_on_start else 0)
        self._tts_check.setState_(1 if prefs.get("tts") else 0)

    # ------------------------------------------------------------------ 日志/UI 线程安全
    @objc.python_method
    def append_log_(self, text):
        tv = self._log_view
        if tv is None:
            print(text)
            return
        try:
            tv.textStorage().appendAttributedString_(
                AppKit.NSAttributedString.alloc().initWithString_(text + "\n")
            )
            tv.scrollRangeToVisible_(AppKit.NSMakeRange(tv.string().length(), 0))
        except Exception:
            pass

    @objc.python_method
    def _log(self, text: str):
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {text}"
        print(line, flush=True)
        AppHelper.callAfter(self.append_log_, line)

    @objc.python_method
    def _hud_state(self, state: str, title: str, subtitle: str = ""):
        self.hud.set_state(state, title, subtitle)

    @objc.python_method
    def _set_status(self, text: str):
        def _apply():
            if self._status_label is not None:
                self._status_label.setStringValue_(text)
        AppHelper.callAfter(_apply)

    # ------------------------------------------------------------------ 引擎生命周期
    @objc.python_method
    def _start_engine(self, show_window: bool = False):
        if self._starting or self.bridge_proc is not None:
            return
        self._starting = True
        if show_window:
            AppHelper.callAfter(self._show_window)
        threading.Thread(target=self._start_engine_bg, name="voiceisle-start", daemon=True).start()

    @objc.python_method
    def _start_engine_bg(self):
        try:
            self.bridge_port = sw.find_free_loopback_port(DEFAULT_PORT, span=10)
            self.bridge_url = f"http://127.0.0.1:{self.bridge_port}"
            provider = current_provider()
            set_bridge_port(self.bridge_port, provider)
            env = os.environ.copy()
            old_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / ".deps"), str(ROOT), old_pp) if p)
            env["PYTHONUNBUFFERED"] = "1"
            self.bridge_key = read_env().get("VOICEISLE_BRIDGE_KEY", "local-bridge-ok") or "local-bridge-ok"
            self.bridge_proc = subprocess.Popen(
                [sys.executable, "-u", str(BRIDGE_SCRIPT), "--port", str(self.bridge_port)],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            )
            threading.Thread(target=self._pipe_bridge_output, args=(self.bridge_proc,), name="voiceisle-bridge-log", daemon=True).start()
            self._log(f"桥接启动中：{self.bridge_url}（provider={provider}）")
            deadline = time.time() + 25.0
            ready = False
            while time.time() < deadline and self.bridge_proc.poll() is None:
                try:
                    with urllib.request.urlopen(self.bridge_url + "/health", timeout=1.0) as resp:
                        if resp.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.25)
            if ready:
                AppHelper.callAfter(self._on_bridge_ready)
            else:
                code = self.bridge_proc.poll() if self.bridge_proc else None
                AppHelper.callAfter(self._on_bridge_failed, f"桥接未能就绪（退出码 {code}）")
        except Exception as exc:
            AppHelper.callAfter(self._on_bridge_failed, f"{type(exc).__name__}: {exc}")

    @objc.python_method
    def _pipe_bridge_output(self, proc: subprocess.Popen):
        try:
            for line in proc.stdout or []:
                line = line.rstrip("\n")
                if line:
                    self._log(f"[bridge] {line}")
        except Exception:
            pass

    @objc.python_method
    def _on_bridge_ready(self):
        self._starting = False
        self._log("桥接就绪，初始化语音与执行代理…")
        try:
            from voiceisle_mac_agent import VoiceIsleAgent
            from voiceisle_mac_hotkeys import HotkeyMonitor
            from voiceisle_mac_voice import VoiceEngine
        except Exception as exc:
            self._on_bridge_failed(f"导入模块失败: {exc}")
            return

        self._dry_readonly = False
        self._readonly_default = bool(self._dry_check.state())
        live_on_start = bool(self._live_start_check.state())

        def on_agent_state(state, title, subtitle=""):
            AppHelper.callAfter(self._agent_state_changed, state, title, subtitle)

        def on_confirm(what):
            AppHelper.callAfter(self._show_confirm, what)

        self.agent = VoiceIsleAgent(
            self.bridge_url, self.bridge_key, model="gateway-pro",
            dry_run=self._readonly_default, streaming=True,
            on_state=on_agent_state, on_confirm=on_confirm,
            on_confirm_clear=lambda: AppHelper.callAfter(self.hud.clear_confirm),
            on_marks=self.hud.refresh_marks,
            on_display=lambda x, y: self.hud.set_display(x, y),
            on_turn_change=lambda active: AppHelper.callAfter(self._on_agent_busy, active),
            marks=self.hud.store,
        )
        self.agent.start()

        self.voice = VoiceEngine(
            self.bridge_url, self.bridge_key,
            on_text=lambda text: AppHelper.callAfter(self._on_speech_text, text),
            on_error=lambda msg: AppHelper.callAfter(self._voice_error, msg),
            on_state=lambda state: AppHelper.callAfter(self._voice_state_changed, state),
        )
        if not self.voice.available:
            self._log("未检测到麦克风输入设备")
        self.hotkeys = HotkeyMonitor(
            on_ptt_down=lambda: AppHelper.callAfter(self._ptt_down),
            on_ptt_up=lambda: AppHelper.callAfter(self._ptt_up),
            on_toggle_live=lambda: AppHelper.callAfter(self._toggle_live),
            on_emergency=lambda: AppHelper.callAfter(self._emergency_stop),
            on_error=lambda msg: AppHelper.callAfter(self._hotkey_error, msg),
        )
        self.hotkeys.start()
        self._hud_state("idle", "声屿 · 随时待命", "按 F8 说话 · 点击打开设置")
        self._set_status("引擎已就绪：按住 F8 或 Option+空格说话；F9 连续聆听；Esc×2 急停")
        self._refresh_live_menu()
        self._update_live_button()
        asr_ok = self._asr_configured()
        if live_on_start and self.voice.available:
            if asr_ok:
                self._start_live(announce=True)
            else:
                self._live_start_check.setState_(0)
                self._log("未配置 ASR，连续聆听不会自动开启：请在设置窗填写 ASR URL 与 Key，或直接使用文本指令。")

    @objc.python_method
    def _on_bridge_failed(self, message: str):
        self._starting = False
        self._log(f"启动失败：{message}")
        self._set_status(f"启动失败：{message}")
        self._hud_state("error", "启动失败", message[:40])

    @objc.python_method
    def _stop_engine(self, terminate_after: bool = False):
        if self._stopping:
            return
        self._stopping = True
        try:
            if self.hotkeys is not None:
                self.hotkeys.stop()
                self.hotkeys = None
            if self.voice is not None:
                try:
                    self.voice.close()
                except Exception:
                    pass
                self.voice = None
            if self.agent is not None:
                try:
                    self.agent.stop()
                except Exception:
                    pass
                self.agent = None
            proc = self.bridge_proc
            self.bridge_proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        finally:
            self._stopping = False
        self._starting = False
        self._refresh_live_menu()
        self._update_live_button()
        self._set_status("引擎已停止")
        self._hud_state("idle", "声屿 · 已停止", "点击状态栏菜单“设置…”重新启动")

    # ------------------------------------------------------------------ 任务进行中 / 插话
    @objc.python_method
    def _task_busy(self) -> bool:
        try:
            return bool(self.agent is not None and self.agent.is_busy())
        except Exception:
            return False

    @objc.python_method
    def _cancel_interject_timer(self):
        t = getattr(self, "_interject_timer", None)
        self._interject_timer = None
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass

    @objc.python_method
    def _cancel_interject(self, reason: str = "", log: bool = True, stop_live: bool = True):
        self._cancel_interject_timer()
        was = bool(getattr(self, "_interject_armed", False))
        self._interject_armed = False
        try:
            self.hud.set_interject_armed(False)
        except Exception:
            pass
        if stop_live and self.voice is not None:
            try:
                if self.voice.live_active:
                    self.voice.stop_live()
            except Exception:
                pass
        if was and log and reason:
            self._log(reason)

    @objc.python_method
    def _arm_interject_timer(self):
        self._cancel_interject_timer()
        t = threading.Timer(15.0, lambda: AppHelper.callAfter(self._interject_timeout))
        t.daemon = True
        self._interject_timer = t
        t.start()

    @objc.python_method
    def _interject_timeout(self):
        if getattr(self, "_interject_armed", False) and self._task_busy():
            self._cancel_interject("插话超时，已关闭；需要时再点顶部「插话」", log=True, stop_live=True)
            if self._task_busy():
                self._hud_state("acting", "任务中", "语音已屏蔽 · 点「插话」可加对话")

    @objc.python_method
    def _on_agent_busy(self, busy: bool):
        if busy:
            if self.voice is not None and self.voice.live_active:
                self._live_was_active_before_task = True
                self.voice.stop_live()
                self._log("▶ 任务开始：已暂停连续聆听并屏蔽语音输入（点顶部「插话」可添加对话）")
            self._cancel_interject("", log=False, stop_live=False)
            self.hud.set_task_busy(True)
            self._set_status("任务进行中：语音输入已屏蔽；点顶部「插话」可添加对话")
            return
        self.hud.set_task_busy(False)
        self._cancel_interject("", log=False, stop_live=True)
        resume_live = bool(getattr(self, "_live_was_active_before_task", False))
        self._live_was_active_before_task = False
        if resume_live and self.voice is not None and not getattr(self.voice, "_muted", False):
            self._log("任务结束：恢复连续聆听")
            AppHelper.callAfter(self._start_live, False)

    @objc.python_method
    def _on_interject_clicked(self):
        if not self._task_busy():
            self._log("当前没有进行中的任务，直接说话即可")
            return
        if getattr(self, "_interject_armed", False):
            self._cancel_interject("已取消插话", log=True, stop_live=True)
            self._hud_state("acting", "任务中", "语音已屏蔽 · 点「插话」可加对话")
            return
        if self.voice is None:
            self._log("语音引擎未就绪")
            return
        if getattr(self.voice, "_muted", False):
            self._log("当前已静音：请先点「静音」取消静音，再点「插话」")
            return
        self._interject_armed = True
        self.hud.set_interject_armed(True)
        self._log("插话已开启：直接说话，或按住 F8 / Option+Space；这句话会加入对话队列，不打断当前任务")
        self._set_status("插话模式：说完后加入对话队列，当前任务继续")
        self._hud_state("listening", "任务中 · 请说插话", "说完自动加入对话队列")
        if self.voice.available and self._asr_configured():
            if not self.voice.live_active:
                self.voice.start_live()
        else:
            self._log("ASR 未配置：请按住 F8 / Option+Space 说话，或使用设置窗的文本指令")
        self._arm_interject_timer()

    # ------------------------------------------------------------------ 代理/语音回调
    @objc.python_method
    def _agent_state_changed(self, state: str, title: str, subtitle: str = ""):
        if state == "idle" and self.voice is not None and self.voice.live_active:
            self.hud.set_state("listening", title or "声屿 · 正在聆听", subtitle)
        else:
            self.hud.set_state(state, title, subtitle)
        self._set_status(f"{title} {subtitle}".strip())

    @objc.python_method
    def _show_confirm(self, what: str):
        self.hud.set_confirm(what)
        self._set_status(f"等待确认：{what}")
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("需要你确认")
        alert.setInformativeText_(what)
        alert.addButtonWithTitle_("确认执行")
        alert.addButtonWithTitle_("取消")
        resp = alert.runModal()
        ok = resp == AppKit.NSAlertFirstButtonReturn
        self.hud.clear_confirm()
        if self.agent is not None:
            self.agent.submit_confirm(ok)

    @objc.python_method
    def _confirm_yes(self, *args):
        if self.agent is not None:
            self.agent.submit_confirm(True)

    @objc.python_method
    def _confirm_no(self, *args):
        if self.agent is not None:
            self.agent.submit_confirm(False)

    @objc.python_method
    def _voice_state_changed(self, state: str):
        if self.agent is not None and self.agent._turn_active:
            return
        if state == "recording":
            self.hud.set_state("listening", "正在听 · 松开结束", "")
        elif state == "speech":
            self.hud.set_state("listening", "正在听…", "")
        elif state == "live":
            self.hud.set_state("listening", "声屿 · 正在聆听", "F9 停止连续聆听")
        elif state == "idle":
            self.hud.set_state("idle", "声屿 · 随时待命", "按 F8 说话 · 点击打开设置")
        self._refresh_live_menu()
        self._update_live_button()

    @objc.python_method
    def _voice_error(self, message: str):
        self._log(f"语音：{message}")
        self._hud_state("error", "语音提示", message[:40])

    @objc.python_method
    def _hotkey_error(self, message: str):
        self._log(f"热键：{message}")
        self._hud_state("error", "热键未就绪", message[:40])

    @objc.python_method
    def _on_speech_text(self, text: str, source: str = "voice"):
        text = (text or "").strip()
        if not text:
            return
        if self.agent is None:
            self._log(f"🎤 {text}")
            self._hud_state("error", "引擎未就绪", "请稍候或查看日志")
            return
        busy = self._task_busy()
        if busy and source == "voice":
            if not getattr(self, "_interject_armed", False):
                self._log(f"⏸ 任务进行中，已忽略语音：{text}")
                return
            # 插话：只加入对话队列，不中断当前任务
            self._cancel_interject("", log=False, stop_live=True)
            self._log(f"🎙️ 插话（任务完成后处理）：{text}")
            self.agent.submit_speech(text)
            self._hud_state("acting", "任务中", "已添加对话 · 当前任务继续")
            self._set_status("已添加对话；当前任务继续，完成后处理这条消息")
            return
        if busy and source == "text":
            # 设置窗手动输入属于明确添加对话：入队但不改本次任务的只读状态
            self._log(f"⌨️ 添加对话（任务完成后处理）：{text}")
            self.agent.submit_speech(text)
            self._hud_state("acting", "任务中", "已添加对话 · 当前任务继续")
            self._set_status("已添加对话；当前任务继续，完成后处理这条消息")
            return
        self._log(f"🎤 {text}")
        readonly = bool(READONLY_RE.search(text))
        self.agent.set_dry_run(self._readonly_default or readonly)
        self.agent.submit_speech(text)

    # ------------------------------------------------------------------ 热键动作
    @objc.python_method
    def _ptt_down(self):
        if self.voice is None or self.agent is None:
            self._log("引擎未就绪，无法录音")
            return
        if self._task_busy() and not getattr(self, "_interject_armed", False):
            self._live_before_ptt = False
            self._log("⏸ 任务进行中：语音输入已屏蔽（点顶部「插话」按钮后可添加对话）")
            self._set_status("任务进行中：说话已屏蔽；点顶部「插话」按钮添加对话")
            return
        if not self._asr_configured():
            self._log("未配置 ASR，无法进行语音识别：请在设置窗填写 ASR URL 与 Key，或使用文本指令。")
            self._set_status("未配置 ASR，请填写设置窗中的 ASR 接口或使用文本指令")
            return
        # 连续聆听时按 PTT：先暂停连续聆听，松开后自动恢复
        self._live_before_ptt = bool(self.voice.live_active)
        if self.voice.live_active:
            self.voice.stop_live()
        if not self.voice.start_ptt():
            if self._live_before_ptt:
                self._live_before_ptt = False
                self._start_live(announce=False)
            return
        self._log("🎙️ 按住说话中…")
        self._hud_state("listening", "正在听 · 松开结束", "")

    @objc.python_method
    def _ptt_up(self):
        if self.voice is None:
            return
        resume_live = self._live_before_ptt
        self._live_before_ptt = False
        self.voice.stop_ptt()
        if resume_live and not self._task_busy():
            AppHelper.callAfter(self._start_live, False)

    @objc.python_method
    def _toggle_live(self):
        if self.voice is None or self.agent is None:
            self._log("引擎未就绪")
            return
        if self._task_busy():
            if getattr(self, "_interject_armed", False):
                self._cancel_interject("已取消插话", log=True, stop_live=True)
                self._hud_state("acting", "任务中", "语音已屏蔽 · 点「插话」可加对话")
            else:
                self._log("任务进行中：连续聆听已暂停，语音输入已屏蔽；点顶部「插话」可添加对话")
            return
        self._live_before_ptt = False
        if self.voice.live_active:
            self.voice.stop_live()
            self.hud.set_state("idle", "声屿 · 随时待命", "按 F8 说话 · 点击打开设置")
        else:
            self._start_live(announce=False)

    @objc.python_method
    def _asr_configured(self) -> bool:
        try:
            r = httpx.get(self.bridge_url + "/status", timeout=2.0)
            if r.status_code == 200:
                return bool(r.json().get("asr_configured"))
        except Exception:
            pass
        return False

    @objc.python_method
    def _start_live(self, announce: bool):
        if self.voice is None:
            return
        if not self.voice.available:
            self._hud_state("error", "没有可用麦克风", "请检查系统麦克风权限")
            return
        if not self._asr_configured():
            self._log("未配置 ASR：连续聆听需要 ASR 接口，请在设置窗填写 ASR URL 与 Key；当前可用文本指令。")
            self._set_status("未配置 ASR，连续聆听不可用；请填写 ASR 或使用文本指令")
            return
        if self.voice.start_live():
            self._refresh_live_menu()
            self._update_live_button()
            self._log("连续聆听已开启（F9 关闭）")

    @objc.python_method
    def _emergency_stop(self):
        self._log("⛔ 急停")
        self._live_before_ptt = False
        self._live_was_active_before_task = False
        self._cancel_interject("", log=False, stop_live=True)
        self.hud.set_task_busy(False)
        try:
            if self.voice is not None:
                self.voice.stop_ptt()
                if self.voice.live_active:
                    self.voice.stop_live()
            if self.agent is not None:
                self.agent.emergency_stop()
                try:
                    self.agent.actuator.release_all()
                except Exception:
                    pass
            self._post_bridge("/tts/stop")
        except Exception as exc:
            self._log(f"急停异常: {exc}")
        self._refresh_live_menu()
        self._update_live_button()
        self.hud.set_state("idle", "已急停", "声屿已停止当前操作")
        self._set_status("已急停")

    @objc.python_method
    def _post_bridge(self, path: str):
        try:
            httpx.post(
                self.bridge_url + path,
                headers={"Authorization": f"Bearer {self.bridge_key}"},
                json={}, timeout=1.5,
            )
        except Exception:
            pass

    @objc.python_method
    def _on_mute_changed(self, muted: bool):
        if muted:
            self._cancel_interject("已静音，插话已关闭", log=True, stop_live=True)
        if self.voice is not None:
            self.voice.set_muted(muted)
        if self.agent is not None:
            try:
                self.agent.set_muted(muted)
            except Exception:
                pass
        self._log("已静音" if muted else "取消静音")
        self._refresh_live_menu()
        self._update_live_button()

    @objc.python_method
    def _update_live_button(self):
        try:
            live = bool(self.voice is not None and self.voice.live_active)
            self._btn_live.setTitle_("停止连续聆听" if live else "开始连续聆听")
        except Exception:
            pass

    # ------------------------------------------------------------------ 菜单/按钮动作
    def showSettings_(self, sender=None):
        self._show_window()

    @objc.python_method
    def _show_window(self):
        if self._window is not None:
            self._window.makeKeyAndOrderFront_(None)
            AppKit.NSApp.activateIgnoringOtherApps_(True)

    def showPermissions_(self, sender=None):
        lines = []
        try:
            lines.append(f"辅助功能：{'已授权' if sw.accessibility_trusted() else '未授权'}")
            lines.append(f"屏幕录制：{'已授权' if sw.screen_capture_trusted() else '未授权'}")
        except Exception:
            pass
        lines.append(f"麦克风：{'可用' if (self.voice and self.voice.available) else '不可用'}")
        lines.append(f"热键监听：{'运行中' if (self.hotkeys and self.hotkeys.running) else '未运行'}")
        text = "\n".join(lines)
        self._log("权限状态：\n" + text)
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("权限检查")
        alert.setInformativeText_(text + "\n\n未授权项请到 系统设置 → 隐私与安全性 中勾选 VoiceIsle（或启动它的终端/Python）。")
        alert.addButtonWithTitle_("打开辅助功能设置")
        alert.addButtonWithTitle_("打开屏幕录制设置")
        alert.addButtonWithTitle_("关闭")
        resp = alert.runModal()
        if resp == AppKit.NSAlertFirstButtonReturn:
            try:
                sw.open_permission_panel("accessibility")
            except Exception:
                pass
        elif resp == AppKit.NSAlertSecondButtonReturn:
            try:
                sw.open_permission_panel("screen")
            except Exception:
                pass

    def toggleLive_(self, sender=None):
        self._toggle_live()

    def toggleLiveMenu_(self, sender=None):
        self._toggle_live()

    def emergencyMenu_(self, sender=None):
        self._emergency_stop()

    def saveSettings_(self, sender=None):
        f = self._fields
        env_updates = {}
        gw_url = f["gw_url"].stringValue().strip() or "https://api.openai.com"
        env_updates["VOICEISLE_GATEWAY_URL"] = gw_url
        asr_url = f["asr_url"].stringValue().strip()
        env_updates["VOICEISLE_ASR_URL"] = asr_url
        env_updates["VOICEISLE_ASR_MODEL"] = f["asr_model"].stringValue().strip() or "whisper-1"
        env_updates["VOICEISLE_ASR_LANGUAGE"] = f["asr_lang"].stringValue().strip() or "zh"
        env_updates.setdefault("VOICEISLE_BRIDGE_KEY", read_env().get("VOICEISLE_BRIDGE_KEY", "local-bridge-ok"))
        update_env(env_updates)

        try:
            gw_key = f["gw_key"].stringValue().strip()
            if gw_key and not gw_key.startswith("${saved:"):
                sw.save_gateway_key_dpapi(gw_key, root=ROOT)
                f["gw_key"].setStringValue_("${saved:gateway_key}")
                f["gw_key"].setPlaceholderString_("已保存（留空保持不变）")
            asr_key = f["asr_key"].stringValue().strip()
            if asr_key and not asr_key.startswith("${saved:"):
                sw.save_asr_key_dpapi(asr_key, root=ROOT)
                f["asr_key"].setStringValue_("${saved:asr_key}")
                f["asr_key"].setPlaceholderString_("已保存（留空保持不变）")
        except Exception as exc:
            self._log(f"保存密钥失败: {exc}")

        title = f["provider"].selectedItem().title()
        provider = "gateway_pro"
        for p, label in PROVIDER_LABELS.items():
            if label == title:
                provider = p
                break
        self._readonly_default = bool(self._dry_check.state())
        prefs = load_ui_prefs()
        prefs.update({
            "dry_run": self._readonly_default,
            "live_on_start": bool(self._live_start_check.state()),
            "tts": bool(self._tts_check.state()),
        })
        save_ui_prefs(prefs)
        set_bridge_port(self.bridge_port, provider)
        self._log(f"配置已保存（provider={provider}），正在重启引擎…")
        self._restart_engine()

    @objc.python_method
    def _restart_engine(self):
        # 这个函数由界面按钮触发，直接在 main thread 停引擎；
        # 不要放到后台线程里调用 AppKit/事件监听清理（曾导致重启时进程崩溃退出）。
        self._set_status("正在重启引擎…")
        self._hud_state("idle", "声屿 · 重启中", "")
        self._stop_engine()
        self._start_engine(show_window=False)

    def stopEngine_(self, sender=None):
        self._stop_engine()

    def sendCommand_(self, sender=None):
        text = self._command_field.stringValue().strip() if self._command_field is not None else ""
        if not text:
            return
        self._command_field.setStringValue_("")
        self._on_speech_text(text, source="text")

    def quitApp_(self, sender=None):
        AppHelper.callAfter(AppKit.NSApp.terminate_, None)


_APP_DELEGATE = None
_INSTANCE_LOCK = None


def _acquire_instance_lock():
    """防止重复启动（双击 launcher 多次时只保留一个实例）。"""
    import fcntl
    import tempfile
    path = os.path.join(tempfile.gettempdir(), "voiceisle_mac_app.lock")
    fh = open(path, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def main() -> None:
    global _APP_DELEGATE, _INSTANCE_LOCK
    _INSTANCE_LOCK = _acquire_instance_lock()
    if _INSTANCE_LOCK is None:
        print("声屿 · VoiceIsle 已在运行，无需重复打开。")
        return
    app = AppKit.NSApplication.sharedApplication()
    _APP_DELEGATE = VoiceIsleMacApp.alloc().init()
    app.setDelegate_(_APP_DELEGATE)
    app.finishLaunching()
    app.run()


if __name__ == "__main__":
    main()
