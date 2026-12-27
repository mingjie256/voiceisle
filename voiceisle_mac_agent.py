# -*- coding: utf-8 -*-
"""macOS 版执行代理：替代 sayhand.exe 的作用。

职责：
  - 维护与桥接 `/v1/responses` 的多轮对话（Responses API + SSE）
  - 每轮带一张最新截图；解析模型输出的 function calls
  - 在本机执行工具：act（Quartz 键鼠）、look_closer/look_back/switch_display、标注、wait、ask_confirm、done
  - 语音/文字输入由外部（HUD/热键）投递到事件队列

设计要点：
  - 所有坐标均以“模型看到的截图像素”为准，执行时换算为全局点坐标
  - 标注（draw/label/reply）绘制在 HUD 的穿透标注层，不进入截图
  - 桥接已负责模型路由、只读硬锁、fast-lane、TTS、[Win焦点] 等
"""
from __future__ import annotations

import json
import queue
import re
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, Callable

import httpx
import Quartz

from voiceisle_mac_screen import (
    ScreenFrame,
    capture_display,
    list_displays,
    image_diff,
    pil_to_data_url,
    wait_screen_settle,
)
from voiceisle_mac_input import MacActuator
from voiceisle_mac_marks import MarksStore
from voiceisle_mac_ocr import find_text_in_frame, snap_click_to_text

ROOT = Path(__file__).resolve().parent
PROMPT_DIR = ROOT / "prompts" / "mac"

STEP_DO = [
    "click", "double_click", "right_click", "move", "drag", "hold", "release", "scroll",
    "type_text", "hotkey", "open_app", "pause", "wait", "task", "take_note",
]


def _load_tools_toml() -> dict[str, str]:
    try:
        data = tomllib.loads((PROMPT_DIR / "tools.toml").read_text(encoding="utf-8"))
        return {k: (v if isinstance(v, str) else "") for k, v in data.items()}
    except Exception:
        return {}


def _expand_prompt(text: str, *, streaming: bool, ask_first: bool = True) -> str:
    def keep(flag: bool, content: str) -> str:
        return content if flag else ""

    text = re.sub(r"\{\{streaming\}\}(.*?)\{\{/streaming\}\}\n?", lambda m: keep(streaming, m.group(1)), text, flags=re.S)
    text = re.sub(r"\{\{push_to_talk\}\}(.*?)\{\{/push_to_talk\}\}\n?", lambda m: keep(not streaming, m.group(1)), text, flags=re.S)
    text = re.sub(r"\{\{ask_first\}\}(.*?)\{\{/ask_first\}\}\n?", lambda m: keep(ask_first, m.group(1)), text, flags=re.S)
    text = re.sub(r"\{\{not_admin\}\}.*?\{\{/not_admin\}\}\n?", "", text, flags=re.S)
    text = re.sub(r"\{\{small_image\}\}.*?\{\{/small_image\}\}\n?", "", text, flags=re.S)
    # 去掉 // 注释行
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith("//")]
    return "\n".join(lines).strip()


def build_system_prompt(*, streaming: bool = False) -> str:
    raw = (PROMPT_DIR / "system.md").read_text(encoding="utf-8")
    return _expand_prompt(raw, streaming=streaming, ask_first=True)


def build_tools() -> list[dict[str, Any]]:
    td = _load_tools_toml()

    def desc(key: str, default: str) -> str:
        return td.get(key) or default

    step_props = {
        "do": {"type": "string", "enum": STEP_DO, "description": "步骤类型"},
        "x": {"type": "number"}, "y": {"type": "number"},
        "to_x": {"type": "number"}, "to_y": {"type": "number"},
        "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
        "notches": {"type": "number"},
        "text": {"type": "string"}, "keys": {"type": "string"},
        "name": {"type": "string"}, "ms": {"type": "number"},
        "button": {"type": "string"},
    }
    tools: list[dict[str, Any]] = [
        {
            "type": "function", "name": "act",
            "description": desc("act", "用鼠标和键盘操作电脑：一步，或者好几步按顺序做。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": step_props,
                            "required": ["do"],
                            "additionalProperties": True,
                        },
                    }
                },
                "required": ["steps"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "click_text",
            "description": desc(
                "click_text",
                "在当前屏幕按文字找到按钮/控件，并点击它的中心。小按钮或按坐标老点不中时优先用它；"
                "text 写屏幕上看得见的字，比如“发送”“保存”“确定”。occurrence 是第几个匹配（从 1 开始）。",
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "occurrence": {"type": "integer", "minimum": 1},
                    "contains": {"type": "boolean"},
                    "double": {"type": "boolean"},
                },
                "required": ["text"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "look_closer",
            "description": desc("look_closer", "放大屏幕上的一块，(x, y) 是左上角，(to_x, to_y) 是右下角。"),
            "parameters": {
                "type": "object",
                "properties": {"x": {"type": "number"}, "y": {"type": "number"}, "to_x": {"type": "number"}, "to_y": {"type": "number"}},
                "required": ["x", "y", "to_x", "to_y"],
            },
        },
        {
            "type": "function", "name": "look_back",
            "description": "再看一次之前的画面，最多四张，会和下一张截图一起给你。count 是往前看的张数（1~4）。",
            "parameters": {
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 4}},
                "required": [],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "switch_display",
            "description": desc("switch_display", "换到另一块屏幕，下一张截图就是它的。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["next", "prev"]},
                    "index": {"type": "integer"},
                },
                "required": [],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "draw",
            "description": desc("draw", "在屏幕上画一笔（line/arrow/circle/box）。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ["line", "arrow", "circle", "box"]},
                    "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                    "x": {"type": "number"}, "y": {"type": "number"},
                    "to_x": {"type": "number"}, "to_y": {"type": "number"},
                    "id": {"type": "string"},
                    "text": {"type": "string"},
                    "color": {"type": "string"},
                    "stay": {"type": "string", "enum": ["short", "long", "keep"]},
                },
                "required": [],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "label",
            "description": desc("label", "在屏幕上写几个字，(x, y) 是左上角。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number"}, "y": {"type": "number"},
                    "text": {"type": "string"},
                    "id": {"type": "string"},
                    "with": {"type": "string"},
                    "size": {"type": "string"}, "color": {"type": "string"},
                    "plate": {"type": "string"},
                    "stay": {"type": "string", "enum": ["short", "long", "keep"]},
                },
                "required": ["x", "y", "text"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "reply",
            "description": desc("reply", "对用户说一句话，写在屏幕上。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "x": {"type": "number"}, "y": {"type": "number"},
                    "finished": {"type": "boolean"},
                    "size": {"type": "string"}, "color": {"type": "string"},
                    "plate": {"type": "string"},
                    "stay": {"type": "string", "enum": ["short", "long", "keep"]},
                },
                "required": ["text"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "edit_text",
            "description": desc("edit_text", "擦掉一条字里的一行，重新写。"),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "line": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "line", "text"],
            },
        },
        {
            "type": "function", "name": "move_mark",
            "description": desc("move_mark", "把一个标注挪到别处。"),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"}},
                "required": ["id", "x", "y"],
            },
        },
        {
            "type": "function", "name": "restyle",
            "description": desc("restyle", "改一个标注的大小、颜色或底色。"),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"}, "size": {"type": "string"},
                    "color": {"type": "string"}, "plate": {"type": "string"},
                },
                "required": ["id"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "erase",
            "description": desc("erase", "擦掉你的一个标注；id=all 是全部擦掉。"),
            "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        },
        {
            "type": "function", "name": "wait",
            "description": desc("wait", "现在没有要做的。for=user/step/screen。"),
            "parameters": {
                "type": "object",
                "properties": {"for": {"type": "string", "enum": ["user", "step", "screen"]}},
                "required": ["for"],
                "additionalProperties": True,
            },
        },
        {
            "type": "function", "name": "ask_confirm",
            "description": desc("ask_confirm", "做收不回来的一步之前，先问用户。"),
            "parameters": {"type": "object", "properties": {"what": {"type": "string"}}, "required": ["what"]},
        },
        {
            "type": "function", "name": "done",
            "description": desc("done", "用户要的都办完了，屏幕上也看得到。"),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    ]
    return tools


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        v = json.loads(str(raw))
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


class VoiceIsleAgent:
    def __init__(
        self,
        bridge_url: str,
        bridge_key: str,
        model: str,
        *,
        dry_run: bool = False,
        streaming: bool = False,
        on_state: Callable[[str, str, str], None] | None = None,
        on_confirm: Callable[[str], None] | None = None,
        on_confirm_clear: Callable[[], None] | None = None,
        on_marks: Callable[[], None] | None = None,
        on_display: Callable[[float, float], None] | None = None,
        on_turn_change: Callable[[bool], None] | None = None,
        marks: MarksStore | None = None,
    ) -> None:
        self.bridge_url = bridge_url.rstrip("/")
        self.bridge_key = bridge_key
        self.model = model or "gateway-pro"
        self.dry_run = bool(dry_run)
        self.streaming = bool(streaming)
        self.on_state = on_state
        self.on_confirm = on_confirm
        self.on_confirm_clear = on_confirm_clear
        self.on_marks = on_marks
        self.on_display = on_display
        self.on_turn_change = on_turn_change
        self.marks = marks or MarksStore()
        self.actuator = MacActuator(dry_run=self.dry_run)
        self.tools = build_tools()
        self.system_prompt = build_system_prompt(streaming=self.streaming)
        self.history: list[dict[str, Any]] = []
        self.display_index = 0
        self.task_name = ""
        self.notes: list[str] = []
        self._recent_frames: list[ScreenFrame] = []
        self._last_clicks: list[tuple[float, float]] = []
        self._client = httpx.Client(timeout=httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0))
        self._events: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._interrupt = threading.Event()
        self._wait_mode: str | None = None
        self._wait_frame: ScreenFrame | None = None
        self._confirm_what = ""
        self._watcher_running = False
        self._turn_active = False
        self._lock = threading.Lock()
        # 用于屏幕变化检测
        self._last_state = "idle"

    # ------------------------------------------------------------ 事件入口
    def start(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._stop.clear()
            self._worker = threading.Thread(target=self._run_worker, name="voiceisle-agent", daemon=True)
            self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        self._interrupt.set()
        try:
            self._events.put_nowait(("stop", None))
        except Exception:
            pass
        self.actuator.release_all()

    def is_busy(self) -> bool:
        """是否有回合正在执行（供界面屏蔽任务中的语音输入）。"""
        return bool(self._turn_active)

    def _notify_turn(self, active: bool) -> None:
        cb = self.on_turn_change
        if cb:
            try:
                cb(active)
            except Exception:
                pass

    def submit_speech(self, text: str) -> None:
        text = (text or "").strip()
        if text:
            self._events.put(("speech", text))

    def submit_confirm(self, ok: bool) -> None:
        self._events.put(("confirm", bool(ok)))

    def submit_resume(self, reason: str = "screen_changed") -> None:
        self._events.put(("resume", reason))

    def emergency_stop(self) -> None:
        self._interrupt.set()
        try:
            self.actuator.release_all()
        except Exception:
            pass
        try:
            self.marks.clear()
            if self.on_marks:
                self.on_marks()
        except Exception:
            pass
        try:
            httpx.post(f"{self.bridge_url}/tts/stop", timeout=2.0)
        except Exception:
            pass
        try:
            httpx.post(f"{self.bridge_url}/control", json={"muted": True}, timeout=2.0)
        except Exception:
            pass
        self._set_state("idle", "已急停", "按 F8 重新开始")
        # 清空事件队列里未处理的输入
        try:
            while True:
                self._events.get_nowait()
        except Exception:
            pass

    def set_dry_run(self, value: bool) -> None:
        self.dry_run = bool(value)
        self.actuator.dry_run = self.dry_run
        self._set_state("idle", "只读标注" if self.dry_run else "声屿 · 随时待命", "")

    def set_muted(self, muted: bool) -> None:
        try:
            httpx.post(f"{self.bridge_url}/control", json={"muted": bool(muted)}, timeout=2.0)
        except Exception:
            pass
        if muted:
            self._interrupt.set()

    # ------------------------------------------------------------ 状态/标注辅助
    def _set_state(self, state: str, title: str, subtitle: str = "") -> None:
        self._last_state = state
        if self.on_state:
            try:
                self.on_state(state, title, subtitle)
            except Exception:
                pass

    def _marks_changed(self) -> None:
        if self.on_marks:
            try:
                self.on_marks()
            except Exception:
                pass

    # ------------------------------------------------------------ worker
    def _run_worker(self) -> None:
        while not self._stop.is_set():
            try:
                kind, payload = self._events.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "stop":
                break
            try:
                if kind == "speech":
                    self._turn(speech=str(payload))
                elif kind == "resume":
                    self._turn(speech=None, resume_reason=str(payload or "screen_changed"))
                elif kind == "confirm":
                    self._turn(speech=None, confirm=bool(payload))
            except Exception as exc:  # 不让单个回合的异常杀死 worker
                self._set_state("error", "出错", f"{type(exc).__name__}: {exc}")
                time.sleep(0.5)

    def _capture(self, settle: bool = False) -> ScreenFrame:
        if settle:
            try:
                return wait_screen_settle(self._wait_frame, self.display_index)
            except Exception:
                pass
        return capture_display(self.display_index)

    def _user_message(
        self, frame: ScreenFrame, *, speech: str | None, extra_images: list[tuple[str, str]] | None = None
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        if speech is not None:
            content.append({"type": "input_text", "text": f"The user says: {speech}"})
        else:
            content.append({"type": "input_text", "text": "The user has said nothing new."})
        content.append({"type": "input_text", "text": f"Screen now, {frame.width}x{frame.height} pixels:"})
        for label, data_url in (extra_images or []):
            if label:
                content.append({"type": "input_text", "text": label})
            content.append({"type": "input_image", "image_url": data_url})
        content.append({"type": "input_image", "image_url": frame.data_url()})
        return {"role": "user", "content": content}

    def _call_model(self, body: dict[str, Any]) -> tuple[list[dict[str, Any]], str, str | None]:
        """同步流式调用桥接 /v1/responses。返回 (function_call_items, assistant_text, error)。"""
        url = f"{self.bridge_url}/v1/responses"
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.bridge_key:
            headers["Authorization"] = f"Bearer {self.bridge_key}"
        done_items: dict[str, dict[str, Any]] = {}
        text_parts: list[str] = []
        final_items: list[dict[str, Any]] = []
        err: str | None = None
        with self._client.stream("POST", url, headers=headers, json=body) as r:
            if r.status_code != 200:
                try:
                    r.read()
                except Exception:
                    pass
                return [], "", f"HTTP {r.status_code}: {r.text[:300]}"
            for line in r.iter_lines():
                if self._interrupt.is_set():
                    break
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except Exception:
                    continue
                et = str(ev.get("type") or "")
                if et in ("error", "response.failed"):
                    err = json.dumps(ev, ensure_ascii=False)[:300]
                    break
                if et == "response.output_item.done":
                    it = ev.get("item")
                    if isinstance(it, dict) and it.get("type") == "function_call":
                        done_items[str(it.get("id") or "")] = it
                elif et == "response.output_text.delta":
                    text_parts.append(str(ev.get("delta") or ""))
                elif et == "response.completed":
                    resp_obj = ev.get("response") or {}
                    final_items = [i for i in (resp_obj.get("output") or []) if isinstance(i, dict) and i.get("type") == "function_call"]
                    # 不再等待后续行
                    break
        items = final_items or list(done_items.values())
        # 兼容：没有 SSE 事件但 response.completed 缺失时，从 done items 取
        return items, "".join(text_parts), err

    def _turn(
        self,
        *,
        speech: str | None = None,
        resume_reason: str | None = None,
        confirm: bool | None = None,
    ) -> None:
        self._interrupt.clear()
        self._turn_active = True
        self._notify_turn(True)
        self._wait_mode = None
        try:
            # 1) 处理确认结果 / 续跑提示
            if confirm is not None:
                verdict = "the user confirmed; do exactly this step now, once." if confirm else "the user did not confirm; ask the user what to do instead."
                # 用确认结果替换掉上一轮那条“已请求确认”的输出，避免同一 call_id 出现两条输出
                replaced = False
                for idx in range(len(self.history) - 1, -1, -1):
                    it = self.history[idx]
                    if it.get("type") == "function_call_output" and it.get("call_id") == self._confirm_call_id:
                        it["output"] = verdict
                        replaced = True
                        break
                if not replaced:
                    self.history.append({"type": "function_call_output", "call_id": self._confirm_call_id, "output": verdict})
                speech = None
                if self.on_confirm_clear:
                    try:
                        self.on_confirm_clear()
                    except Exception:
                        pass
            # 2) 截图
            if speech is not None:
                self._set_state("listening", "正在听", speech[:40])
            frame = self._capture(settle=(resume_reason in ("step", "screen_changed") and self._wait_frame is not None))
            self._wait_frame = frame
            self._set_state("thinking" if not self.dry_run else "readonly", "只读标注" if self.dry_run else "任务中", "正在看…" if not self.dry_run else "任务中 · 正在看…")
            extra_images: list[tuple[str, str]] = []
            # 收起上一轮的放大图/历史图：本轮重新生成
            self._pending_zoom: list[tuple[str, str]] = []
            self.history.append(self._user_message(frame, speech=speech, extra_images=extra_images))

            max_iters = 12
            for _ in range(max_iters):
                if self._interrupt.is_set():
                    break
                body = {
                    "model": self.model,
                    "instructions": self.system_prompt,
                    "input": self._prune_history(self.history),
                    "tools": self.tools,
                    "tool_choice": "auto",
                    "stream": True,
                    "store": False,
                }
                items, text, err = self._call_model(body)
                if err:
                    self._set_state("error", "模型调用失败", err[:80])
                    return
                if not items:
                    # 纯文本回复：显示为 reply 卡片后结束本回合
                    if text.strip():
                        self.marks.add_reply({"text": text.strip(), "finished": True})
                        self._marks_changed()
                    self._set_state("idle", self.task_name or "声屿 · 随时待命", "")
                    return
                # 追加 assistant function_call 项
                for it in items:
                    self.history.append({
                        "type": "function_call",
                        "id": it.get("id"),
                        "call_id": it.get("call_id"),
                        "name": it.get("name"),
                        "arguments": it.get("arguments") if isinstance(it.get("arguments"), str) else json.dumps(it.get("arguments") or {}, ensure_ascii=False),
                    })
                # 依次执行
                self._last_clicks = []
                terminal = False
                wait_mode: str | None = None
                for it in items:
                    call_id = str(it.get("call_id") or "")
                    name = str(it.get("name") or "")
                    args = _parse_args(it.get("arguments"))
                    out_text, is_terminal, wm, extra = self._execute_tool(name, args, call_id)
                    self.history.append({"type": "function_call_output", "call_id": call_id, "output": out_text})
                    if is_terminal:
                        terminal = True
                        wait_mode = wm
                        break
                    if extra:
                        self._pending_zoom.extend(extra)
                if terminal:
                    if wait_mode == "confirm":
                        self._wait_mode = "confirm"
                        self._confirm_call_id = str(items[-1].get("call_id") or "") if items else ""
                        # 找最后一个 ask_confirm 的 call_id
                        for it in reversed(items):
                            if str(it.get("name") or "") == "ask_confirm":
                                self._confirm_call_id = str(it.get("call_id") or "")
                                break
                        self._set_state("confirm", "需要确认", self._confirm_what)
                        if self.on_confirm:
                            try:
                                self.on_confirm(self._confirm_what)
                            except Exception:
                                pass
                        return
                    if wait_mode in ("user", "step"):
                        self._wait_mode = wait_mode
                        self._wait_frame = frame
                        if wait_mode == "step":
                            self._set_state("readonly", "任务中 · 等你操作" if not self.dry_run else "只读标注", "已标注 · 等你操作")
                            self._spawn_step_watcher()
                        else:
                            self._set_state("idle", "已暂停 · 等你说话", self.task_name)
                        return
                    if wait_mode == "screen":
                        self._wait_mode = "screen"
                        self._wait_frame = frame
                        self._set_state("acting", "任务中" if not self.dry_run else "只读标注", self.task_name or "等屏幕变化…")
                        self._spawn_screen_watcher()
                        return
                    # done / reply finished
                    self._set_state("idle", self.task_name or "声屿 · 随时待命", "")
                    return
                # 非终态：等画面稳定后进入下一步
                prev_frame = frame
                settle = any(str(i.get("name")) in ("act", "click_text") for i in items)
                if settle:
                    frame = self._capture(settle=True)
                    self._wait_frame = frame
                else:
                    time.sleep(0.15)
                    frame = self._capture(settle=False)
                    self._wait_frame = frame
                self._recent_frames.append(frame)
                if len(self._recent_frames) > 4:
                    self._recent_frames = self._recent_frames[-4:]
                extra_images = list(self._pending_zoom)
                self._pending_zoom = []
                if self._last_clicks and prev_frame is not None:
                    try:
                        changed = image_diff(prev_frame.image, frame.image)
                        if changed < 0.004:
                            mx, my = self._last_clicks[-1]
                            zoom = self._click_zoom(frame, mx, my)
                            if zoom:
                                extra_images.append((
                                    f"上一轮点击后画面几乎没变。红十字是上次点击的中心（模型坐标 {round(mx)},{round(my)}）。"
                                    "如果没点中：不要重复同一个坐标；优先用 click_text 按文字点按钮，或看这张放大图修正坐标后点一次；"
                                    "聊天软件打完字也可以直接按 enter 发送。",
                                    zoom,
                                ))
                    except Exception:
                        pass
                self.history.append(self._user_message(frame, speech=None, extra_images=extra_images))
                # 记录到最近帧缓存（供 look_back）
                self._set_state("thinking" if not self.dry_run else "readonly", "只读标注" if self.dry_run else "任务中", "正在看…" if not self.dry_run else "任务中 · 正在看…")
            if self._interrupt.is_set():
                self._set_state("idle", "已停止", "")
        finally:
            was_active = self._turn_active
            self._turn_active = False
            if was_active:
                self._notify_turn(False)

    def _click_zoom(self, frame: ScreenFrame, mx: float, my: float, radius: float = 120.0) -> str | None:
        """点击后画面没变化时，生成以点击点为中心、带红十字的放大图。"""
        try:
            from PIL import ImageDraw

            full = frame.full_image
            fx = full.width / max(1.0, float(frame.width))
            fy = full.height / max(1.0, float(frame.height))
            px, py = mx * fx, my * fy
            rx, ry = radius * fx, radius * fy
            box = (
                int(max(0, px - rx)),
                int(max(0, py - ry)),
                int(min(full.width, px + rx)),
                int(min(full.height, py + ry)),
            )
            if box[2] - box[0] < 20 or box[3] - box[1] < 20:
                return None
            crop = full.crop(box).convert("RGB")
            cx, cy = px - box[0], py - box[1]
            arm = max(16, int(min(crop.width, crop.height) * 0.06))
            draw = ImageDraw.Draw(crop)
            draw.ellipse((cx - arm, cy - arm, cx + arm, cy + arm), outline=(255, 40, 40), width=4)
            draw.line((cx - arm * 2, cy, cx + arm * 2, cy), fill=(255, 40, 40), width=3)
            draw.line((cx, cy - arm * 2, cx, cy + arm * 2), fill=(255, 40, 40), width=3)
            if crop.width < 560:
                scale = 560 / crop.width
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            return pil_to_data_url(crop)
        except Exception:
            return None

    def _prune_history(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """控制上下文长度：只按整轮裁剪（保留 function_call 与 output 的配对），旧截图换成占位文本。"""
        max_items = 120
        start = 0
        if len(items) > max_items:
            user_idxs = [i for i, it in enumerate(items) if it.get("role") == "user"]
            for idx in user_idxs:
                if idx > 0 and len(items) - idx <= max_items:
                    start = idx
                    break
        user_positions = [i for i, it in enumerate(items) if it.get("role") == "user"]
        image_keep_from = user_positions[-2] if len(user_positions) >= 2 else 0
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            if idx < start:
                continue
            role = item.get("role")
            if role == "user" and isinstance(item.get("content"), list) and idx < image_keep_from:
                new_content: list[dict[str, Any]] = []
                for c in item["content"]:
                    if isinstance(c, dict) and c.get("type") == "input_image":
                        new_content.append({"type": "input_text", "text": "[previous frame omitted]"})
                    else:
                        new_content.append(c)
                out.append({"role": "user", "content": new_content})
            else:
                out.append(item)
        return out

    # ------------------------------------------------------------ 工具执行
    def _execute_tool(self, name: str, args: dict[str, Any], call_id: str) -> tuple[str, bool, str | None, list[tuple[str, str]]]:
        """返回 (output_text, terminal, wait_mode, extra_images)。"""
        try:
            if name == "act":
                return self._tool_act(args)
            if name == "click_text":
                frame = self._wait_frame
                if frame is None:
                    return ("没有可用截图，请重新观察。", False, None, [])
                text = str(args.get("text") or "").strip()
                try:
                    occurrence = int(args.get("occurrence") or 1)
                except Exception:
                    occurrence = 1
                exact = not bool(args.get("contains"))
                try:
                    hit = find_text_in_frame(frame, text, occurrence=occurrence, exact=exact)
                except Exception as exc:
                    return (f"找文字失败: {type(exc).__name__}: {exc}", False, None, [])
                if not hit:
                    return (f"屏幕上没有找到文字「{text}」。可以先放大那一块核对，再试别的文字。", False, None, [])
                gx, gy = float(hit["gx"]), float(hit["gy"])
                if self.dry_run:
                    return (f"只读模式，未点击。文字「{hit['text']}」在屏幕 ({round(gx)},{round(gy)})。", False, None, [])
                count = 2 if args.get("double") else 1
                self._set_state("acting", "任务中", f"click_text {hit['text']}")
                self.actuator.click(gx, gy, count=count)
                self._last_clicks.append((float(hit["mx"]), float(hit["my"])))
                time.sleep(0.12)
                return (
                    f"已点击文字「{hit['text']}」的中心 (屏幕 {round(gx)},{round(gy)}，第 {hit['occurrence']}/{hit['total']} 个匹配)。",
                    False,
                    None,
                    [],
                )
            if name == "look_closer":
                frame = self._wait_frame
                if frame is None:
                    return ("没有可用截图，请重新观察。", False, None, [])
                img = frame.crop_zoom(float(args.get("x", 0)), float(args.get("y", 0)), float(args.get("to_x", 0)), float(args.get("to_y", 0)))
                if img is None:
                    return ("裁剪区域无效，请给出更大的区域或按当前截图坐标再试。", False, None, [])
                return ("放大图会随下一张截图一起给你。", False, None, [("Zoomed view:", pil_to_data_url(img))])
            if name == "look_back":
                try:
                    cnt = int(args.get("count", args.get("n", 1)))
                except Exception:
                    cnt = 1
                cnt = max(1, min(4, cnt))
                frames = self._recent_frames[-cnt:]
                extra = [(f"Earlier screen (-{i + 1}):", f.data_url()) for i, f in enumerate(reversed(frames))]
                return ("之前的画面会随下一张截图一起给你。" if extra else "没有更早的画面。", False, None, extra)
            if name == "switch_display":
                displays = list_displays()
                if not displays:
                    return ("没有检测到其他屏幕。", False, None, [])
                idx = args.get("index")
                if idx is None:
                    direction = str(args.get("direction") or "next").lower()
                    delta = 1 if direction != "prev" else -1
                    self.display_index = (self.display_index + delta) % len(displays)
                else:
                    try:
                        self.display_index = int(idx) % len(displays)
                    except Exception:
                        pass
                d = displays[self.display_index]
                if self.on_display:
                    try:
                        self.on_display(d.x, d.y)
                    except Exception:
                        pass
                return (f"已切换到第 {self.display_index + 1} 块屏幕（{round(d.width)}x{round(d.height)} 点）。", False, None, [])
            if name == "draw":
                mid = str(args.get("id") or "")
                m = self.marks.add_draw(args, mark_id=mid or None)
                self._marks_changed()
                return (f"已画 id={m}。", False, None, [])
            if name == "label":
                mid = str(args.get("id") or "")
                m = self.marks.add_label(args, mark_id=mid or None)
                self._marks_changed()
                return (f"已标注 id={m}。", False, None, [])
            if name == "reply":
                mid = str(args.get("id") or "")
                m = self.marks.add_reply(args, mark_id=mid or None)
                self._marks_changed()
                terminal = bool(args.get("finished"))
                return (f"已显示回复 id={m}。", terminal, "done" if terminal else None, [])
            if name == "edit_text":
                ok = self.marks.edit_text(str(args.get("id") or ""), line=args.get("line"), text=args.get("text"))
                self._marks_changed()
                return ("已修改。" if ok else "没有找到这条标注。", False, None, [])
            if name == "move_mark":
                ok = self.marks.move_mark(str(args.get("id") or ""), float(args.get("x", 0)), float(args.get("y", 0)))
                self._marks_changed()
                return ("已挪动。" if ok else "没有找到这条标注。", False, None, [])
            if name == "restyle":
                mid = str(args.get("id") or "")
                if mid == "all":
                    snapshot = self.marks.snapshot()
                    for mk in snapshot:
                        self.marks.restyle(mk.id, size=args.get("size"), color=args.get("color"), plate=args.get("plate"))
                    ok = True
                else:
                    ok = self.marks.restyle(mid, size=args.get("size"), color=args.get("color"), plate=args.get("plate"))
                self._marks_changed()
                return ("已修改样式。" if ok else "没有找到这条标注。", False, None, [])
            if name == "erase":
                n = self.marks.erase(args.get("id"))
                self._marks_changed()
                return (f"已擦掉 {n} 个标注。", False, None, [])
            if name == "wait":
                wf = str(args.get("for") or "user").lower()
                if wf not in ("user", "step", "screen"):
                    wf = "user"
                return (f"等待 {wf}。", True, wf, [])
            if name == "ask_confirm":
                self._confirm_what = str(args.get("what") or "继续吗？")
                return ("已向用户请求确认。", True, "confirm", [])
            if name == "done":
                return ("完成。", True, "done", [])
            return (f"未知工具: {name}", False, None, [])
        except Exception as exc:
            return (f"工具 {name} 执行出错: {type(exc).__name__}: {exc}", False, None, [])

    def _tool_act(self, args: dict[str, Any]) -> tuple[str, bool, str | None, list[tuple[str, str]]]:
        steps = args.get("steps") or []
        if not isinstance(steps, list):
            steps = []
        frame = self._wait_frame
        if frame is None:
            return ("没有可用截图，无法换算坐标。", False, None, [])
        if not steps:
            return ("steps 为空。", False, None, [])
        to_pts = frame.to_global_points
        results: list[str] = []
        wait_flag = False
        task_updates: list[str] = []
        notes: list[str] = []
        errors: list[str] = []
        for i, step in enumerate(steps):
            if self._interrupt.is_set():
                results.append("被用户中止")
                break
            if not isinstance(step, dict):
                errors.append(f"第 {i + 1} 步不是对象")
                continue
            do = str(step.get("do") or "").lower()
            if do == "task":
                self.task_name = str(step.get("name") or "")
                task_updates.append(self.task_name)
                results.append(f"task={self.task_name or '收起'}")
                if self.task_name:
                    self._set_state("acting", "任务中" if not self.dry_run else "只读标注", self.task_name)
                continue
            if do == "take_note":
                note = str(step.get("text") or "")
                if note:
                    self.notes.append(note)
                    notes.append(note)
                results.append("记了一笔")
                continue
            if do == "wait":
                wait_flag = True
                results.append("wait")
                break
            eff_step = step
            if do in ("click", "double_click", "right_click"):
                try:
                    mx, my = float(step.get("x", 0)), float(step.get("y", 0))
                    snapped = snap_click_to_text(frame, mx, my)
                    if snapped:
                        eff_step = dict(step)
                        eff_step["x"] = round(float(snapped["mx"]), 1)
                        eff_step["y"] = round(float(snapped["my"]), 1)
                except Exception:
                    eff_step = step
            desc = self.actuator.describe_step(eff_step)
            self._set_state("readonly" if self.dry_run else "acting", "只读标注" if self.dry_run else "任务中", desc[:48] if not self.dry_run else f"任务中 · {desc[:44]}")
            res = self.actuator.execute_step(eff_step, to_pts)
            if res.get("ok"):
                results.append(("would " if self.dry_run else "") + desc)
                if do in ("click", "double_click", "right_click"):
                    try:
                        self._last_clicks.append((float(eff_step.get("x", 0)), float(eff_step.get("y", 0))))
                    except Exception:
                        pass
            else:
                errors.append(f"第 {i + 1} 步失败 ({desc}): {res.get('error')}")
                if do in ("drag", "hold"):
                    self.actuator.release_all()
                break
            if do == "open_app":
                time.sleep(0.8)
            elif do in ("click", "double_click", "right_click", "hotkey", "type_text", "scroll", "drag"):
                time.sleep(0.12)
            elif do in ("pause",):
                pass
        out = "结果: " + "; ".join(results)
        if task_updates:
            out += f"\n当前任务: {task_updates[-1] or '已收起'}"
        if notes:
            out += "\n笔记: " + " | ".join(notes)
        if errors:
            out += "\n错误: " + " ; ".join(errors)
        if wait_flag:
            out += "\n截图会等画面稳定后再给你。"
        if self.dry_run:
            out += "\n（只读标注模式：没有真正点击或打字）"
        return (out, False, None, [])

    # ------------------------------------------------------------ 等待器
    def _spawn_screen_watcher(self) -> None:
        if self._watcher_running:
            return
        self._watcher_running = True
        base = self._wait_frame
        idx = self.display_index

        def _watch() -> None:
            try:
                deadline = time.time() + 300.0
                last = base
                while not self._stop.is_set() and self._wait_mode == "screen" and not self._interrupt.is_set():
                    if time.time() > deadline:
                        break
                    time.sleep(0.5)
                    try:
                        cur = capture_display(idx)
                    except Exception:
                        continue
                    if last is not None and image_diff(last.image, cur.image) > 0.012:
                        self._wait_mode = None
                        self._wait_frame = cur
                        self.submit_resume("screen_changed")
                        return
                    last = cur
                # 超时没有变化：不自动继续，安静待命
            finally:
                self._watcher_running = False
                self.actuator.release_all() if False else None

        threading.Thread(target=_watch, name="voiceisle-screen-watch", daemon=True).start()

    def _spawn_step_watcher(self) -> None:
        if self._watcher_running:
            return
        self._watcher_running = True

        def _read_idle() -> float:
            try:
                return float(Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGAnyInputEventType))
            except Exception:
                return 99.0

        def _watch() -> None:
            try:
                start = time.time()
                time.sleep(0.35)
                prev = _read_idle()
                while not self._stop.is_set() and self._wait_mode == "step" and not self._interrupt.is_set():
                    if time.time() - start > 600:
                        break
                    time.sleep(0.25)
                    cur = _read_idle()
                    # 计时被重置 = 0.35s 之后出现了新的键鼠事件（用户自己动手了）
                    if cur + 0.08 < prev:
                        time.sleep(0.5)
                        self._wait_mode = None
                        self.submit_resume("step")
                        return
                    prev = cur
            finally:
                self._watcher_running = False

        threading.Thread(target=_watch, name="voiceisle-step-watch", daemon=True).start()
