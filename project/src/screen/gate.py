"""Pure-Pillow screen change detection."""

from __future__ import annotations

from PIL import Image, ImageChops, ImageStat

THUMB = (160, 90)


def thumbnail(img: Image.Image) -> Image.Image:
    return img.convert("L").resize(THUMB, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    """Mean or localized change score (0..255). Catches small controls like sliders/toggles."""
    if a is None:
        return 255.0
    diff = ImageChops.difference(a, b)
    mean = float(ImageStat.Stat(diff).mean[0])
    hist = diff.histogram()
    sig_px = sum(hist[16:])
    local_score = (sig_px * 100.0 / max(1, diff.width * diff.height)) * 45.0 if sig_px >= 5 else 0.0
    return max(mean, local_score)


class ChangeGate:
    """Keep a frame when it differs enough from the last kept frame or after `heartbeat_s`."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.last_thumb: Image.Image | None = None
        self.last_kept_t: float | None = None

    def check(self, img: Image.Image, t: float) -> tuple[bool, bool, float]:
        """Return (keep, changed, score)."""
        th = thumbnail(img)
        score = diff_score(self.last_thumb, th)
        changed = score >= self.threshold
        heartbeat = self.last_kept_t is None or (t - self.last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self.last_thumb = th
            self.last_kept_t = t
        return keep, changed, score
