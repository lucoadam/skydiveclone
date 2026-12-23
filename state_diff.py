"""Lightweight perceptual screen / UI state diffs for action reflection."""

from __future__ import annotations

import base64
import io

from PIL import Image

FRAME_SIZE = (32, 32)


def fingerprint_data_url(data_url: str) -> bytes | None:
    """Fingerprint an encoded observation without keeping decoded pixels."""
    if not data_url or "," not in data_url:
        return None
    try:
        payload = data_url.split(",", 1)[1]
        image = Image.open(io.BytesIO(base64.b64decode(payload)))
        return image_fingerprint(image)
    except Exception:
        return None


def image_fingerprint(image) -> bytes | None:
    """Small grayscale perceptual signature; never stored on disk."""
    if image is None:
        return None
    try:
        thumb = image.convert("L").resize(FRAME_SIZE, Image.Resampling.BILINEAR)
        return bytes(thumb.tobytes())
    except Exception:
        return None


def compare_images(before: bytes | None, after: bytes | None, threshold: float = 2.2):
    """Return (changed|None, short summary)."""
    if not before or not after or len(before) != len(after):
        return None, "screen state unavailable"
    total = sum(abs(a - b) for a, b in zip(before, after))
    score = total / len(before)
    changed = score >= threshold
    if changed:
        return True, f"screen changed (pixel delta {score:.1f})"
    return False, f"screen unchanged (pixel delta {score:.1f})"


def controls_snapshot(controls) -> tuple:
    """Stable semantic UI signature from controls, independent of pixels."""
    rows = []
    for control in controls or ():
        try:
            rows.append((str(control.role), str(control.name), tuple(control.rect), str(control.state)))
        except Exception:
            continue
    return tuple(sorted(rows))


def compare_controls(before: tuple | None, after: tuple | None):
    if before is None or after is None:
        return None, "UI state unavailable"
    if before == after:
        return False, "UI controls unchanged"
    added = len(set(after) - set(before))
    removed = len(set(before) - set(after))
    return True, f"UI controls changed (+{added} -{removed})"


def describe_delta(before, after) -> dict:
    """Combine pixel and UI comparisons into a JSON-friendly result."""
    changed_values = [value for value in (before, after) if value is not None]
    changed = any(changed_values)
    parts = [summary for _, summary in (before or (), after or ()) if summary]
    return {"changed": changed, "summary": "; ".join(parts) or "state unavailable"}
