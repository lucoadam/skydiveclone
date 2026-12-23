#!/usr/bin/env python3
"""Generate Skydive.icns without committing binary image assets."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def make_icon(output: Path) -> None:
    size = 1024
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (48, 48, size - 48, size - 48),
        radius=220,
        fill=(13, 20, 36, 255),
        outline=(255, 148, 42, 255),
        width=28,
    )
    # Orange orbital arc + dark center mark, distinct at small sizes.
    draw.arc((190, 190, 834, 834), start=205, end=515, fill=(255, 148, 42, 255), width=72)
    draw.ellipse((398, 398, 626, 626), fill=(255, 148, 42, 255))
    draw.ellipse((458, 458, 566, 566), fill=(13, 20, 36, 255))
    font = None
    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        if Path(candidate).is_file():
            try:
                font = ImageFont.truetype(candidate, 230)
                break
            except Exception:
                pass
    if font is not None:
        draw.text((512, 512), "S", fill=(250, 250, 252, 255), font=font, anchor="mm")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temp:
        iconset = Path(temp) / "Skydive.iconset"
        iconset.mkdir()
        for base in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                pixel = base * scale
                name = f"icon_{base}x{base}" + ("@2x" if scale == 2 else "") + ".png"
                resized = image.resize((pixel, pixel), Image.Resampling.LANCZOS)
                resized.save(iconset / name, format="PNG")
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(output)],
            check=True,
        )


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("Skydive.icns")
    make_icon(target)
    print(target)
