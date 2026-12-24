"""Vision Set-of-Marks screenshot annotation and on-demand JPEG encoding."""

from __future__ import annotations

import io
import time

from PIL import Image, ImageDraw, ImageFont

from ..core.logger import log_flow
from .uia import scan_uia_boxes


def encode_jpeg(img: Image.Image, quality: int = 35) -> bytes:
    """Encode a PIL image to JPEG bytes (called only when sending a vision request)."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def prepare_vision_frame(frame) -> tuple[bytes, str]:
    """Annotate frame with UIA Set-of-Marks boxes and return `(jpeg_bytes, elements_suffix)`."""
    sw = int(frame.display.width_pt) if frame.display else 2560
    sh = int(frame.display.height_pt) if frame.display else 1440
    t0 = time.monotonic()

    img = frame.image.convert("RGBA")
    w, h = img.size

    elements = scan_uia_boxes(sw, sh, w, h)
    table_lines: list[str] = []
    if elements:
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = ImageFont.load_default()
        for el in elements:
            idx = el["id"]
            bx, by, bw, bh = el["x"], el["y"], el["w"], el["h"]
            nx = min(999, round(el["cx"] * 1000 / max(1, w)))
            ny = min(999, round(el["cy"] * 1000 / max(1, h)))
            draw.rectangle([bx, by, bx + bw, by + bh], outline=(255, 114, 70, 150), width=1)
            tag = str(idx)
            tw = len(tag) * 6 + 6
            tx = max(0, min(w - tw - 1, bx))
            ty = max(0, by - 12 if by >= 14 else by)
            draw.rectangle([tx, ty, tx + tw, ty + 12], fill=(255, 98, 51, 220))
            draw.text((tx + 3, ty + 1), tag, fill=(255, 255, 255, 255), font=font)
            p_span = el.get("span", "")
            table_lines.append(f"#{idx} {el['type']} \"{el['name']}\" center=({nx}, {ny}){p_span}")
        composed = Image.alpha_composite(img, overlay).convert("RGB")
    else:
        composed = img.convert("RGB")

    ann_jpeg = encode_jpeg(composed, quality=35)
    log_flow("annotate", f"elems={len(table_lines)}", elapsed_ms=(time.monotonic() - t0) * 1000)
    suffix = ""
    if table_lines:
        suffix = (
            "\n\nDetected UI Elements (exact center coordinates on 0..1000 grid):\n"
            + "\n".join(table_lines)
        )
    return ann_jpeg, suffix
