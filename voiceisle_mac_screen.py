# -*- coding: utf-8 -*-
"""macOS 截屏、显示器枚举与坐标换算。

坐标体系说明：
  - 模型看到的是截屏图片上的像素坐标 (mx, my)，原点在左上角。
  - macOS CGEvent 使用的全局坐标是“点”（points），原点在主屏左上角，向右/向下为正。
  - 换算：global = display.origin + (model_px / model_disp_size) * display.size_pts
"""
from __future__ import annotations

import base64
import io
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment]


@dataclass
class DisplayInfo:
    index: int
    x: float  # 全局点坐标（左上角原点）
    y: float
    width: float  # 点数（逻辑尺寸）
    height: float
    scale: float  # Retina 倍率
    name: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"index": self.index, "x": self.x, "y": self.y, "width": self.width, "height": self.height, "scale": self.scale, "name": self.name}


def list_displays() -> list[DisplayInfo]:
    try:
        from AppKit import NSScreen

        screens = list(NSScreen.screens() or [])
        if not screens:
            return []
        main_frame = screens[0].frame()
        main_h = float(main_frame.size.height)
        out: list[DisplayInfo] = []
        for i, s in enumerate(screens):
            f = s.frame()
            # AppKit 坐标原点在左下；CG 全局坐标原点在主屏左上
            x = float(f.origin.x)
            y = main_h - float(f.origin.y) - float(f.size.height)
            try:
                name = str(s.localizedName() or "")
            except Exception:
                name = ""
            out.append(
                DisplayInfo(
                    index=i,
                    x=x,
                    y=y,
                    width=float(f.size.width),
                    height=float(f.size.height),
                    scale=float(s.backingScaleFactor()),
                    name=name,
                )
            )
        return out
    except Exception:
        return []


@dataclass
class ScreenFrame:
    image: Image.Image  # 缩放后发给模型的图（RGB）
    full_image: Image.Image  # 原始分辨率图
    width: int  # 发给模型的像素宽
    height: int
    display: DisplayInfo
    ts: float = field(default_factory=time.time)

    def to_global_points(self, mx: float, my: float) -> tuple[float, float]:
        d = self.display
        gx = d.x + (float(mx) / max(1.0, self.width)) * d.width
        gy = d.y + (float(my) / max(1.0, self.height)) * d.height
        return gx, gy

    def crop_zoom(self, x: float, y: float, to_x: float, to_y: float) -> Image.Image | None:
        """按模型坐标系裁出一块并放大（用于 look_closer）。"""
        x0, x1 = sorted((float(x), float(to_x)))
        y0, y1 = sorted((float(y), float(to_y)))
        x0 = max(0.0, min(float(self.width), x0))
        x1 = max(0.0, min(float(self.width), x1))
        y0 = max(0.0, min(float(self.height), y0))
        y1 = max(0.0, min(float(self.height), y1))
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        sx = self.full_image.width / max(1.0, self.width)
        sy = self.full_image.height / max(1.0, self.height)
        box = (int(x0 * sx), int(y0 * sy), int(x1 * sx), int(y1 * sy))
        crop = self.full_image.crop(box)
        # 放大小块便于读字，但限制最大边
        max_side = 1400
        if max(crop.size) > max_side:
            ratio = max_side / max(crop.size)
            crop = crop.resize((max(1, int(crop.width * ratio)), max(1, int(crop.height * ratio))))
        elif max(crop.size) < 520:
            ratio = 520 / max(1, max(crop.size))
            crop = crop.resize((max(1, int(crop.width * ratio)), max(1, int(crop.height * ratio))))
        return crop

    def data_url(self, fmt: str = "JPEG", quality: int = 82) -> str:
        return pil_to_data_url(self.image, fmt=fmt, quality=quality)


def pil_to_data_url(img: Image.Image, *, fmt: str = "JPEG", quality: int = 82) -> str:
    buf = io.BytesIO()
    if fmt.upper() == "JPEG":
        img.convert("RGB").save(buf, format="JPEG", quality=quality)
        mime = "image/jpeg"
    else:
        img.save(buf, format="PNG")
        mime = "image/png"
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def capture_display(display_index: int = 0, *, max_width: int = 1638, timeout: float = 10.0) -> ScreenFrame:
    displays = list_displays()
    if not displays:
        raise RuntimeError("没有检测到屏幕")
    d = displays[display_index % len(displays)]
    fd, path = tempfile.mkstemp(prefix="voiceisle_shot_", suffix=".png")
    os.close(fd)
    rect = f"{int(round(d.x))},{int(round(d.y))},{int(round(d.width))},{int(round(d.height))}"
    try:
        r = subprocess.run(
            ["screencapture", "-x", "-t", "png", "-R", rect, path],
            capture_output=True, text=True, timeout=timeout,
        )
        if r.returncode != 0 or not os.path.getsize(path):
            raise RuntimeError(f"screencapture 失败: {r.stderr.strip() or r.returncode}")
        full = Image.open(path).convert("RGB")
    finally:
        try:
            os.unlink(path)
        except Exception:
            pass
    img = full
    if img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, max(1, int(round(img.height * ratio)))), Image.LANCZOS)
    return ScreenFrame(image=img, full_image=full, width=img.width, height=img.height, display=d)


def image_diff(a: Image.Image, b: Image.Image) -> float:
    """粗略画面差异（0~1），用于判断屏幕是否仍在变化。"""
    try:
        sa = a.convert("L").resize((96, 60))
        sb = b.convert("L").resize((96, 60))
        if np is not None:
            arr_a = np.asarray(sa, dtype=np.float32)
            arr_b = np.asarray(sb, dtype=np.float32)
            return float(np.mean(np.abs(arr_a - arr_b)) / 255.0)
        from PIL import ImageChops
        diff = ImageChops.difference(sa, sb)
        hist = diff.histogram()
        total = sum(hist) or 1
        return float(sum(i * c for i, c in enumerate(hist)) / total / 255.0)
    except Exception:
        return 1.0


def wait_screen_settle(
    prev: ScreenFrame | None,
    display_index: int = 0,
    *,
    first_delay: float = 0.30,
    poll: float = 0.30,
    max_wait: float = 2.5,
    settle_threshold: float = 0.004,
    changed_threshold: float = 0.008,
) -> ScreenFrame:
    """等画面稳定：先等一小会儿，然后在 max_wait 内等到连续两帧差异很小。

    返回最新一帧。若画面自 prev 起有明显变化且已稳定，也会提前返回。
    """
    deadline = time.time() + max_wait
    time.sleep(first_delay)
    last = capture_display(display_index)
    stable_count = 0
    while time.time() < deadline:
        time.sleep(poll)
        cur = capture_display(display_index)
        d = image_diff(last.image, cur.image)
        last = cur
        if d < settle_threshold:
            stable_count += 1
            if stable_count >= 2:
                break
        else:
            stable_count = 0
    return last
