# -*- coding: utf-8 -*-
"""macOS 悬浮岛 HUD 与屏幕标注层（AppKit）。

包含：
  - 顶部居中的灵动岛式状态条（随时待命 / 正在听 / AI 执行 / 需确认），带 静音、急停 按钮
  - 全屏透明标注层（draw / label / reply 卡片），鼠标穿透
"""
from __future__ import annotations

import math
import time
from typing import Callable

import AppKit
import objc
from PyObjCTools import AppHelper

from voiceisle_mac_marks import MarksStore, Mark

NSColor = AppKit.NSColor
NSFont = AppKit.NSFont
NSAttributedString = AppKit.NSAttributedString
NSBezierPath = AppKit.NSBezierPath
NSMakeRect = AppKit.NSMakeRect
NSMakePoint = AppKit.NSMakePoint
NSMakeSize = AppKit.NSMakeSize
NSPoint = AppKit.NSPoint

_FONT_REG = NSFont.systemFontOfSize_(13)
_FONT_SMALL = NSFont.systemFontOfSize_weight_(11, 0.15)
_FONT_TITLE = NSFont.systemFontOfSize_weight_(14, 0.3)
_FONT_MONO = NSFont.monospacedSystemFontOfSize_weight_(12, 0.2)

# 回复卡片统一排布参数：全部居中对齐在顶部灵动岛正下方，小字号
REPLY_TOP = 70.0          # 灵动岛（y=10..58）下方留 12pt
REPLY_GAP = 5.0
REPLY_FONT_SIZE = 11.0
REPLY_MAX_TEXT_WIDTH = 360.0
REPLY_MAX_CARDS = 6       # 只显示最近 6 条，避免铺满屏幕

COLORS = {
    # 单色极简主题：灰白黑为基底，仅急停/错误保留一点暗红
    "blue": (0.86, 0.86, 0.86),
    "cyan": (0.92, 0.92, 0.92),
    "purple": (0.76, 0.76, 0.78),
    "green": (0.88, 0.88, 0.88),
    "yellow": (0.96, 0.96, 0.94),
    "orange": (0.68, 0.68, 0.68),
    "red": (0.84, 0.32, 0.34),
    "pink": (0.80, 0.80, 0.82),
}


def _c(rgb, a: float = 1.0):
    r, g, b = COLORS.get(rgb, rgb if isinstance(rgb, tuple) else COLORS["blue"])
    return NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, a)


def _text_size(text: str, font) -> tuple[float, float]:
    if not text:
        return 0.0, 0.0
    attr = NSAttributedString.alloc().initWithString_attributes_(text, {AppKit.NSFontAttributeName: font})
    s = attr.size()
    return float(s.width), float(s.height)


def _wrap(text: str, font, max_width: float) -> list[str]:
    """按宽度做简单换行（中文按字符，英文尽量按词）。"""
    lines: list[str] = []
    for raw in str(text).split("\n"):
        if not raw:
            lines.append("")
            continue
        cur = ""
        for ch in raw:
            w, _ = _text_size(cur + ch, font)
            if w > max_width and cur:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        lines.append(cur)
    return lines


def _draw_text(text: str, x: float, y: float, font, color, *, align: str = "left", max_width: float | None = None) -> float:
    """在 flipped 坐标系画文字，返回占用高度。"""
    lines = _wrap(text, font, max_width) if max_width else str(text).split("\n")
    line_h = float(_text_size("中Ag", font)[1]) + 2
    for line in lines:
        if not line:
            y += line_h
            continue
        attr = NSAttributedString.alloc().initWithString_attributes_(line, {AppKit.NSFontAttributeName: font, AppKit.NSForegroundColorAttributeName: color})
        w, _ = _text_size(line, font)
        px = x
        if align == "center":
            px = x - w / 2
        elif align == "right":
            px = x - w
        attr.drawAtPoint_(NSPoint(px, y))
        y += line_h
    return y


# ---------------------------------------------------------------- MarksView
class MarksView(AppKit.NSView):
    def initWithFrame_store_(self, frame, store):
        self = objc.super(MarksView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._store = store
        self._offset = (0.0, 0.0)
        self.setWantsLayer_(True)
        return self

    def isFlipped(self):
        return True

    def setDisplayOffset_(self, off):
        self._offset = (float(off[0]), float(off[1]))
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        AppKit.NSColor.clearColor().setFill()
        AppKit.NSRectFill(rect)
        store = self._store
        if store is None:
            return
        marks = store.snapshot()
        ox, oy = self._offset
        # 按 with 分组：label 卡片
        by_id = {m.id: m for m in marks}
        consumed: set[str] = set()

        for m in marks:
            if m.id in consumed:
                continue
            if m.kind == "draw":
                self._draw_draw(m, ox, oy)
            elif m.kind == "label":
                self._draw_label_card(m, by_id, marks, consumed, ox, oy)
        # 回复卡片最后统一绘制：不受模型给定坐标影响，固定在灵动岛下方居中排列
        self._draw_replies(marks)

    @objc.python_method
    def _draw_draw(self, m: Mark, ox: float, oy: float):
        d = m.data
        color = _c(d.get("color") or "cyan", 0.95)
        color.setStroke()
        width = float(d.get("width") or 3.0)
        kind = str(d.get("type") or "line").lower()
        pts = [(float(p[0]) - ox, float(p[1]) - oy) for p in (d.get("points") or [])]
        x, y = d.get("x"), d.get("y")
        tx, ty = d.get("to_x"), d.get("to_y")
        if pts:
            path = NSBezierPath.bezierPath()
            path.moveToPoint_(pts[0])
            for p in pts[1:]:
                path.lineToPoint_(p)
            path.setLineWidth_(width)
            path.setLineCapStyle_(1)
            path.stroke()
            if kind in ("arrow", "arrow_line"):
                self._arrow_head(pts[-2], pts[-1], color)
            return
        if x is None or y is None:
            return
        x, y = float(x) - ox, float(y) - oy
        if kind in ("line", "arrow", "arrow_line") and tx is not None and ty is not None:
            tx, ty = float(tx) - ox, float(ty) - oy
            path = NSBezierPath.bezierPath()
            path.moveToPoint_(NSPoint(x, y))
            path.lineToPoint_(NSPoint(tx, ty))
            path.setLineWidth_(width)
            path.stroke()
            if kind in ("arrow", "arrow_line"):
                self._arrow_head((x, y), (tx, ty), color)
        elif kind == "circle":
            if tx is not None and ty is not None:
                rx0, ry0, rx1, ry1 = sorted((x, float(tx) - ox)), sorted((y, float(ty) - oy))
                w, h = rx1 - rx0, ry1 - ry0
                path = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(rx0, ry0, w, h))
            else:
                r = 42.0
                path = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x - r, y - r, 2 * r, 2 * r))
            path.setLineWidth_(width)
            path.stroke()
        elif kind == "box":
            if tx is not None and ty is not None:
                rx0, rx1 = sorted((x, float(tx) - ox))
                ry0, ry1 = sorted((y, float(ty) - oy))
                rect = NSMakeRect(rx0, ry0, rx1 - rx0, ry1 - ry0)
            else:
                rect = NSMakeRect(x - 42, y - 42, 84, 84)
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 6, 6)
            path.setLineWidth_(width)
            path.stroke()
        else:
            # 未知类型默认画个小圈
            path = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(x - 20, y - 20, 40, 40))
            path.setLineWidth_(width)
            path.stroke()

    @objc.python_method
    def _arrow_head(self, p0, p1, color):
        (x0, y0), (x1, y1) = p0, p1
        ang = math.atan2(y1 - y0, x1 - x0)
        size = 12.0
        a1 = (x1 - size * math.cos(ang - 0.45), y1 - size * math.sin(ang - 0.45))
        a2 = (x1 - size * math.cos(ang + 0.45), y1 - size * math.sin(ang + 0.45))
        path = NSBezierPath.bezierPath()
        path.moveToPoint_(a1)
        path.lineToPoint_(NSPoint(x1, y1))
        path.lineToPoint_(a2)
        path.setLineWidth_(3.0)
        path.stroke()

    @objc.python_method
    def _draw_badge(self, text: str, x: float, y: float, color, font=None):
        font = font or _FONT_MONO
        w, h = _text_size(text, font)
        w += 12
        h += 4
        rect = NSMakeRect(x, y, w, h)
        _c("blue", 0.95).setFill()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 5, 5).fill()
        _draw_text(text, x + 6, y + 1, font, NSColor.whiteColor())
        return w, h

    @objc.python_method
    def _draw_label_card(self, m: Mark, by_id, marks, consumed: set[str], ox: float, oy: float):
        d = m.data
        x = float(d.get("x") or 100) - ox
        y = float(d.get("y") or 100) - oy
        size = float(d.get("size") or 14)
        font = NSFont.systemFontOfSize_weight_(size, 0.2)
        text_color = _c(d.get("color") or "cyan", 1.0)
        max_w = 360.0
        lines = _wrap(str(d.get("text") or ""), font, max_w)
        plate = str(d.get("plate") or "auto").lower()
        lh = float(_text_size("中Ag", font)[1]) + 2
        # 同组后续文本（with）
        extra: list[tuple[Mark, str]] = []
        with_id = d.get("with")
        if with_id:
            for om in marks:
                if str(om.data.get("with") or "") == str(with_id) and om.kind == "label":
                    extra.append((om, str(om.data.get("text") or "")))
                    consumed.add(om.id)
        all_lines = lines + [t for _, t in extra]
        total_w = max([_text_size(l, font)[0] for l in all_lines] + [60]) + 26
        total_h = lh * max(1, len(all_lines)) + 14
        if plate != "none":
            _c((0.085, 0.085, 0.09), 0.92).setFill()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y, total_w, total_h), 8, 8).fill()
        # 左侧色条
        text_color.setFill()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(x, y + 4, 3, max(4, total_h - 8)), 1.5, 1.5).fill()
        cy = y + 7
        _draw_text("\n".join(all_lines), x + 12, cy, font, NSColor.whiteColor())
        # 编号角标（挂在卡片左上角外侧）
        if m.id:
            self._draw_badge(m.id, x - 2, y - 16, text_color)

    @objc.python_method
    def _draw_replies(self, marks):
        """所有 reply 卡片：最新的排在最上面，居中对齐在灵动岛正下方，小字号。"""
        indexed = [(i, m) for i, m in enumerate(marks) if m.kind == "reply"]
        replies = [
            m for _, m in sorted(indexed, key=lambda p: (p[1].created, p[0]), reverse=True)
        ][:REPLY_MAX_CARDS]
        if not replies:
            return
        view_w = float(self.frame().size.width)
        view_h = float(self.frame().size.height)
        max_text_w = max(120.0, min(REPLY_MAX_TEXT_WIDTH, view_w - 80.0))
        # 先算统一卡片宽度，让所有回复框左右边缘对齐成同一列
        card_w = 120.0
        for m in replies:
            try:
                size = float(m.data.get("size")) if m.data.get("size") else REPLY_FONT_SIZE
            except Exception:
                size = REPLY_FONT_SIZE
            size = max(9.0, min(REPLY_FONT_SIZE, size))
            font = NSFont.systemFontOfSize_weight_(size, 0.12)
            text = str(m.data.get("text") or "").strip()
            lines = _wrap(text, font, max_text_w) if text else [""]
            needed = max([_text_size(line, font)[0] for line in lines] + [40]) + 20
            card_w = max(card_w, needed)
        card_w = min(card_w, max_text_w + 20)
        text_w = card_w - 20
        y = REPLY_TOP
        for m in replies:
            d = m.data
            try:
                size = float(d.get("size")) if d.get("size") else REPLY_FONT_SIZE
            except Exception:
                size = REPLY_FONT_SIZE
            size = max(9.0, min(REPLY_FONT_SIZE, size))
            font = NSFont.systemFontOfSize_weight_(size, 0.12)
            text = str(d.get("text") or "").strip()
            lines = _wrap(text, font, text_w) if text else [""]
            lh = float(_text_size("中Ag", font)[1]) + 2
            h = lh * max(1, len(lines)) + 12
            if y + h > view_h - 12:
                break
            x = (view_w - card_w) / 2
            rect = NSMakeRect(x, y, card_w, h)
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, 10, 10)
            _c((0.10, 0.10, 0.105), 0.95).setFill()
            path.fill()
            _c(d.get("color") or "purple", 0.35).setStroke()
            path.setLineWidth_(1.0)
            path.stroke()
            _draw_text("\n".join(lines), x + 10, y + 6, font, NSColor.whiteColor())
            y += h + REPLY_GAP


# ---------------------------------------------------------------- IslandView
class IslandView(AppKit.NSView):
    """顶部灵动岛。状态：idle / listening / thinking / acting / readonly / confirm / error"""

    def initWithFrame_(self, frame):
        self = objc.super(IslandView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._state = "idle"
        self._title = "声屿 · 随时待命"
        self._subtitle = ""
        self._muted = False
        self._confirm = False
        self._confirm_text = ""
        self._busy = False
        self._interject_armed = False
        self._on_mute: Callable | None = None
        self._on_stop: Callable | None = None
        self._on_confirm: Callable | None = None
        self._on_cancel: Callable | None = None
        self._on_open: Callable | None = None
        self._on_interject: Callable | None = None
        self._t0 = time.time()
        self._hover = None
        self.setWantsLayer_(True)
        self._tracking = None
        return self

    def isFlipped(self):
        return True

    def acceptsFirstMouse_(self, event):
        return True

    def updateTrackingAreas(self):
        if self._tracking is not None:
            self.removeTrackingArea_(self._tracking)
        opts = AppKit.NSTrackingMouseMoved | AppKit.NSTrackingActiveAlways | AppKit.NSTrackingInVisibleRect
        self._tracking = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(self.bounds(), opts, self, None)
        self.addTrackingArea_(self._tracking)
        objc.super(IslandView, self).updateTrackingAreas()

    def mouseMoved_(self, event):
        p = self.convertPoint_fromView_(event.locationInWindow(), None)
        h = self._hit(p)
        if h != self._hover:
            self._hover = h
            self.setNeedsDisplay_(True)

    def mouseExited_(self, event):
        self._hover = None
        self.setNeedsDisplay_(True)

    def setState_title_subtitle_(self, state, title, subtitle):
        self._state = state
        self._title = title
        self._subtitle = subtitle or ""
        self._confirm = False
        self.setNeedsDisplay_(True)

    def setConfirm_(self, text):
        self._confirm = True
        self._confirm_text = text
        self._title = "需要你确认"
        self._subtitle = text
        self.setNeedsDisplay_(True)

    def clearConfirm(self):
        self._confirm = False
        self.setNeedsDisplay_(True)

    def setMuted_(self, muted):
        self._muted = bool(muted)
        self.setNeedsDisplay_(True)

    def setBusy_(self, busy):
        self._busy = bool(busy)
        if not self._busy:
            self._interject_armed = False
        self.setNeedsDisplay_(True)

    def setInterjectArmed_(self, armed):
        self._interject_armed = bool(armed)
        self.setNeedsDisplay_(True)

    @objc.python_method
    def _buttonRects(self):
        w = float(self.frame().size.width)
        h = float(self.frame().size.height)
        if self._confirm:
            return {"confirm": NSMakeRect(w - 158, (h - 28) / 2, 70, 28), "cancel": NSMakeRect(w - 82, (h - 28) / 2, 70, 28)}
        rects = {"mute": NSMakeRect(w - 152, (h - 28) / 2, 66, 28), "stop": NSMakeRect(w - 80, (h - 28) / 2, 66, 28)}
        if self._busy:
            rects = {"interject": NSMakeRect(w - 218, (h - 28) / 2, 60, 28), **rects}
        return rects

    @objc.python_method
    def _hit(self, p):
        for name, r in self._buttonRects().items():
            if r.origin.x <= p.x <= r.origin.x + r.size.width and r.origin.y <= p.y <= r.origin.y + r.size.height:
                return name
        return None

    def mouseDown_(self, event):
        p = self.convertPoint_fromView_(event.locationInWindow(), None)
        hit = self._hit(p)
        if hit == "mute" and self._on_mute:
            self._on_mute()
        elif hit == "stop" and self._on_stop:
            self._on_stop()
        elif hit == "confirm" and self._on_confirm:
            self._on_confirm()
        elif hit == "cancel" and self._on_cancel:
            self._on_cancel()
        elif hit == "interject" and self._on_interject:
            self._on_interject()
        elif hit is None and self._on_open:
            self._on_open()

    def drawRect_(self, rect):
        w = float(self.frame().size.width)
        h = float(self.frame().size.height)
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(0.5, 0.5, w - 1, h - 1), h / 2, h / 2)
        _c((0.075, 0.075, 0.08), 0.96).setFill()
        path.fill()
        # 边框随状态变色
        border = {
            "idle": _c("blue", 0.25), "listening": _c("cyan", 0.9), "thinking": _c("cyan", 0.55),
            "acting": _c("cyan", 0.75), "readonly": _c("cyan", 0.35), "confirm": _c("yellow", 0.95), "error": _c("red", 0.9),
        }.get(self._state, _c("blue", 0.55))
        border.setStroke()
        path.setLineWidth_(1.5)
        path.stroke()
        # 左侧状态点
        dot = {
            "idle": _c("blue", 0.65), "listening": _c("cyan", 1.0), "thinking": _c("cyan", 0.9),
            "acting": _c("cyan", 0.95), "readonly": _c("cyan", 0.5), "confirm": _c("yellow", 1.0), "error": _c("red", 1.0),
        }.get(self._state, _c("blue", 0.9))
        pulse = 1.0
        if self._state in ("listening", "thinking", "acting"):
            pulse = 0.75 + 0.25 * math.sin((time.time() - self._t0) * 6.0)
        halo = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(14, h / 2 - 13, 26, 26))
        dot.colorWithAlphaComponent_(0.22).setFill()
        halo.fill()
        core = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(22, h / 2 - 5 * pulse - 1, 10 * pulse, 10 * pulse))
        dot.setFill()
        core.fill()
        # 标题与副标题
        tx = 50
        reserve = 168 if self._confirm else (240 if self._busy else 170)
        avail = max(60, w - tx - reserve - 8)
        if self._subtitle:
            _draw_text(self._title, tx, 7, _FONT_TITLE, NSColor.whiteColor(), max_width=avail)
            _draw_text(self._subtitle, tx, h - 20, _FONT_SMALL, _c((0.68, 0.68, 0.70), 1.0), max_width=avail)
        else:
            tw, th = _text_size(self._title, _FONT_TITLE)
            _draw_text(self._title, tx, (h - th) / 2 - 1, _FONT_TITLE, NSColor.whiteColor(), max_width=avail)
        # 右侧按钮
        rects = self._buttonRects()
        if self._confirm:
            labels = {"confirm": ("确认", "green"), "cancel": ("取消", "red")}
        else:
            labels = {"mute": ("已静音" if self._muted else "静音", "blue" if not self._muted else "yellow"), "stop": ("急停", "red")}
            if self._busy:
                labels["interject"] = ("取消" if self._interject_armed else "插话", "green" if self._interject_armed else "cyan")
        for name, r in rects.items():
            text, col = labels[name]
            btn = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(r, r.size.height / 2, r.size.height / 2)
            _c(col, 0.55 if name == self._hover else 0.32).setFill()
            btn.fill()
            _c(col, 0.9).setStroke()
            btn.setLineWidth_(1.0)
            btn.stroke()
            tw, th = _text_size(text, _FONT_SMALL)
            _draw_text(text, r.origin.x + (r.size.width - tw) / 2, r.origin.y + (r.size.height - th) / 2, _FONT_SMALL, NSColor.whiteColor())


class _IslandPanel(AppKit.NSPanel):
    def canBecomeKeyWindow(self):
        return False

    def canBecomeMainWindow(self):
        return False


class _MarksPanel(AppKit.NSPanel):
    def canBecomeKeyWindow(self):
        return False

    def canBecomeMainWindow(self):
        return False


class HUDController:
    """在主线程创建面板；所有公开方法线程安全（转到主线程执行）。"""

    _instance: "HUDController | None" = None

    @classmethod
    def shared(cls) -> "HUDController":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self) -> None:
        self.store = MarksStore()
        self._ready = False
        self._island_panel = None
        self._island_view = None
        self._marks_panel = None
        self._marks_view = None
        self._timer = None
        self._pending_state = ("idle", "声屿 · 随时待命", "")
        self._pending_confirm: str | None = None
        self._muted = False
        self.on_emergency: Callable | None = None
        self.on_mute: Callable | None = None
        self.on_confirm: Callable | None = None
        self.on_cancel: Callable | None = None
        self.on_open: Callable | None = None
        self.on_interject: Callable | None = None

    # ---------- lifecycle (main thread) ----------
    def start(self) -> None:
        AppHelper.callAfter(self._start_on_main)

    def _start_on_main(self) -> None:
        if self._ready:
            return
        screen = AppKit.NSScreen.screens()[0]
        f = screen.frame()
        self._marks_panel = _MarksPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            f, AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel, AppKit.NSBackingStoreBuffered, False
        )
        self._marks_panel.setOpaque_(False)
        self._marks_panel.setBackgroundColor_(NSColor.clearColor())
        self._marks_panel.setHasShadow_(False)
        self._marks_panel.setIgnoresMouseEvents_(True)
        self._marks_panel.setLevel_(AppKit.NSStatusWindowLevel + 1)
        self._marks_panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary | AppKit.NSWindowCollectionBehaviorStationary)
        self._marks_view = MarksView.alloc().initWithFrame_store_(self._marks_panel.contentView().bounds(), self.store)
        self._marks_panel.contentView().addSubview_(self._marks_view)
        self._marks_panel.orderFrontRegardless()

        iw, ih = 520.0, 48.0
        top_y = f.origin.y + f.size.height
        ir = AppKit.NSMakeRect(f.origin.x + (f.size.width - iw) / 2, top_y - ih - 10, iw, ih)
        self._island_panel = _IslandPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            ir, AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel, AppKit.NSBackingStoreBuffered, False
        )
        self._island_panel.setOpaque_(False)
        self._island_panel.setBackgroundColor_(NSColor.clearColor())
        self._island_panel.setHasShadow_(True)
        self._island_panel.setLevel_(AppKit.NSStatusWindowLevel + 2)
        self._island_panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary | AppKit.NSWindowCollectionBehaviorStationary)
        self._island_view = IslandView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, iw, ih))
        self._island_view._on_mute = self._handle_mute
        self._island_view._on_stop = self._handle_stop
        self._island_view._on_confirm = self._handle_confirm
        self._island_view._on_cancel = self._handle_cancel
        self._island_view._on_open = self._handle_open
        self._island_view._on_interject = self._handle_interject
        self._island_panel.contentView().addSubview_(self._island_view)
        self._island_panel.orderFrontRegardless()
        self._island_view.setState_title_subtitle_(*self._pending_state)
        self._island_view.setMuted_(self._muted)
        if self._pending_confirm:
            self._island_view.setConfirm_(self._pending_confirm)
        self._ready = True
        # 每 0.25 秒刷新一次标注层（过期清理 + 清理角标重绘）
        self._timer = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(0.25, self, "tick:", None, True)

    def stop(self) -> None:
        def _stop():
            if self._timer is not None:
                self._timer.invalidate()
                self._timer = None
            for p in (self._island_panel, self._marks_panel):
                if p is not None:
                    p.orderOut_(None)
            self._ready = False
            self._island_panel = None
            self._marks_panel = None
            self._island_view = None
            self._marks_view = None
        AppHelper.callAfter(_stop)

    def tick_(self, timer):
        if self._marks_view is not None:
            marks = self.store.snapshot()
            if marks:
                self._marks_view.setNeedsDisplay_(True)
            elif getattr(self, "_had_marks", False):
                self._marks_view.setNeedsDisplay_(True)
            self._had_marks = bool(marks)
        if self._island_view is not None and self._island_view._state in ("listening", "thinking", "acting"):
            self._island_view.setNeedsDisplay_(True)

    # ---------- callbacks ----------
    def _handle_mute(self):
        self._muted = not self._muted
        if self._island_view is not None:
            self._island_view.setMuted_(self._muted)
        if self.on_mute:
            try:
                self.on_mute(self._muted)
            except Exception:
                pass

    def _handle_stop(self):
        if self.on_emergency:
            try:
                self.on_emergency()
            except Exception:
                pass

    def _handle_confirm(self):
        if self._island_view is not None:
            self._island_view.clearConfirm()
        if self.on_confirm:
            try:
                self.on_confirm()
            except Exception:
                pass

    def _handle_cancel(self):
        if self._island_view is not None:
            self._island_view.clearConfirm()
        if self.on_cancel:
            try:
                self.on_cancel()
            except Exception:
                pass

    def _handle_open(self):
        if self.on_open:
            try:
                self.on_open()
            except Exception:
                pass

    def _handle_interject(self):
        if self.on_interject:
            try:
                self.on_interject()
            except Exception:
                pass

    # ---------- public, thread-safe ----------
    def set_state(self, state: str, title: str, subtitle: str = "") -> None:
        self._pending_state = (state, title, subtitle)
        def _apply():
            if self._island_view is not None:
                self._island_view.setState_title_subtitle_(state, title, subtitle)
        AppHelper.callAfter(_apply)

    def set_confirm(self, text: str) -> None:
        self._pending_confirm = text
        def _apply():
            if self._island_view is not None:
                self._island_view.setConfirm_(text)
        AppHelper.callAfter(_apply)

    def clear_confirm(self) -> None:
        self._pending_confirm = None

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        def _apply():
            if self._island_view is not None:
                self._island_view.setMuted_(muted)
        AppHelper.callAfter(_apply)

    def set_task_busy(self, busy: bool) -> None:
        def _apply():
            if self._island_view is not None:
                self._island_view.setBusy_(busy)
        AppHelper.callAfter(_apply)

    def set_interject_armed(self, armed: bool) -> None:
        def _apply():
            if self._island_view is not None:
                self._island_view.setInterjectArmed_(armed)
        AppHelper.callAfter(_apply)

    def refresh_marks(self) -> None:
        def _apply():
            if self._marks_view is not None:
                self._marks_view.setNeedsDisplay_(True)
        AppHelper.callAfter(_apply)

    def set_display(self, origin_x: float, origin_y: float) -> None:
        """当使用第二块屏幕时，把标注层移动到对应屏幕并设置坐标偏移。"""
        def _apply():
            if self._marks_panel is None:
                return
            screens = AppKit.NSScreen.screens()
            main_f = screens[0].frame()
            target = None
            for s in screens:
                sf = s.frame()
                sy = float(main_f.size.height) - float(sf.origin.y) - float(sf.size.height)
                if abs(float(sf.origin.x) - origin_x) < 2 and abs(sy - origin_y) < 2:
                    target = sf
                    break
            if target is None:
                return
            self._marks_panel.setFrame_display_(target, True)
            if self._marks_view is not None:
                self._marks_view.setFrame_(self._marks_panel.contentView().bounds())
                self._marks_view.setDisplayOffset_((origin_x, origin_y))
        AppHelper.callAfter(_apply)
