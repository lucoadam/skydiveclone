"""Point-aligned desktop capture and shared image encoding."""

from __future__ import annotations

import base64
import io
import time
from dataclasses import dataclass

import mss
from PIL import Image

try:
    import AppKit
except Exception:  # pragma: no cover
    AppKit = None


def logical_screen_size() -> tuple[int, int]:
    """Return the primary display size in points (the unit CGEvent uses)."""
    if AppKit is not None:
        screens = AppKit.NSScreen.screens()
        if screens:
            frame = screens[0].frame()
            return int(round(frame.size.width)), int(round(frame.size.height))
    raise RuntimeError("Could not determine the main display size (AppKit unavailable).")


def split_data_url(data_url: str) -> tuple[str, str]:
    """Split a ``data:<mime>;base64,<payload>`` URL into (mime_type, base64_payload)."""
    header, sep, payload = data_url.partition(",")
    if not sep:
        return "image/jpeg", data_url
    mime = "image/jpeg"
    if header.startswith("data:"):
        mime = header[5:].split(";", 1)[0] or "image/jpeg"
    return mime, payload


@dataclass
class Screenshot:
    image_url: str
    width: int
    height: int
    captured_at: float
    context: str = ""


class ImageCapture:
    """Shared encoding for desktop, browser and window captures."""

    def __init__(self, image_format: str = "jpeg", jpeg_quality: int = 85) -> None:
        self.image_format = "png" if image_format.lower() == "png" else "jpeg"
        self.jpeg_quality = jpeg_quality

    def grab(self, mode: str = "native") -> Image.Image:
        raise NotImplementedError

    def screenshot(self, mode: str = "native") -> Screenshot:
        """Capture and encode as a data URL (JPEG by default, PNG optional)."""
        return self.encode(self.grab(mode))

    def encode(self, img: Image.Image) -> Screenshot:
        """Encode an accepted frame without capturing the target again."""
        buf = io.BytesIO()
        if self.image_format == "png":
            img.save(buf, format="PNG", compress_level=1)
            mime = "image/png"
        else:
            img.save(buf, format="JPEG", quality=self.jpeg_quality, subsampling=0)
            mime = "image/jpeg"
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return Screenshot(
            image_url=f"data:{mime};base64,{b64}",
            width=img.width,
            height=img.height,
            captured_at=time.monotonic(),
        )

    def save(self, path: str, mode: str = "native") -> None:
        self.grab(mode).save(path)


class ScreenCapture(ImageCapture):
    """Compose each display independently, normalizing mixed Retina scales."""

    def __init__(self, image_format="jpeg", jpeg_quality=85, display="primary"):
        from displays import Layout

        super().__init__(image_format, jpeg_quality)
        self.layout = Layout(display)
        self.native_width = self.point_width = self.layout.width
        self.native_height = self.point_height = self.layout.height
        self.scale_x = self.scale_y = 1.0
        self._sct = None

    def grab(self, mode="native"):
        self.layout.check()
        if self._sct is None:
            self._sct = mss.MSS()
        canvas = None
        for d in self.layout.displays:
            raw = self._sct.grab(dict(left=d.x, top=d.y, width=d.width, height=d.height))
            image = Image.frombytes("RGB", (raw.width, raw.height), raw.bgra, "raw", "BGRX")
            if image.size != (d.width, d.height):
                image = image.resize((d.width, d.height), Image.Resampling.LANCZOS)
            if len(self.layout.displays) == 1:
                return image
            if canvas is None:
                canvas = Image.new("RGB", (self.point_width, self.point_height))
            canvas.paste(image, (d.x - self.layout.x, d.y - self.layout.y))
        return canvas

    def close(self):
        if self._sct is not None:
            self._sct.close()
