"""Lightweight screenshot compression and Set-of-Mark (SoM) visual overlay."""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .models import UIElement


def _default_snap_path(prefix: str = "iap-snap", suffix: str = ".jpg") -> str:
    snap_dir = Path(tempfile.gettempdir()) / "ios-autopilot-snaps"
    snap_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time() * 1000)
    return str(snap_dir / f"{prefix}-{ts}{suffix}")


def _load_font(size: int = 18) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    candidates = (
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial.ttf",
    )
    for font_path in candidates:
        if os.path.exists(font_path):
            try:
                return ImageFont.truetype(font_path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def compress_screenshot(
    src_path: str,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 72,
) -> dict[str, Any]:
    """Resize and convert a raw PNG/JPEG screenshot into a lightweight JPEG."""
    dest = out_path or _default_snap_path("iap-snap", ".jpg")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)

    with Image.open(src_path) as img:
        rgb = img.convert("RGB")
        orig_w, orig_h = rgb.size
        if max_width > 0 and orig_w > max_width:
            ratio = max_width / float(orig_w)
            new_size = (max_width, max(1, int(round(orig_h * ratio))))
            rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
        rgb.save(dest, format="JPEG", quality=quality, optimize=True)
        final_w, final_h = rgb.size

    return {
        "path": os.path.abspath(dest),
        "width": final_w,
        "height": final_h,
        "original_width": orig_w,
        "original_height": orig_h,
        "bytes": os.path.getsize(dest),
    }


def annotate_som(
    image_path: str,
    elements: list[UIElement],
    screen_width: int,
    screen_height: int,
    out_path: str | None = None,
    max_width: int = 1080,
    quality: int = 75,
) -> dict[str, Any]:
    """Draw numbered `#N` Set-of-Mark boxes onto a screenshot.

    Properly scales iOS logical point coordinates (e.g. 393x852) to the
    resized pixel dimensions of the output JPEG.
    """
    dest = out_path or _default_snap_path("iap-som", ".jpg")
    Path(dest).parent.mkdir(parents=True, exist_ok=True)

    with Image.open(image_path) as raw:
        rgb = raw.convert("RGB")
        orig_w, orig_h = rgb.size
        if max_width > 0 and orig_w > max_width:
            ratio = max_width / float(orig_w)
            rgb = rgb.resize((max_width, max(1, int(round(orig_h * ratio)))), Image.Resampling.LANCZOS)

        img_w, img_h = rgb.size
        sw = screen_width if screen_width > 0 else img_w
        sh = screen_height if screen_height > 0 else img_h
        scale_x = img_w / float(sw)
        scale_y = img_h / float(sh)

        draw = ImageDraw.Draw(rgb)
        font = _load_font(size=max(14, int(img_w * 0.022)))
        palette = ("#E53935", "#1E88E5", "#43A047", "#FB8C00", "#8E24AA", "#00897B")
        legend: list[dict[str, Any]] = []

        for el in elements:
            if not el.bounds:
                continue
            color = palette[(el.index - 1) % len(palette)]
            x1 = max(0, int(round(el.bounds.x * scale_x)))
            y1 = max(0, int(round(el.bounds.y * scale_y)))
            x2 = min(img_w - 1, int(round(el.bounds.right * scale_x)))
            y2 = min(img_h - 1, int(round(el.bounds.bottom * scale_y)))
            if x2 <= x1 or y2 <= y1:
                continue

            draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
            tag = f"#{el.index}"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            pad = 3
            bx1 = x1
            by1 = max(0, y1 - th - pad * 2)
            bx2 = min(img_w - 1, bx1 + tw + pad * 2)
            by2 = min(img_h - 1, by1 + th + pad * 2)
            draw.rectangle([bx1, by1, bx2, by2], fill=color)
            draw.text((bx1 + pad, by1 + pad), tag, fill="#FFFFFF", font=font)

            legend.append(
                {
                    "index": el.index,
                    "role": el.role,
                    "label": el.display_label(),
                    "center_pt": list(el.bounds.center),
                }
            )

        rgb.save(dest, format="JPEG", quality=quality, optimize=True)

    return {
        "path": os.path.abspath(dest),
        "width": img_w,
        "height": img_h,
        "bytes": os.path.getsize(dest),
        "marks": len(legend),
        "legend": legend,
    }
