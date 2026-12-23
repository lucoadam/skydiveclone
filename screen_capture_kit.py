"""Native macOS ScreenCaptureKit frame source for the WebRTC H.264 pipeline.

ScreenCaptureKit delivers BGRA IOSurface-backed frames at a fixed
MinimumFrameInterval (60 fps by default). A dedicated NSRunLoop thread owns the
SCStream, keeps only the latest frame and exposes ``read_bgra`` to the asyncio
video track. Falls back to the mss/Pillow capture path if SCK is unavailable
when backend="auto".
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from errors import DirectError

BGRA_PIXEL_FORMAT = 0x42475241  # kCVPixelFormatType_32BGRA ('BGRA')


@dataclass
class BGRAFrame:
    seq: int
    width: int
    height: int
    data: bytes
    captured_mono: float
    captured_wall: float


class ScreenCaptureKitCapture:
    """Owns one SCStream and serves full-display BGRA frames to the tracker."""

    def __init__(
        self,
        width: int,
        height: int,
        *,
        fps: float = 60.0,
        display_id: int | None = None,
        shows_cursor: bool = False,
        queue_depth: int = 6,
    ) -> None:
        self.point_width = int(width)
        self.point_height = int(height)
        self.fps = max(1.0, min(60.0, float(fps or 60.0)))
        self.display_id = int(display_id) if display_id is not None else None
        self.shows_cursor = bool(shows_cursor)
        self.queue_depth = max(2, int(queue_depth or 6))
        self.layout = None
        self.frames = 0
        self.errors = 0
        self._cond = threading.Condition()
        self._latest: BGRAFrame | None = None
        self._seq = 0
        self._started = threading.Event()
        self._stop = threading.Event()
        self._error: Exception | None = None
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 6.0) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="skydive-screencapturekit", daemon=True
        )
        self._thread.start()
        if not self._started.wait(timeout):
            self.close()
            raise DirectError("ScreenCaptureKit capture did not start in time.")
        if self._error is not None:
            error, self._error = self._error, None
            self.close()
            raise DirectError(f"ScreenCaptureKit capture failed: {error}") from error

    def _fail(self, error: Exception) -> None:
        self._error = error
        self._started.set()

    def _publish(self, sample) -> None:
        try:
            import CoreMedia
            import Quartz

            image_buffer = CoreMedia.CMSampleBufferGetImageBuffer(sample)
            if image_buffer is None:
                return
            Quartz.CVPixelBufferLockBaseAddress(image_buffer, 1)  # read-only
            try:
                width = int(Quartz.CVPixelBufferGetWidth(image_buffer))
                height = int(Quartz.CVPixelBufferGetHeight(image_buffer))
                row = int(Quartz.CVPixelBufferGetBytesPerRow(image_buffer))
                base = Quartz.CVPixelBufferGetBaseAddress(image_buffer)
                if base is None or width <= 0 or height <= 0 or row < width * 4:
                    return
                raw = base.as_buffer(row * height)
                stride = width * 4
                if row == stride:
                    data = raw.tobytes()
                else:
                    tight = bytearray(stride * height)
                    target = memoryview(tight)
                    for y in range(height):
                        src = y * row
                        dst = y * stride
                        target[dst : dst + stride] = raw[src : src + stride]
                    data = bytes(tight)
            finally:
                Quartz.CVPixelBufferUnlockBaseAddress(image_buffer, 1)
            captured_mono = time.monotonic()
            captured_wall = time.time()
            with self._cond:
                self._seq += 1
                self.frames += 1
                self._latest = BGRAFrame(
                    self._seq, width, height, data, captured_mono, captured_wall
                )
                self._cond.notify_all()
        except Exception:
            self.errors += 1

    def _run(self) -> None:
        stream = None
        try:
            import CoreMedia
            import Foundation
            import ScreenCaptureKit as SCK
            from Foundation import NSObject

            loop = Foundation.NSRunLoop.currentRunLoop()

            content_box: dict = {}

            def on_content(content, error):
                content_box["content"] = content
                content_box["error"] = error

            SCK.SCShareableContent.getShareableContentWithCompletionHandler_(on_content)
            deadline = time.monotonic() + 5.0
            while "content" not in content_box and time.monotonic() < deadline:
                loop.runUntilDate_(
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.02)
                )
            content = content_box.get("content")
            if content is None:
                raise DirectError(
                    f"ScreenCaptureKit shareable content unavailable: "
                    f"{content_box.get('error') or 'timeout'}"
                )
            displays = list(content.displays() or [])
            if not displays:
                raise DirectError("ScreenCaptureKit found no displays.")
            display = None
            if self.display_id is not None:
                display = next(
                    (d for d in displays if int(d.displayID()) == self.display_id),
                    None,
                )
            if display is None:
                display = displays[0]
            content_filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(
                display, []
            )
            config = SCK.SCStreamConfiguration.alloc().init()
            config.setWidth_(self.point_width)
            config.setHeight_(self.point_height)
            config.setMinimumFrameInterval_(
                CoreMedia.CMTimeMake(1, max(1, int(round(self.fps))))
            )
            config.setPixelFormat_(BGRA_PIXEL_FORMAT)
            config.setShowsCursor_(self.shows_cursor)
            config.setQueueDepth_(self.queue_depth)

            owner = self
            screen_type = SCK.SCStreamOutputTypeScreen

            class _Output(NSObject):
                def stream_didOutputSampleBuffer_ofType_(self, _stream, sample, output_type):
                    if output_type == screen_type:
                        owner._publish(sample)

            output = _Output.alloc().init()
            stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(
                content_filter, config, None
            )
            ok, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(
                output, screen_type, None, None
            )
            if not ok:
                raise DirectError(f"ScreenCaptureKit addStreamOutput failed: {error}")

            start_box: dict = {}

            def on_start(error):
                start_box["error"] = error

            stream.startCaptureWithCompletionHandler_(on_start)
            deadline = time.monotonic() + 5.0
            while "error" not in start_box and time.monotonic() < deadline:
                loop.runUntilDate_(
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.02)
                )
            if "error" not in start_box:
                raise DirectError("ScreenCaptureKit startCapture timed out.")
            if start_box["error"] is not None:
                raise DirectError(f"ScreenCaptureKit start failed: {start_box['error']}")
            self._started.set()

            while not self._stop.is_set():
                loop.runUntilDate_(
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.02)
                )
        except Exception as exc:
            self._error = exc
            self._started.set()
        finally:
            if stream is not None:
                try:
                    import Foundation

                    stop_box: dict = {}

                    def on_stop(error):
                        stop_box["error"] = error

                    stream.stopCaptureWithCompletionHandler_(on_stop)
                    deadline = time.monotonic() + 2.0
                    loop = Foundation.NSRunLoop.currentRunLoop()
                    while "error" not in stop_box and time.monotonic() < deadline:
                        loop.runUntilDate_(
                            Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.01)
                        )
                except Exception:
                    pass

    def read_bgra(self, after_seq: int = 0, timeout: float = 0.1) -> BGRAFrame | None:
        """Return the newest frame; waits briefly for a frame newer than after_seq."""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                frame = self._latest
                if frame is not None and frame.seq > after_seq:
                    return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return frame
                self._cond.wait(timeout=min(remaining, 0.05))

    def grab(self, mode: str = "points"):
        """Compatibility helper returning a Pillow image (other capture paths)."""
        from PIL import Image

        frame = self.read_bgra(timeout=0.5)
        if frame is None:
            raise DirectError("ScreenCaptureKit has not delivered a frame yet.")
        return Image.frombytes(
            "RGB", (frame.width, frame.height), frame.data, "raw", "BGRX"
        )

    def close(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.5)
        with self._cond:
            self._latest = None
            self._cond.notify_all()


def _layout_for(capture):
    layout = getattr(capture, "layout", None)
    return layout


def open_screen_capture_kit(capture, fps: float = 60.0) -> ScreenCaptureKitCapture:
    """Create and start an SCK capture matching the selected desktop layout."""
    layout = _layout_for(capture)
    if layout is None:
        raise DirectError("ScreenCaptureKit needs a desktop display layout.")
    displays = list(getattr(layout, "displays", []) or [])
    if len(displays) != 1:
        raise DirectError(
            "ScreenCaptureKit fast path currently targets a single selected display."
        )
    display = displays[0]
    width = int(getattr(capture, "point_width", 0) or layout.width)
    height = int(getattr(capture, "point_height", 0) or layout.height)
    source = ScreenCaptureKitCapture(
        width,
        height,
        fps=fps,
        display_id=getattr(display, "id", None),
        shows_cursor=False,
    )
    source.layout = layout
    source.start()
    return source
