"""Apple Vision OCR on macOS, returning point-coordinate screen labels."""

from __future__ import annotations

import os
import tempfile

from labels import MAX_LABEL_LENGTH, MAX_TARGETS, Target

MIN_CONFIDENCE = 0.28
MIN_TEXT_HEIGHT = 0.006


class OCRUnavailable(RuntimeError):
    """Apple Vision is not importable or the recognition request failed."""


def recognize(image, width: float, height: float) -> list[Target]:
    """Run fast Vision text recognition on a PIL image.

    ``width``/``height`` are the display bounds in points. Vision returns
    normalized rectangles with a bottom-left origin; they are converted to
    top-left point coordinates for the local cursor/overlay backend.
    """
    try:
        import AppKit
        import Vision
    except Exception as exc:  # pragma: no cover - dependency/OS guard
        raise OCRUnavailable(
            "Apple Vision OCR needs pyobjc-framework-Vision. Install it with: "
            ".venv/bin/pip install pyobjc-framework-Vision"
        ) from exc

    fd, path = tempfile.mkstemp(prefix="skydive-ocr-", suffix=".png")
    os.close(fd)
    try:
        image.save(path, format="PNG")
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelFast)
        request.setUsesLanguageCorrection_(False)
        request.setMinimumTextHeight_(MIN_TEXT_HEIGHT)
        handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
            AppKit.NSURL.fileURLWithPath_(path), None
        )
        ok, err = handler.performRequests_error_([request], None)
        if not ok:
            raise OCRUnavailable(f"Apple Vision OCR failed: {err}")
        targets: list[Target] = []
        for item in request.results() or []:
            candidates = item.topCandidates_(1)
            if not candidates:
                continue
            candidate = candidates[0]
            if float(candidate.confidence()) < MIN_CONFIDENCE:
                continue
            label = str(candidate.string()).strip()
            if not label:
                continue
            box = item.boundingBox()
            bx, by = float(box.origin.x), float(box.origin.y)
            bw, bh = float(box.size.width), float(box.size.height)
            targets.append(
                Target(
                    id=len(targets) + 1,
                    label=label[:MAX_LABEL_LENGTH],
                    x=bx * width,
                    y=(1.0 - (by + bh)) * height,
                    width=bw * width,
                    height=bh * height,
                )
            )
            if len(targets) >= MAX_TARGETS:
                break
        return targets
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

