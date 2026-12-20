"""Auto-annotate bug screenshots with Pillow and build redacted Bug Report manifests."""
from __future__ import annotations

import hashlib
import os
import shutil
import time
from typing import Iterable

from worker.guards import redact_secrets


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def annotate_bug_screenshot(
    raw_png_path: str,
    out_dir: str,
    bug_id: str,
    label: str,
    bbox: tuple[int, int, int, int] | None = None,
    tap_xy: tuple[int, int] | None = None,
    exception_text: str = "",
    profile: str = "iphone15",
    uat_mode: str = "simulated-linux",
    extra_secrets: Iterable[str] = (),
) -> dict:
    """Save `raw.png` + Pillow-annotated `annotated.png` and return structured report metadata."""
    from PIL import Image, ImageDraw

    os.makedirs(out_dir, exist_ok=True)
    safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in bug_id) or "bug"
    raw_out = os.path.join(out_dir, f"{safe_id}_raw.png")
    ann_out = os.path.join(out_dir, f"{safe_id}_annotated.png")

    shutil.copyfile(raw_png_path, raw_out)
    im = Image.open(raw_out).convert("RGBA")
    w, h = im.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    red = (229, 72, 77, 255)
    red_fill = (229, 72, 77, 45)
    white = (255, 255, 255, 255)

    if bbox and len(bbox) == 4:
        x1, y1, x2, y2 = [int(v) for v in bbox]
        draw.rectangle([x1, y1, x2, y2], fill=red_fill, outline=red, width=4)
        bx, by = max(4, x2 - 14), max(4, y1 - 14)
        draw.ellipse([bx, by, bx + 26, by + 26], fill=red)
        draw.text((bx + 9, by + 6), "1", fill=white)
    elif tap_xy and len(tap_xy) == 2:
        cx, cy = int(tap_xy[0]), int(tap_xy[1])
        r = 18
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=red_fill, outline=red, width=4)
        draw.line([cx - 26, cy, cx + 26, cy], fill=red, width=2)
        draw.line([cx, cy - 26, cx, cy + 26], fill=red, width=2)
        draw.ellipse([cx + 12, max(4, cy - 24), cx + 36, max(28, cy)], fill=red)
        draw.text((cx + 20, max(10, cy - 18)), "1", fill=white)

    bar_h = min(56, max(40, h // 10))
    draw.rectangle([0, h - bar_h, w, h], fill=(18, 20, 26, 220))
    draw.line([0, h - bar_h, w, h - bar_h], fill=red, width=3)
    safe_label = redact_secrets(label, extra_secrets)[:90]
    draw.text((12, h - bar_h + 8), f"[1] {safe_label}", fill=(255, 180, 180, 255))
    draw.text((12, h - bar_h + 26), f"profile={profile} | {uat_mode}", fill=(210, 215, 225, 255))

    composed = Image.alpha_composite(im, overlay).convert("RGB")
    composed.save(ann_out, "PNG")

    now = int(time.time())
    clean_exc = redact_secrets(exception_text, extra_secrets)
    return {
        "bug_id": safe_id,
        "label": safe_label,
        "profile": profile,
        "uat_mode": uat_mode,
        "exception": clean_exc,
        "artifacts": [
            {
                "kind": "bug_raw",
                "path": raw_out,
                "mime": "image/png",
                "sha256": _sha256(raw_out),
                "profile": profile,
                "uat_mode": uat_mode,
                "width": w,
                "height": h,
                "created_at": now,
            },
            {
                "kind": "bug_annotated",
                "path": ann_out,
                "mime": "image/png",
                "sha256": _sha256(ann_out),
                "profile": profile,
                "uat_mode": uat_mode,
                "width": w,
                "height": h,
                "created_at": now,
            },
        ],
    }
