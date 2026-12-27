# -*- coding: utf-8 -*-
"""屏幕标注数据模型（与 UI 解耦，便于单测）。坐标一律用全局点坐标（左上原点）。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

STAY_SECONDS = {"short": 5.0, "long": 40.0, "keep": None}


@dataclass
class Mark:
    id: str
    kind: str  # draw | label | reply
    created: float = field(default_factory=time.time)
    expire_at: float | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def alive(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.expire_at is None or now < self.expire_at


class MarksStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._marks: list[Mark] = []
        self._counter: dict[str, int] = {}

    def _next_id(self, prefix: str) -> str:
        n = self._counter.get(prefix, 0) + 1
        self._counter[prefix] = n
        return f"{prefix}{n}"

    def _prune(self) -> None:
        now = time.time()
        self._marks = [m for m in self._marks if m.alive(now)]

    def snapshot(self) -> list[Mark]:
        with self._lock:
            self._prune()
            return [
                Mark(
                    id=m.id, kind=m.kind, created=m.created, expire_at=m.expire_at,
                    data={k: (list(v) if isinstance(v, list) else v) for k, v in m.data.items()},
                )
                for m in self._marks
            ]

    def reserve_id(self, prefix: str) -> str:
        with self._lock:
            self._prune()
            return self._next_id(prefix)

    def add_draw(self, spec: dict[str, Any], *, mark_id: str | None = None) -> str:
        with self._lock:
            self._prune()
            mid = mark_id or self._next_id("d")
            # draw 默认保留到被擦除（"keep" 语义），也支持 stay
            stay = str(spec.get("stay") or "long").lower()
            secs = STAY_SECONDS.get(stay, STAY_SECONDS["long"])
            mark = Mark(
                id=mid,
                kind="draw",
                expire_at=None if secs is None else time.time() + secs,
                data={
                    "type": str(spec.get("type") or "line").lower(),
                    "x": spec.get("x"), "y": spec.get("y"),
                    "to_x": spec.get("to_x"), "to_y": spec.get("to_y"),
                    "points": spec.get("points") or [],
                    "color": spec.get("color"),
                    "width": spec.get("width"),
                },
            )
            self._marks = [m for m in self._marks if m.id != mid] + [mark]
            return mid

    def add_label(self, spec: dict[str, Any], *, mark_id: str | None = None) -> str:
        with self._lock:
            self._prune()
            mid = mark_id or self._next_id("m")
            stay = str(spec.get("stay") or "long").lower()
            secs = STAY_SECONDS.get(stay, STAY_SECONDS["long"])
            mark = Mark(
                id=mid,
                kind="label",
                expire_at=None if secs is None else time.time() + secs,
                data={
                    "x": spec.get("x"), "y": spec.get("y"),
                    "text": str(spec.get("text") or ""),
                    "plate": spec.get("plate"),
                    "color": spec.get("color"),
                    "size": spec.get("size"),
                    "with": spec.get("with"),
                    "box": spec.get("box"),
                },
            )
            self._marks = [m for m in self._marks if m.id != mid] + [mark]
            return mid

    def add_reply(self, spec: dict[str, Any], *, mark_id: str | None = None) -> str:
        with self._lock:
            self._prune()
            mid = mark_id or self._next_id("r")
            stay = str(spec.get("stay") or "long").lower()
            secs = STAY_SECONDS.get(stay, STAY_SECONDS["long"])
            mark = Mark(
                id=mid,
                kind="reply",
                expire_at=None if secs is None else time.time() + secs,
                data={
                    "text": str(spec.get("text") or ""),
                    "x": spec.get("x"), "y": spec.get("y"),
                    "finished": bool(spec.get("finished", False)),
                    "plate": spec.get("plate"), "color": spec.get("color"), "size": spec.get("size"),
                    "stay": stay,
                },
            )
            self._marks = [m for m in self._marks if m.id != mid] + [mark]
            return mid

    def edit_text(self, mark_id: str, line: str | None = None, text: str | None = None) -> bool:
        with self._lock:
            for m in self._marks:
                if m.id == mark_id and m.kind in ("label", "reply"):
                    if text is not None:
                        line = text
                    cur = str(m.data.get("text") or "")
                    lines = cur.split("\n")
                    try:
                        idx = int(line) if line not in (None, "") else 0
                    except Exception:
                        idx = 0
                    if 0 <= idx < len(lines):
                        lines[idx] = str(text or "")
                        m.data["text"] = "\n".join(lines)
                        return True
                    return False
            return False

    def move_mark(self, mark_id: str, x: float, y: float) -> bool:
        with self._lock:
            for m in self._marks:
                if m.id == mark_id:
                    m.data["x"] = x
                    m.data["y"] = y
                    if m.kind == "draw" and m.data.get("points"):
                        dx = x - float(m.data.get("x") or 0)
                        dy = y - float(m.data.get("y") or 0)
                        m.data["points"] = [[float(px) + dx, float(py) + dy] for px, py in m.data["points"]]
                    return True
            return False

    def restyle(self, mark_id: str, *, size: Any = None, color: Any = None, plate: Any = None, width: Any = None) -> bool:
        with self._lock:
            for m in self._marks:
                if m.id == mark_id:
                    if size is not None:
                        m.data["size"] = size
                    if color is not None:
                        m.data["color"] = color
                    if plate is not None:
                        m.data["plate"] = plate
                    if width is not None:
                        m.data["width"] = width
                    return True
            return False

    def erase(self, target: str | None) -> int:
        with self._lock:
            self._prune()
            if target in (None, "", "all"):
                n = len(self._marks)
                self._marks = []
                return n
            target = str(target)
            before = len(self._marks)
            self._marks = [m for m in self._marks if m.id != target and str(m.data.get("with") or "") != target]
            return before - len(self._marks)

    def clear(self) -> None:
        with self._lock:
            self._marks = []
