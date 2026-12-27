# -*- coding: utf-8 -*-
"""SayHand Pro Fast-Lane, Read-Only Hard Lock, and Per-App Notes (StarDive-inspired).

Clean, universal, zero-task-hack modules:
  1. `FastLaneMatcher`: <1ms deterministic local grammar for unambiguous high-frequency OS/browser
     commands (scroll, repeat scroll, page up/down, browser tab/refresh/back/zoom, copy/paste/undo,
     maximize/desktop/switch window) with explicit ambiguity exclusions (e.g. '撤回' never triggers Ctrl+Z).
  2. `ReadOnlyGuard`: Dual-defense hard lock when the user asks to only look/point/highlight/explain.
     Blocks all mutating `act` verbs on the wire so accidental clicks are physically impossible.
  3. `AppNotesStore`: Per-app concise user notes (`app_notes.json`), injected ONLY when that app holds
     Windows foreground focus — 0 tokens in all other apps!
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
APP_NOTES_PATH = ROOT / "app_notes.json"

BROWSER_PROCS = frozenset({
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "arc.exe", "opera.exe", "vivaldi.exe", "360chrome.exe", "360se.exe", "qqbrowser.exe",
    # macOS (bundle id 小写) 与浏览器名兜底
    "com.google.chrome", "com.google.chrome.canary", "com.microsoft.edgemac", "com.apple.safari",
    "org.mozilla.firefox", "com.brave.browser", "company.thebrowser.browser", "com.operasoftware.opera",
    "com.vivaldi.vivaldi", "chrome", "safari", "firefox", "msedge", "edge", "brave",
})

_IS_MAC = (__import__("sys").platform == "darwin")


def _hk(keys: str) -> str:
    """把 Windows 风格的快捷键翻译成当前平台的等价写法。"""
    if not _IS_MAC:
        return keys
    table = {
        "ctrl+end": "cmd+down", "ctrl+home": "cmd+up",
        "alt+left": "cmd+[", "alt+right": "cmd+]",
        "alt+f4": "cmd+w", "alt+tab": "cmd+tab",
    }
    if keys in table:
        return table[keys]
    if keys in ("ctrl+tab", "ctrl+shift+tab"):
        return keys  # macOS 浏览器切换标签页仍是 Control+Tab
    if keys.startswith("ctrl+"):
        return "cmd+" + keys[len("ctrl+"):]
    return keys

# Mutating verbs blocked server-side when Read-Only Hard Lock is active
READONLY_MUTATING_VERBS = frozenset({
    "click", "double_click", "right_click", "drag", "move",
    "hold", "release", "scroll", "type_text", "hotkey", "open_app",
})


# ---------------------------------------------------------------------------
# Request Parsing Helpers (Exact SayHand Rust `agent.rs` / `vision.rs` Contract)
# ---------------------------------------------------------------------------

_USER_SAYS_RE = re.compile(r"The user says:\s*(.+)")
_SCREEN_SIZE_RE = re.compile(r"Screen now,\s*(\d+)x(\d+)\s*pixels:")


def extract_turn_meta(orig_body: dict[str, Any]) -> tuple[str, bool, tuple[int, int], list[tuple[str, str]]]:
    """Return `(fresh_user_speech, has_nothing_new, (screen_w, screen_h), recent_tool_outputs)`.

    - `fresh_user_speech`: non-empty ONLY when SayHand sent `The user says: ...` in the latest turn.
    - `has_nothing_new`: True when SayHand sent `The user has said nothing new.`.
    - `(screen_w, screen_h)`: exact pixel dimensions of the current screenshot (default 1638x1022).
    - `recent_tool_outputs`: list of `(call_id, output)` from `function_call_output` items in input.
    """
    inp = orig_body.get("input")
    if not isinstance(inp, list) or not inp:
        return "", False, (1638, 1022), []

    tool_outputs: list[tuple[str, str]] = []
    for it in inp:
        if isinstance(it, dict) and it.get("type") == "function_call_output":
            tool_outputs.append((str(it.get("call_id") or ""), str(it.get("output") or "")))

    last_u = next((it for it in reversed(inp) if isinstance(it, dict) and it.get("role") == "user"), None)
    if not last_u:
        return "", False, (1638, 1022), tool_outputs

    content = last_u.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        texts = [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "input_text"]
    elif isinstance(content, str):
        texts = [content]
    joined = "\n".join(texts)

    speech = ""
    m_say = _USER_SAYS_RE.search(joined)
    if m_say:
        speech = m_say.group(1).strip()
    nothing_new = "The user has said nothing new." in joined

    w, h = 1638, 1022
    m_sz = _SCREEN_SIZE_RE.search(joined)
    if m_sz:
        w, h = int(m_sz.group(1)), int(m_sz.group(2))
    return speech, nothing_new, (w, h), tool_outputs


# ---------------------------------------------------------------------------
# Feature #2: Read-Only Hard Security Lock (`readonly_guard`)
# ---------------------------------------------------------------------------

_READONLY_ON_RE = re.compile(
    r"(?:只看|别点|不要点|不要操作|别操作|别动鼠标|不用点|不要帮我点|"
    r"框出来|标出来|标一下|指给我看|指一下|指出|在哪里|在哪儿|教我怎么|教我做|怎么弄)"
)
_READONLY_OFF_RE = re.compile(
    r"(?:帮我点|帮我按|帮我操作|你来点|你来操作|帮我打开|帮我输|帮我发|帮我删|帮我关|帮我搜|"
    r"打开|点击|点一下|双击|拖动|输入|发送|关闭|删除|保存|滚动|往下|往上|执行|运行|确认)"
)


class ReadOnlyGuard:
    """Tracks read-only intent across turns and hard-blocks mutating `act` steps on the wire."""

    def __init__(self) -> None:
        self.active: bool = False
        self._activated_at: float = 0.0

    def update_from_speech(self, speech: str) -> bool:
        s = (speech or "").strip()
        if not s:
            # Expire read-only automatically after 45s of silence
            if self.active and (time.monotonic() - self._activated_at) > 45.0:
                self.active = False
            return self.active

        if _READONLY_ON_RE.search(s):
            self.active = True
            self._activated_at = time.monotonic()
        elif _READONLY_OFF_RE.search(s):
            self.active = False
        return self.active

    def reset(self) -> None:
        self.active = False

    def sanitize_act_args(self, args_str: str) -> tuple[str, bool]:
        """Strip all mutating verbs from `act(steps=[...])` when read-only is active.

        Returns `(safe_args_json, was_blocked)`.
        """
        if not self.active:
            return args_str, False
        try:
            obj = json.loads(args_str)
        except Exception:
            return args_str, False
        if not isinstance(obj, dict) or not isinstance(obj.get("steps"), list):
            return args_str, False

        kept = []
        blocked = False
        for st in obj["steps"]:
            if isinstance(st, dict) and str(st.get("do") or "").strip().lower() in READONLY_MUTATING_VERBS:
                blocked = True
                continue
            kept.append(st)
        if not blocked:
            return args_str, False
        obj["steps"] = kept or [{"do": "wait"}]
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")), True


# ---------------------------------------------------------------------------
# Feature #1: 1ms Local Deterministic Fast-Lane (`fast_lane` + `instant`)
# ---------------------------------------------------------------------------

_MULTI_CLAUSE_RE = re.compile(r"(?:然后|并且|而且|接着|再把|再去|顺便|之后|完后|打开|点击|搜索|查找|输入|发给|发送|写)")
_AMBIGUOUS_RE = re.compile(r"(?:撤回|删除|删掉|付款|支付|下单|提交|确认|框出来|标出来|只看|别点)")


class FastLaneMatcher:
    """<1ms deterministic matcher for unambiguous OS/browser actions + instant `done()` follow-up."""

    def __init__(self) -> None:
        self._last_scroll: tuple[str, int, float] | None = None  # (direction, notches, ts)
        self._pending_done_call_id: str = ""
        self._pending_done_ts: float = 0.0

    def match_followup_done(self, nothing_new: bool, tool_outputs: list[tuple[str, str]]) -> bool:
        """If the previous turn was a 1-shot fast-lane command that succeeded, complete in 1ms with `done()`!"""
        if not nothing_new or not self._pending_done_call_id:
            return False
        if (time.monotonic() - self._pending_done_ts) > 12.0:
            self._pending_done_call_id = ""
            return False
        cid = self._pending_done_call_id
        for out_cid, out_txt in reversed(tool_outputs):
            if out_cid == cid:
                self._pending_done_call_id = ""
                low = out_txt.lower()
                return ("done" in low or "ok" in low) and ("failed" not in low and "refused" not in low)
        return False

    def match(
        self,
        speech: str,
        *,
        screen_size: tuple[int, int],
        fg_proc: str,
        readonly: bool = False,
    ) -> tuple[list[dict[str, Any]], str] | None:
        """Return `(act_steps, label)` on unambiguous 1ms match, or `None` to route to cloud VLM."""
        if readonly or not speech:
            return None
        s = re.sub(r"^(?:请|帮我|给我|麻烦|把屏幕|把页面|把窗口)\s*", "", speech.strip())
        clean = re.sub(r"[，,。！？!?、；;：:\s]+", "", s)
        if not clean or len(clean) > 14:
            return None
        if _MULTI_CLAUSE_RE.search(clean) or _AMBIGUOUS_RE.search(clean):
            return None

        cx, cy = screen_size[0] // 2, screen_size[1] // 2
        is_browser = (fg_proc or "").strip().lower() in BROWSER_PROCS
        now = time.monotonic()

        # 1) Scroll & Repeat Scroll ("再滚一点" / "再翻一页" within 15s)
        if re.fullmatch(r"(?:向下滚|往下滚|向下滚动|往下滚动|往下滑|下滑|向下滑|滚下去|往下看)", clean):
            self._last_scroll = ("down", 6, now)
            return [{"do": "scroll", "x": cx, "y": cy, "direction": "down", "notches": 6}], "scroll_down"
        if re.fullmatch(r"(?:向上滚|往上滚|向上滚动|往上滚动|往上滑|上滑|向上滑|滚上去|往上看)", clean):
            self._last_scroll = ("up", 6, now)
            return [{"do": "scroll", "x": cx, "y": cy, "direction": "up", "notches": 6}], "scroll_up"
        if re.fullmatch(r"(?:下一页|往下翻|向下翻|翻一页|往下翻一页|向下翻页|翻页)", clean):
            self._last_scroll = ("down", 12, now)
            return [{"do": "scroll", "x": cx, "y": cy, "direction": "down", "notches": 12}], "page_down"
        if re.fullmatch(r"(?:上一页|往上翻|向上翻|往上翻一页|向上翻页)", clean):
            self._last_scroll = ("up", 12, now)
            return [{"do": "scroll", "x": cx, "y": cy, "direction": "up", "notches": 12}], "page_up"
        if re.fullmatch(r"(?:再滚一点|再多滚一点|再来一点|继续滚|再往下一点|再往上一点|再翻一页|再来一页)", clean):
            if self._last_scroll and (now - self._last_scroll[2]) <= 15.0:
                direction, notches, _ = self._last_scroll
                if "上" in clean:
                    direction = "up"
                elif "下" in clean:
                    direction = "down"
                n = max(3, notches // 2) if "一点" in clean else notches
                self._last_scroll = (direction, n, now)
                return [{"do": "scroll", "x": cx, "y": cy, "direction": direction, "notches": n}], f"repeat_scroll_{direction}"
        if re.fullmatch(r"(?:滚到底部|滑到底部|到底部|拉到底)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+end")}], "scroll_bottom"
        if re.fullmatch(r"(?:滚到顶部|滑到顶部|回顶部|回到顶部|拉到顶)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+home")}], "scroll_top"

        # 2) Universal Window & Safe Edit Shortcuts
        if not _IS_MAC and re.fullmatch(r"(?:最大化|窗口最大化|全屏放大|把窗口放大)", clean):
            return [{"do": "hotkey", "keys": "win+up"}], "maximize"
        if not _IS_MAC and re.fullmatch(r"(?:回到桌面|返回桌面|显示桌面|回桌面)", clean):
            return [{"do": "hotkey", "keys": "win+d"}], "show_desktop"
        if re.fullmatch(r"(?:切换窗口|换个窗口|切到上一个窗口)", clean):
            return [{"do": "hotkey", "keys": _hk("alt+tab")}], "alt_tab"
        if re.fullmatch(r"(?:关闭当前窗口|关掉当前窗口|关闭这个窗口|关掉这个窗口)", clean):
            return [{"do": "hotkey", "keys": _hk("alt+f4")}], "close_window"
        if re.fullmatch(r"(?:复制|复制一下)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+c")}], "copy"
        if re.fullmatch(r"(?:粘贴|粘贴一下)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+v")}], "paste"
        if re.fullmatch(r"(?:全选|全部选中)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+a")}], "select_all"
        if re.fullmatch(r"(?:保存|保存一下|保存文件)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+s")}], "save"
        if re.fullmatch(r"(?:撤销|撤销一下|撤销上一步)", clean):
            return [{"do": "hotkey", "keys": _hk("ctrl+z")}], "undo"

        # 3) Browser-Only Deterministic Shortcuts (verified via active Win32 process!)
        if is_browser:
            if re.fullmatch(r"(?:刷新|刷新一下|刷新页面|重新加载)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+r")}], "browser_refresh"
            if re.fullmatch(r"(?:新建标签页|新标签页|新开标签页|开个新标签)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+t")}], "browser_new_tab"
            if re.fullmatch(r"(?:关闭标签页|关掉标签页|关掉这个标签|关闭当前标签)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+w")}], "browser_close_tab"
            if re.fullmatch(r"(?:下一个标签页|下一个标签|切到右边标签|右切标签)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+tab")}], "browser_next_tab"
            if re.fullmatch(r"(?:上一个标签页|上一个标签|切到左边标签|左切标签)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+shift+tab")}], "browser_prev_tab"
            if re.fullmatch(r"(?:后退|返回上一页|退回上一页)", clean):
                return [{"do": "hotkey", "keys": _hk("alt+left")}], "browser_back"
            if re.fullmatch(r"(?:前进|前进一页)", clean):
                return [{"do": "hotkey", "keys": _hk("alt+right")}], "browser_forward"
            if re.fullmatch(r"(?:放大页面|页面放大|网页放大)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+=")}], "browser_zoom_in"
            if re.fullmatch(r"(?:缩小页面|页面缩小|网页缩小)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+-")}], "browser_zoom_out"
            if re.fullmatch(r"(?:重置缩放|恢复默认大小|恢复缩放)", clean):
                return [{"do": "hotkey", "keys": _hk("ctrl+0")}], "browser_zoom_reset"
        return None

    def build_sse_events(self, *, fn_name: str, args_obj: dict[str, Any], mark_pending_done: bool = False) -> list[dict[str, Any]]:
        """Synthesize a spec-compliant OpenAI Responses SSE event sequence for SayHand."""
        resp_id = f"resp_fl_{uuid.uuid4().hex[:12]}"
        item_id = f"fc_fl_{uuid.uuid4().hex[:12]}"
        call_id = f"call_fl_{uuid.uuid4().hex[:12]}"
        args_json = json.dumps(args_obj, ensure_ascii=False, separators=(",", ":"))
        if mark_pending_done:
            self._pending_done_call_id = call_id
            self._pending_done_ts = time.monotonic()

        fc_item = {"id": item_id, "type": "function_call", "call_id": call_id, "name": fn_name, "arguments": args_json, "status": "completed"}
        return [
            {"type": "response.created", "response": {"id": resp_id, "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0, "item": {"id": item_id, "type": "function_call", "call_id": call_id, "name": fn_name, "arguments": "", "status": "in_progress"}},
            {"type": "response.function_call_arguments.delta", "item_id": item_id, "output_index": 0, "delta": args_json},
            {"type": "response.function_call_arguments.done", "item_id": item_id, "output_index": 0, "arguments": args_json},
            {"type": "response.output_item.done", "output_index": 0, "item": fc_item},
            {
                "type": "response.completed",
                "response": {
                    "id": resp_id,
                    "status": "completed",
                    "output": [fc_item],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                },
            },
        ]


# ---------------------------------------------------------------------------
# Feature #3: Per-App Scoped Lightweight Notes (`app_notes.json`)
# ---------------------------------------------------------------------------

class AppNotesStore:
    """Stores short per-app notes (`app_notes.json`) injected ONLY when that app holds focus."""

    MAX_NOTE_CHARS = 180

    def __init__(self, path: Path = APP_NOTES_PATH) -> None:
        self.path = path
        self._cache: tuple[float, dict[str, str]] = (-1.0, {})

    def load(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            mt = self.path.stat().st_mtime
            if mt == self._cache[0]:
                return dict(self._cache[1])
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                clean = {
                    str(k).strip().lower(): str(v).strip()[: self.MAX_NOTE_CHARS]
                    for k, v in raw.items()
                    if str(k).strip() and str(v).strip()
                }
                self._cache = (mt, clean)
                return dict(clean)
        except Exception:
            pass
        return {}

    def save(self, notes: dict[str, str]) -> dict[str, str]:
        clean = {
            str(k).strip().lower(): str(v).strip()[: self.MAX_NOTE_CHARS]
            for k, v in notes.items()
            if str(k).strip() and str(v).strip()
        }
        self.path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        self._cache = (self.path.stat().st_mtime, clean)
        return dict(clean)

    def match(self, fg_proc: str, fg_title: str) -> str:
        notes = self.load()
        if not notes:
            return ""
        proc_l = (fg_proc or "").strip().lower()
        stem_l = proc_l[:-4] if proc_l.endswith(".exe") else proc_l
        title_l = (fg_title or "").strip().lower()
        for key, note in notes.items():
            k = key.lower()
            if k == proc_l or (stem_l and k == stem_l) or (len(k) >= 2 and k in title_l):
                return f"[当前应用备忘({key})] {note}"
        return ""
