# -*- coding: utf-8 -*-
"""用 macOS Vision 在截图里找文字，换算成全局点坐标，供模型精确点击文字按钮。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
_PYLIBS = ROOT / ".pylibs"
if _PYLIBS.is_dir() and str(_PYLIBS) not in sys.path:
    sys.path.insert(0, str(_PYLIBS))

from voiceisle_mac_screen import ScreenFrame


def _vision_available() -> bool:
    try:
        import Vision  # noqa: F401
        return True
    except Exception:
        return False


def ocr_frame(frame: ScreenFrame) -> list[dict[str, Any]]:
    """识别整张画面上的一行行文字，返回 normalized 的 (x,y,w,h)（原点左下）。"""
    try:
        import Vision
        from Foundation import NSURL
    except Exception as exc:  # pragma: no cover - macOS only
        raise RuntimeError(f"未安装 Vision OCR（pip install pyobjc-framework-Vision）: {exc}") from exc

    fd, path = tempfile.mkstemp(prefix="moyu_ocr_", suffix=".png")
    os.close(fd)
    try:
        frame.full_image.save(path, format="PNG")
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
        request.setRecognitionLevel_(0)  # accurate
        request.setUsesLanguageCorrection_(True)
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
            NSURL.fileURLWithPath_(path), {}
        )
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError(f"Vision OCR 失败: {err}")
        out: list[dict[str, Any]] = []
        for obs in request.results() or []:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            cand = candidates[0]
            bb = obs.boundingBox()
            text = str(cand.string() or "").strip()
            if not text:
                continue
            out.append(
                {
                    "text": text,
                    "confidence": float(cand.confidence()),
                    "x": float(bb.origin.x),
                    "y": float(bb.origin.y),
                    "w": float(bb.size.width),
                    "h": float(bb.size.height),
                }
            )
        return out
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass


def find_text_in_frame(
    frame: ScreenFrame,
    query: str,
    *,
    occurrence: int = 1,
    exact: bool = True,
) -> dict[str, Any] | None:
    """在 frame 中查找文字，返回匹配到的中心全局点坐标。"""
    query = str(query or "").strip()
    if not query:
        return None
    obs = ocr_frame(frame)
    q = "".join(query.split()).lower()

    def norm(s: str) -> str:
        return "".join(str(s).split()).lower()

    exact_matches = [o for o in obs if norm(o["text"]) == q]
    contains_matches = [o for o in obs if q in norm(o["text"])]
    matches = exact_matches if (exact and exact_matches) else contains_matches
    if not matches:
        return None
    # 按屏幕阅读顺序（从上到下、同一行从左到右）排序
    matches.sort(key=lambda o: (round((1.0 - (o["y"] + o["h"])) / 0.025), o["x"]))
    try:
        idx = max(1, int(occurrence)) - 1
    except Exception:
        idx = 0
    if idx >= len(matches):
        idx = 0
    m = matches[idx]
    px = (m["x"] + m["w"] / 2.0) * frame.full_image.width
    py = (1.0 - (m["y"] + m["h"] / 2.0)) * frame.full_image.height
    d = frame.display
    gx = d.x + (px / max(1.0, float(frame.full_image.width))) * d.width
    gy = d.y + (py / max(1.0, float(frame.full_image.height))) * d.height
    return {
        "text": m["text"],
        "confidence": m["confidence"],
        "gx": gx,
        "gy": gy,
        "occurrence": idx + 1,
        "total": len(matches),
        "all": [o["text"] for o in matches[:8]],
    }


def snap_click_to_text(
    frame: ScreenFrame,
    mx: float,
    my: float,
    *,
    max_dist: float = 32.0,
    max_text_len: int = 12,
) -> dict[str, Any] | None:
    """模型点在按钮文字旁边时，把点击点吸到附近小段文字的几何中心。

    只在 OCR 识别到的小文字框离点击点很近时才吸附，用于修正视觉模型读坐标
    的几像素/十几像素偏差（按钮、菜单项上的文字）。返回 None 表示不吸附。
    """
    try:
        obs = ocr_frame(frame)
    except Exception:
        return None
    best: dict[str, Any] | None = None
    best_dist = 1e9
    W, H = float(frame.width), float(frame.height)
    fw, fh = float(frame.full_image.width), float(frame.full_image.height)
    for o in obs:
        text = str(o.get("text") or "").strip()
        if not text or len("".join(text.split())) > max_text_len:
            continue
        if float(o.get("confidence") or 0) < 0.25:
            continue
        x0 = o["x"] * W
        x1 = (o["x"] + o["w"]) * W
        y0 = (1.0 - (o["y"] + o["h"])) * H
        y1 = (1.0 - o["y"]) * H
        bw, bh = x1 - x0, y1 - y0
        # 只吸附小控件文字：太宽/太高的一行字不是按钮标签
        if bh < 5.0 or bh > H * 0.075 or bw > W * 0.30:
            continue
        dx = max(x0 - mx, 0.0, mx - x1)
        dy = max(y0 - my, 0.0, my - y1)
        dist = (dx * dx + dy * dy) ** 0.5
        if dist > max_dist:
            continue
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        # 已点中文字框也吸到中心，避免点到字边缘
        if dist < best_dist:
            best_dist = dist
            px = (o["x"] + o["w"] / 2.0) * fw
            py = (1.0 - (o["y"] + o["h"] / 2.0)) * fh
            d = frame.display
            gx = d.x + (px / max(1.0, fw)) * d.width
            gy = d.y + (py / max(1.0, fh)) * d.height
            best = {
                "mx": cx,
                "my": cy,
                "gx": gx,
                "gy": gy,
                "text": text,
                "dist": dist,
            }
    return best
