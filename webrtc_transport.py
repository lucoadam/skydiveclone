"""Real WebRTC transport: H.264 screen video, Opus audio and pre-negotiated channel 0.

The client uses aiortc (DTLS-SRTP/ICE/SCTP) with PyAV/libx264 H.264 encoding.
Signaling is one JSON POST per session (or a background pre-reserved ticket):

    POST <SKYDIVE_WEBRTC_URL>
    {"type":"ticket"|"session","protocol":1,"offer":{"type":"offer","sdp":"..."},
     "video":{"codec":"H264","fps":30,"bitrate":3000000},
     "audio":{"codec":"Opus","enabled":false},
     "channel":{"id":0,"label":"control","negotiated":true}}

    response: {"session_id":"...","answer":{"type":"answer","sdp":"..."},
               "ticket_id":"...","expires_in":45}

Video is sent on an H.264-only send transceiver. Audio is Opus-only (silence when
microphone capture is off). The control channel is created with negotiated=true
and id=0 on both peers, skipping DCEP. ``prewarm()`` builds the offer, gathers ICE
and reserves a ticket in the background; ``connect()`` then applies the cached
answer without another signaling roundtrip.
"""

from __future__ import annotations

import asyncio
import fractions
import inspect
import json
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

import av
from PIL import Image, ImageDraw

from aiortc import (
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
    RTCRtpSender,
    AudioStreamTrack,
    VideoStreamTrack,
)
from aiortc.codecs import h264 as h264_codec
from aiortc.mediastreams import MediaStreamError, VIDEO_CLOCK_RATE, VIDEO_TIME_BASE

from errors import AgentError

CHANNEL_ID = 0
CHANNEL_LABEL = "control"


class SignalingError(AgentError):
    """Signaling endpoint rejected a request or was unreachable."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def configure_h264(fps: float = 30.0, bitrate: int = 3_000_000) -> None:
    """Tune aiortc's H.264 encoder limits before creating a peer connection."""
    rate = max(1, min(60, int(round(float(fps or 30.0)))))
    target = max(500_000, min(12_000_000, int(bitrate or 3_000_000)))
    h264_codec.MAX_FRAME_RATE = rate
    h264_codec.MAX_BITRATE = target
    h264_codec.MIN_BITRATE = min(h264_codec.MIN_BITRATE, target)
    h264_codec.DEFAULT_BITRATE = min(max(h264_codec.DEFAULT_BITRATE, 1_000_000), target)


def h264_codecs():
    caps = RTCRtpSender.getCapabilities("video")
    return [codec for codec in caps.codecs if codec.mimeType.lower() == "video/h264"]


def opus_codecs():
    caps = RTCRtpSender.getCapabilities("audio")
    return [codec for codec in caps.codecs if codec.mimeType.lower() == "audio/opus"]


def held_modifiers() -> str:
    try:
        import Quartz

        flags = Quartz.CGEventSourceFlagsState(
            Quartz.kCGEventSourceStateCombinedSessionState
        )
        held = []
        for mask, label in (
            (Quartz.kCGEventFlagMaskCommand, "cmd"),
            (Quartz.kCGEventFlagMaskShift, "shift"),
            (Quartz.kCGEventFlagMaskAlternate, "alt"),
            (Quartz.kCGEventFlagMaskControl, "ctrl"),
        ):
            if flags & mask:
                held.append(label)
        return "+".join(held) or "none"
    except Exception:
        return "unknown"


@dataclass
class FrameTelemetry:
    """Content-free metadata attached to encoded screen frames."""

    frame: int = 0
    wall_time: float = 0.0
    monotonic: float = 0.0
    rtt_ms: float = 0.0
    confirmations: list[dict] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def on_frame(self, seq: int, wall: float, mono: float) -> dict:
        with self._lock:
            self.frame = int(seq)
            self.wall_time = float(wall)
            self.monotonic = float(mono)
            return self._snapshot_locked()

    def set_rtt(self, ms: float) -> None:
        with self._lock:
            self.rtt_ms = round(max(0.0, float(ms)), 2)

    def confirm(self, action_id: Any, action: Any, ok: bool, result: str = "") -> None:
        entry = {
            "id": str(action_id or ""),
            "action": str(action or "")[:48],
            "ok": bool(ok),
            "result": str(result or "")[:100],
        }
        with self._lock:
            self.confirmations = (self.confirmations + [entry])[-5:]

    def _snapshot_locked(self) -> dict:
        return {
            "type": "frame_telemetry",
            "frame": self.frame,
            "wall_time": round(self.wall_time, 4),
            "monotonic": round(self.monotonic, 4),
            "rtt_ms": self.rtt_ms,
            "modifiers": held_modifiers(),
            "confirmations": list(self.confirmations),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()


class ScreenVideoTrack(VideoStreamTrack):
    """Capture the selected macOS display at a fixed rate for H.264 encoding."""

    kind = "video"

    def __init__(
        self,
        capture,
        fps: float = 30.0,
        *,
        composite_cursor: bool = True,
        telemetry: FrameTelemetry | None = None,
        on_frame: Callable[[int, float, float], None] | None = None,
        overlay=None,
    ) -> None:
        super().__init__()
        self.capture = capture
        self.fps = max(1.0, min(60.0, float(fps or 30.0)))
        self.composite_cursor = bool(composite_cursor)
        self.telemetry = telemetry
        self.on_frame = on_frame
        self.overlay = overlay
        self.frames = 0
        self.errors = 0
        self._start = 0.0
        self._next = 0.0
        self._timestamp = 0
        self._last_image: Image.Image | None = None
        self._bgra_seq = 0
        self._cursor_pixels = self._make_cursor_stamp()

    @staticmethod
    def _make_cursor_stamp():
        stamp = Image.new("RGBA", (18, 24), (0, 0, 0, 0))
        draw = ImageDraw.Draw(stamp)
        arrow = [
            (0, 0),
            (2, 18),
            (6, 13),
            (10, 21),
            (13, 19),
            (9, 11),
            (15, 11),
        ]
        draw.polygon(arrow, fill=(255, 70, 40, 255), outline=(255, 255, 255, 255))
        pixels = stamp.load()
        result = []
        for y in range(stamp.height):
            for x in range(stamp.width):
                r, g, b, a = pixels[x, y]
                if a > 0:
                    result.append((x, y, bytes((b, g, r, a))))
        return result

    def _cursor_point_xy(self, width: int, height: int) -> tuple[float, float] | None:
        try:
            from input_mac import current_position

            x, y = current_position()
            layout = getattr(self.capture, "layout", None)
            if layout is not None:
                x -= float(getattr(layout, "x", 0.0))
                y -= float(getattr(layout, "y", 0.0))
            return (
                max(0.0, min(width - 1.0, float(x))),
                max(0.0, min(height - 1.0, float(y))),
            )
        except Exception:
            return None

    def _cursor_point(self, image: Image.Image) -> tuple[float, float] | None:
        return self._cursor_point_xy(image.width, image.height)

    def _draw_cursor_bgra(self, data: bytearray, width: int, height: int) -> None:
        point = self._cursor_point_xy(width, height)
        if point is None:
            return
        ox, oy = int(round(point[0])), int(round(point[1]))
        stride = width * 4
        for dx, dy, pixel in self._cursor_pixels:
            x, y = ox + dx, oy + dy
            if 0 <= x < width and 0 <= y < height:
                offset = y * stride + x * 4
                data[offset : offset + 4] = pixel

    def _draw_cursor(self, image: Image.Image) -> None:
        point = self._cursor_point(image)
        if point is None:
            return
        x, y = point
        draw = ImageDraw.Draw(image)
        arrow = [
            (x, y),
            (x + 2, y + 18),
            (x + 6, y + 13),
            (x + 10, y + 21),
            (x + 13, y + 19),
            (x + 9, y + 11),
            (x + 15, y + 11),
        ]
        draw.polygon(arrow, fill=(255, 70, 40), outline=(255, 255, 255))
        draw.ellipse((x - 3, y - 3, x + 3, y + 3), outline=(255, 255, 255), width=1)

    def _grab(self) -> Image.Image:
        if self.overlay is not None and getattr(self.overlay, "visible", False):
            try:
                self.overlay.hide()
            except Exception:
                pass
        return self.capture.grab("points")

    async def recv(self) -> av.VideoFrame:
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if not self._start:
            self._start = now
            self._next = now
            self._timestamp = 0
        else:
            self._timestamp += int(VIDEO_CLOCK_RATE / self.fps)
        wait = self._next - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._next += 1.0 / self.fps
        if self._next < time.monotonic() - (1.0 / self.fps):
            self._next = time.monotonic()
        if hasattr(self.capture, "read_bgra"):
            if self.overlay is not None and getattr(self.overlay, "visible", False):
                try:
                    await asyncio.to_thread(self.overlay.hide)
                except Exception:
                    pass
            bgra = await asyncio.to_thread(
                self.capture.read_bgra,
                self._bgra_seq,
                min(0.08, 1.0 / self.fps),
            )
            if bgra is not None:
                if bgra.seq > self._bgra_seq:
                    self._bgra_seq = bgra.seq
                width, height = bgra.width, bgra.height
                if self.composite_cursor:
                    pixels = bytearray(bgra.data)
                    try:
                        self._draw_cursor_bgra(pixels, width, height)
                    except Exception:
                        pass
                else:
                    pixels = bgra.data
                captured_mono = bgra.captured_mono
                captured_wall = bgra.captured_wall
            else:
                self.errors += 1
                width = int(getattr(self.capture, "point_width", 0) or 640)
                height = int(getattr(self.capture, "point_height", 0) or 480)
                pixels = bytes((24, 24, 24, 255)) * (width * height)
                captured_mono = time.monotonic()
                captured_wall = time.time()
            frame = av.VideoFrame(width, height, "bgra")
            frame.planes[0].update(pixels)
            frame.pts = self._timestamp
            frame.time_base = VIDEO_TIME_BASE
            self.frames += 1
            if self.on_frame is not None:
                try:
                    self.on_frame(self.frames, captured_wall, captured_mono)
                except Exception:
                    pass
            return frame
        try:
            image = await asyncio.to_thread(self._grab)
            self._last_image = image
        except Exception:
            self.errors += 1
            if self._last_image is not None:
                image = self._last_image.copy()
            else:
                width = int(getattr(self.capture, "point_width", 0) or 640)
                height = int(getattr(self.capture, "point_height", 0) or 480)
                image = Image.new("RGB", (width, height), (24, 24, 24))
        if image.mode != "RGB":
            image = image.convert("RGB")
        if self.composite_cursor:
            try:
                self._draw_cursor(image)
            except Exception:
                pass
        frame = av.VideoFrame.from_image(image)
        frame.pts = self._timestamp
        frame.time_base = VIDEO_TIME_BASE
        self.frames += 1
        captured_mono = time.monotonic()
        captured_wall = time.time()
        if self.on_frame is not None:
            try:
                self.on_frame(self.frames, captured_wall, captured_mono)
            except Exception:
                pass
        return frame


class PCMAudioTrack(AudioStreamTrack):
    """Upstream Opus-ready 48 kHz mono audio; silence unless the mic is enabled."""

    kind = "audio"
    SAMPLE_RATE = 48000
    SAMPLES = 960  # 20 ms

    def __init__(self, use_mic: bool = False) -> None:
        super().__init__()
        self.use_mic = bool(use_mic)
        self.mic_error = ""
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._stream = None
        self._start = 0.0
        self._timestamp = 0
        if self.use_mic:
            try:
                import sounddevice as sd

                self._stream = sd.RawInputStream(
                    samplerate=self.SAMPLE_RATE,
                    channels=1,
                    dtype="int16",
                    blocksize=self.SAMPLES,
                    callback=self._on_pcm,
                )
                self._stream.start()
            except Exception as exc:
                self.use_mic = False
                self.mic_error = str(exc)
                self._stream = None

    def _on_pcm(self, data, frames, timing, status) -> None:
        if not self._queue.full():
            try:
                self._queue.put_nowait(bytes(data))
            except queue.Full:
                pass

    async def recv(self) -> av.AudioFrame:
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if not self._start:
            self._start = now
            self._timestamp = 0
        else:
            self._timestamp += self.SAMPLES
        wait = self._start + self._timestamp / self.SAMPLE_RATE - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        pcm = b""
        if self.use_mic:
            try:
                pcm = await asyncio.to_thread(self._queue.get, True, 0.025)
            except (queue.Empty, Exception):
                pcm = b""
        frame = av.AudioFrame(format="s16", layout="mono", samples=self.SAMPLES)
        for plane in frame.planes:
            size = plane.buffer_size
            plane.update((pcm[:size] if pcm else b"").ljust(size, b"\x00"))
        frame.pts = self._timestamp
        frame.sample_rate = self.SAMPLE_RATE
        frame.time_base = fractions.Fraction(1, self.SAMPLE_RATE)
        return frame

    def stop_capture(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


def _post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            **headers,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()[:400].decode("utf-8", "replace")
        raise SignalingError(
            f"WebRTC signaling HTTP {exc.code}: {body or exc.reason}", exc.code
        ) from None
    except Exception as exc:
        raise SignalingError(f"WebRTC signaling failed: {type(exc).__name__}: {exc}") from None
    try:
        result = json.loads(body.decode("utf-8"))
    except Exception:
        raise SignalingError("WebRTC signaling returned invalid JSON") from None
    if not isinstance(result, dict):
        raise SignalingError("WebRTC signaling response must be a JSON object")
    return result


async def _http_signal(url: str, token: str, payload: dict, timeout: float) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return await asyncio.to_thread(_post_json, url, payload, headers, timeout)


async def _wait_for_ice(pc: RTCPeerConnection, timeout: float = 5.0) -> None:
    if pc.iceGatheringState == "complete":
        return
    future = asyncio.get_running_loop().create_future()

    @pc.on("icegatheringstatechange")
    def _changed() -> None:
        if pc.iceGatheringState == "complete" and not future.done():
            future.set_result(None)

    try:
        await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        pass


async def _wait_for_state(pc: RTCPeerConnection, timeout: float) -> None:
    if pc.connectionState == "connected":
        return
    if pc.connectionState in ("failed", "closed"):
        raise AgentError(f"WebRTC connection {pc.connectionState}")
    future = asyncio.get_running_loop().create_future()

    @pc.on("connectionstatechange")
    def _changed() -> None:
        state = pc.connectionState
        if state == "connected" and not future.done():
            future.set_result(None)
        elif state in ("failed", "closed") and not future.done():
            future.set_exception(AgentError(f"WebRTC connection {state}"))

    try:
        await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        raise AgentError("WebRTC connection timed out") from None


async def _wait_for_channel(dc: RTCDataChannel, timeout: float) -> None:
    if dc.readyState == "open":
        return
    future = asyncio.get_running_loop().create_future()

    @dc.on("open")
    def _opened() -> None:
        if not future.done():
            future.set_result(None)

    @dc.on("close")
    def _closed() -> None:
        if not future.done():
            future.set_exception(AgentError("WebRTC data channel closed"))

    try:
        await asyncio.wait_for(future, timeout=timeout)
    except asyncio.TimeoutError:
        raise AgentError("WebRTC data channel did not open") from None


class WebRTCSession:
    """Thread-safe owner of an aiortc peer connection and its media tracks."""

    def __init__(
        self,
        settings,
        capture,
        *,
        signal: Callable[[dict], Any] | None = None,
        overlay=None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.capture = capture
        self.signal = signal
        self.overlay = overlay
        self.on_status = on_status
        self.url = str(getattr(settings, "webrtc_url", "") or "").strip()
        self.token = str(getattr(settings, "webrtc_token", "") or "").strip()
        self.fps = max(1.0, min(60.0, float(getattr(settings, "webrtc_fps", 30.0) or 30.0)))
        self.bitrate = max(500_000, int(getattr(settings, "webrtc_bitrate", 3_000_000) or 3_000_000))
        self.composite_cursor = bool(getattr(settings, "composite_cursor", True))
        self.capture_backend = str(getattr(settings, "capture_backend", "auto") or "auto").lower()
        self.use_mic = bool(getattr(settings, "live_mic", False))
        self.ticket_ttl = max(1.0, float(getattr(settings, "webrtc_ticket_ttl", 45.0) or 45.0))
        self.signaling_timeout = max(1.0, float(getattr(settings, "webrtc_timeout", 8.0) or 8.0))
        self.telemetry_enabled = bool(getattr(settings, "webrtc_telemetry", True))
        self.telemetry = FrameTelemetry()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop, name="skydive-webrtc", daemon=True
        )
        self._incoming: queue.Queue[dict] = queue.Queue()
        self._lock = threading.RLock()
        self._closed = False
        self._state = "new"
        self._pc: RTCPeerConnection | None = None
        self._dc: RTCDataChannel | None = None
        self._video: ScreenVideoTrack | None = None
        self._audio: PCMAudioTrack | None = None
        self._session_id = ""
        self._ticket_id = ""
        self._answer: dict | None = None
        self._offer: dict | None = None
        self._prepared_at = 0.0
        self._expires = 0.0
        self._stats_task: asyncio.Task | None = None
        self._async_lock: asyncio.Lock | None = None
        self._stats_snapshot: dict = {}
        self._capture_kit = None
        self._capture_used = "mss"
        self._thread.start()
        self._ready.wait(timeout=2.0)

    # -- lifecycle thread ------------------------------------------------
    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        try:
            self._loop.run_forever()
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                try:
                    self._loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                except Exception:
                    pass
            self._loop.close()

    def _submit(self, coro, timeout: float | None = None):
        if self._closed:
            coro.close()
            raise AgentError("WebRTC session is closed")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout) if timeout is not None else future

    def _notify(self, text: str) -> None:
        if self.on_status:
            try:
                self.on_status(text)
            except Exception:
                pass

    def _set_state(self, state: str) -> None:
        with self._lock:
            self._state = state
        self._notify(f"WebRTC {state}")

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def session_id(self) -> str:
        with self._lock:
            return self._session_id

    # -- signaling ------------------------------------------------------
    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _payload(self, kind: str, offer_sdp: str, ticket_id: str = "") -> dict:
        payload = {
            "type": kind,
            "protocol": 1,
            "session_id": self._session_id or None,
            "offer": {"type": "offer", "sdp": offer_sdp},
            "video": {
                "codec": "H264",
                "fps": self.fps,
                "bitrate": self.bitrate,
                "composite_cursor": self.composite_cursor,
            },
            "audio": {"codec": "Opus", "enabled": self.use_mic},
            "channel": {"id": CHANNEL_ID, "label": CHANNEL_LABEL, "negotiated": True},
            "telemetry": self.telemetry_enabled,
        }
        if ticket_id:
            payload["ticket_id"] = ticket_id
        return payload

    async def _signal_call(self, kind: str, offer_sdp: str, ticket_id: str = "") -> dict:
        payload = self._payload(kind, offer_sdp, ticket_id)
        if self.signal is not None:
            result = self.signal(payload)
            if inspect.isawaitable(result):
                result = await result
        elif self.url:
            result = await _http_signal(
                self.url, self.token, payload, self.signaling_timeout
            )
        else:
            raise SignalingError("No WebRTC signaling URL or signal callback configured")
        if not isinstance(result, dict):
            raise SignalingError("WebRTC signaling response must be an object")
        return result

    @staticmethod
    def _answer_sdp(response: dict) -> str:
        answer = response.get("answer")
        if isinstance(answer, dict):
            answer = answer.get("sdp")
        if not answer:
            raise SignalingError("WebRTC signaling response has no SDP answer")
        return str(answer)

    @staticmethod
    def _expires_at(response: dict) -> float:
        if response.get("expires_in") is not None:
            try:
                return time.monotonic() + max(1.0, float(response["expires_in"]))
            except (TypeError, ValueError):
                pass
        if response.get("expires_at") is not None:
            try:
                value = float(response["expires_at"])
                if value > time.time() - 60:
                    return time.monotonic() + max(0.0, value - time.time())
                return time.monotonic() + max(0.0, value)
            except (TypeError, ValueError):
                pass
        return time.monotonic() + 45.0

    # -- peer setup -----------------------------------------------------
    def _ensure_async_lock(self) -> asyncio.Lock:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        return self._async_lock

    def _on_video_frame(self, seq: int, wall: float, mono: float) -> None:
        meta = self.telemetry.on_frame(seq, wall, mono)
        if not self.telemetry_enabled:
            return
        dc = self._dc
        if dc is not None and dc.readyState == "open":
            try:
                dc.send(json.dumps(meta, separators=(",", ":")))
            except Exception:
                pass

    def _on_message(self, message) -> None:
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        try:
            payload = json.loads(message)
        except Exception:
            payload = {"type": "text", "text": str(message)}
        if isinstance(payload, dict):
            self._incoming.put(payload)

    def _on_connection_state(self) -> None:
        pc = self._pc
        if pc is None:
            return
        state = pc.connectionState
        if state == "connected" and self._state != "connected":
            self._set_state("connected")
        elif state == "failed":
            self._set_state("failed")
            self._incoming.put({"type": "_transport_error", "message": "WebRTC failed"})
        elif state == "disconnected":
            self._incoming.put({"type": "_transport_warning", "message": "WebRTC disconnected"})
        elif state == "closed":
            self._set_state("closed")

    async def _close_pc(self) -> None:
        task, self._stats_task = self._stats_task, None
        if task is not None:
            task.cancel()
        pc, self._pc = self._pc, None
        dc, self._dc = self._dc, None
        video, self._video = self._video, None
        audio, self._audio = self._audio, None
        kit, self._capture_kit = self._capture_kit, None
        if kit is not None:
            try:
                kit.close()
            except Exception:
                pass
        if video is not None:
            try:
                video.stop()
            except Exception:
                pass
        if audio is not None:
            audio.stop_capture()
            try:
                audio.stop()
            except Exception:
                pass
        if dc is not None:
            try:
                dc.close()
            except Exception:
                pass
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    async def _new_offer(self, use_ticket: bool = False) -> tuple[RTCPeerConnection, str]:
        await self._close_pc()
        configure_h264(self.fps, self.bitrate)
        pc = RTCPeerConnection()
        self._pc = pc
        pc.on("connectionstatechange", self._on_connection_state)
        video_source = self.capture
        self._capture_used = "mss"
        if self.capture_backend != "mss":
            try:
                from screen_capture_kit import open_screen_capture_kit

                kit = open_screen_capture_kit(video_source, fps=self.fps)
                self._capture_kit = kit
                video_source = kit
                self._capture_used = "sck"
            except Exception as exc:
                if self.capture_backend == "sck":
                    await self._close_pc()
                    raise AgentError(f"ScreenCaptureKit unavailable: {exc}") from exc
                self._capture_used = "mss"
        self._video = ScreenVideoTrack(
            video_source,
            self.fps,
            composite_cursor=self.composite_cursor,
            telemetry=self.telemetry,
            on_frame=self._on_video_frame,
            overlay=self.overlay,
        )
        video_tr = pc.addTransceiver(self._video, direction="sendonly")
        codecs = h264_codecs()
        if codecs:
            video_tr.setCodecPreferences(codecs)
        self._audio = PCMAudioTrack(use_mic=self.use_mic)
        audio_tr = pc.addTransceiver(self._audio, direction="sendonly")
        opus = opus_codecs()
        if opus:
            audio_tr.setCodecPreferences(opus)
        dc = pc.createDataChannel(
            CHANNEL_LABEL,
            negotiated=True,
            id=CHANNEL_ID,
            ordered=True,
        )
        self._dc = dc
        dc.on("message", self._on_message)
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        await _wait_for_ice(pc, timeout=min(5.0, self.signaling_timeout))
        local = pc.localDescription
        if local is None:
            raise AgentError("WebRTC failed to create a local offer")
        self._offer = {"type": "offer", "sdp": local.sdp}
        self._prepared_at = time.monotonic()
        self._answer = None
        self._ticket_id = ""
        self._expires = self._prepared_at + self.ticket_ttl
        self._set_state("prepared")
        return pc, local.sdp

    async def _prepare(self, *, use_ticket: bool) -> None:
        async with self._ensure_async_lock():
            if self._pc is not None and self._state in ("prepared", "warm"):
                return
            pc, sdp = await self._new_offer(use_ticket)
            if not use_ticket:
                return
            try:
                response = await self._signal_call("ticket", sdp)
                answer_sdp = self._answer_sdp(response)
            except SignalingError as exc:
                # Ticket endpoint is optional. Keep the gathered offer; connect()
                # falls back to one live session request.
                self._notify(f"WebRTC ticket unavailable ({exc}); offer ready")
                return
            self._answer = {"type": "answer", "sdp": answer_sdp}
            self._session_id = str(response.get("session_id") or "")
            self._ticket_id = str(response.get("ticket_id") or "")
            self._expires = self._expires_at(response)
            self._set_state("warm")

    def prewarm(self, *, ticket: bool = True) -> None:
        """Start building and reserving the connection in the background."""
        if self._closed:
            return
        future = asyncio.run_coroutine_threadsafe(
            self._prepare(use_ticket=ticket), self._loop
        )

        def _done(fut) -> None:
            try:
                fut.result()
            except Exception as exc:
                self._incoming.put(
                    {"type": "_prewarm_error", "message": f"{type(exc).__name__}: {exc}"}
                )

        future.add_done_callback(_done)

    async def _connect(self, timeout: float) -> str:
        async with self._ensure_async_lock():
            if self._pc is not None and self._state == "connected":
                if self._pc.connectionState == "connected":
                    return self._session_id
            if self._pc is None or self._state not in ("prepared", "warm", "connected"):
                await self._new_offer(use_ticket=False)
                used_ticket = False
            else:
                used_ticket = self._state == "warm"
            expired = time.monotonic() > self._expires
            pc = self._pc
            if pc is None or self._offer is None:
                raise AgentError("WebRTC peer was not prepared")
            if used_ticket and not expired and self._answer is not None:
                answer = self._answer
                session_id = self._session_id
                self._set_state("connecting")
            else:
                if expired and self._state == "warm":
                    # Ticket expired: fall back to a fresh single-roundtrip offer.
                    await self._new_offer(use_ticket=False)
                    pc = self._pc
                    if pc is None or self._offer is None:
                        raise AgentError("WebRTC peer was not prepared")
                response = await self._signal_call(
                    "session", self._offer["sdp"], self._ticket_id
                )
                answer = {"type": "answer", "sdp": self._answer_sdp(response)}
                session_id = str(response.get("session_id") or self._session_id or "")
                self._session_id = session_id
                self._set_state("connecting")
            await pc.setRemoteDescription(
                RTCSessionDescription(sdp=answer["sdp"], type="answer")
            )
            await _wait_for_state(pc, timeout=timeout)
            if self._dc is not None:
                await _wait_for_channel(self._dc, timeout=timeout)
            self._session_id = session_id or self._session_id
            self._set_state("connected")
            if self._stats_task is None:
                self._stats_task = asyncio.create_task(self._poll_stats())
            return self._session_id

    def connect(self, timeout: float = 15.0) -> str:
        future = asyncio.run_coroutine_threadsafe(self._connect(timeout), self._loop)
        return future.result(timeout=timeout + 2.0)

    async def _poll_stats(self) -> None:
        while not self._closed:
            pc = self._pc
            if pc is not None and pc.connectionState == "connected":
                try:
                    report = await pc.getStats()
                    summary = {}
                    for stat in report.values():
                        kind = getattr(stat, "type", "")
                        if kind == "candidate-pair" and getattr(stat, "nominated", False):
                            rtt = getattr(stat, "currentRoundTripTime", None)
                            if rtt is not None:
                                self.telemetry.set_rtt(rtt * 1000.0)
                                summary["rtt_ms"] = round(rtt * 1000.0, 2)
                            summary["bytes_sent"] = int(getattr(stat, "bytesSent", 0) or 0)
                            summary["bytes_received"] = int(
                                getattr(stat, "bytesReceived", 0) or 0
                            )
                        elif kind == "outbound-rtp" and getattr(stat, "kind", "") == "video":
                            summary["video_packets_sent"] = int(
                                getattr(stat, "packetsSent", 0) or 0
                            )
                            summary["video_bytes_sent"] = int(
                                getattr(stat, "bytesSent", 0) or 0
                            )
                            frames = getattr(stat, "framesSent", None)
                            if frames is not None:
                                summary["video_frames_sent"] = int(frames)
                        elif kind == "transport":
                            summary["dtls_state"] = getattr(stat, "dtlsState", "")
                            summary["ice_state"] = getattr(stat, "iceState", "")
                    self._stats_snapshot = summary
                except Exception:
                    pass
            await asyncio.sleep(0.25)

    # -- data channel / events ------------------------------------------
    async def _send_json(self, payload: dict) -> None:
        dc = self._dc
        if dc is None or dc.readyState != "open":
            raise AgentError("WebRTC data channel is not open")
        dc.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def send_json(self, payload: dict, timeout: float = 3.0) -> None:
        if self._closed:
            raise AgentError("WebRTC session is closed")
        future = asyncio.run_coroutine_threadsafe(self._send_json(payload), self._loop)
        future.result(timeout=timeout)

    def next_event(self, timeout: float = 0.1) -> dict | None:
        try:
            return self._incoming.get(timeout=timeout)
        except queue.Empty:
            return None

    def note_action(self, action_id: Any, action: Any, ok: bool, result: str = "") -> None:
        self.telemetry.confirm(action_id, action, ok, result)

    def codecs(self) -> list[str]:
        sdp = ""
        with self._lock:
            if self._pc is not None and self._pc.localDescription is not None:
                sdp = self._pc.localDescription.sdp
        found = []
        for line in sdp.splitlines():
            if line.startswith("a=rtpmap:"):
                value = line.split(" ", 1)[1]
                if value.split("/", 1)[0] not in found:
                    found.append(value.split("/", 1)[0])
        return found

    def snapshot(self) -> dict:
        video = self._video
        with self._lock:
            state = self._state
            session_id = self._session_id
            pc = self._pc
            dc = self._dc
        stats = dict(self._stats_snapshot)
        return {
            "state": state,
            "session_id": session_id,
            "connection": pc.connectionState if pc is not None else "none",
            "dtls": stats.get("dtls_state", ""),
            "ice": stats.get("ice_state", ""),
            "rtt_ms": stats.get("rtt_ms", self.telemetry.snapshot().get("rtt_ms", 0)),
            "video_frames": video.frames if video is not None else 0,
            "video_errors": video.errors if video is not None else 0,
            "video_packets_sent": stats.get("video_packets_sent", 0),
            "video_bytes_sent": stats.get("video_bytes_sent", 0),
            "dc_state": dc.readyState if dc is not None else "none",
            "codecs": self.codecs(),
            "mic": bool(self._audio.use_mic) if self._audio is not None else bool(self.use_mic),
            "capture": self._capture_used,
        }

    async def _close(self) -> None:
        self._closed = True
        await self._close_pc()

    def close(self) -> None:
        if self._thread is None:
            return
        try:
            if self._loop.is_running():
                future = asyncio.run_coroutine_threadsafe(self._close(), self._loop)
                try:
                    future.result(timeout=3.0)
                except Exception:
                    pass
        finally:
            if self._loop.is_running():
                self._loop.call_soon_threadsafe(self._loop.stop)
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=2.0)
            self._thread = None
            self._closed = True


# -- local self-test ---------------------------------------------------------
async def _self_test_async(
    fps: float = 30.0,
    seconds: float = 1.5,
    capture=None,
    composite_cursor: bool = False,
) -> dict:
    """Run a real loopback WebRTC call and verify H264, Opus and channel 0."""
    configure_h264(fps, 3_000_000)

    class _SyntheticCapture:
        point_width = 320
        point_height = 240
        layout = None

        def __init__(self) -> None:
            self.index = 0

        def grab(self, mode="points"):
            self.index += 1
            image = Image.new("RGB", (self.point_width, self.point_height), (24, 32, 48))
            draw = ImageDraw.Draw(image)
            x = (self.index * 7) % (self.point_width - 60)
            draw.rectangle((x, 80, x + 50, 150), fill=(230, 120, 40))
            draw.text((12, 12), f"WebRTC H264 frame {self.index}", fill=(255, 255, 255))
            return image

    source = capture if capture is not None else _SyntheticCapture()
    pc1 = RTCPeerConnection()
    pc2 = RTCPeerConnection()
    telemetry = FrameTelemetry()
    video = ScreenVideoTrack(
        source,
        fps,
        composite_cursor=bool(composite_cursor),
        telemetry=telemetry,
        on_frame=lambda seq, wall, mono: telemetry.on_frame(seq, wall, mono),
    )
    audio = PCMAudioTrack(use_mic=False)
    vtr = pc1.addTransceiver(video, direction="sendonly")
    vtr.setCodecPreferences(h264_codecs())
    atr = pc1.addTransceiver(audio, direction="sendonly")
    atr.setCodecPreferences(opus_codecs())
    dc1 = pc1.createDataChannel(CHANNEL_LABEL, negotiated=True, id=CHANNEL_ID)
    dc2 = pc2.createDataChannel(CHANNEL_LABEL, negotiated=True, id=CHANNEL_ID)
    received_frames = []
    audio_frames = [0]
    messages = []

    @pc2.on("track")
    def _on_track(track) -> None:
        async def _read() -> None:
            try:
                while True:
                    frame = await track.recv()
                    if track.kind == "video":
                        received_frames.append((frame.width, frame.height, frame.format.name))
                    else:
                        audio_frames[0] += 1
            except Exception:
                pass

        asyncio.create_task(_read())

    @dc2.on("message")
    def _on_message(message) -> None:
        if isinstance(message, bytes):
            message = message.decode("utf-8", "replace")
        messages.append(message)

    try:
        offer = await pc1.createOffer()
        await pc1.setLocalDescription(offer)
        await _wait_for_ice(pc1, timeout=8.0)
        await pc2.setRemoteDescription(pc1.localDescription)
        answer = await pc2.createAnswer()
        await pc2.setLocalDescription(answer)
        await _wait_for_ice(pc2, timeout=8.0)
        await pc1.setRemoteDescription(pc2.localDescription)
        await _wait_for_state(pc1, timeout=10.0)
        await _wait_for_state(pc2, timeout=10.0)
        await _wait_for_channel(dc1, timeout=5.0)
        dc1.send(json.dumps({"type": "ping", "channel": CHANNEL_ID}))
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and len(received_frames) < 5:
            await asyncio.sleep(0.05)
        report = await pc1.getStats()
        outbound = []
        for stat in report.values():
            if getattr(stat, "type", "") == "outbound-rtp" and getattr(stat, "kind", "") == "video":
                outbound.append(stat)
        sdp = pc1.localDescription.sdp
        video_sdp = [line for line in sdp.splitlines() if "H264" in line]
        audio_sdp = [line for line in sdp.splitlines() if "opus" in line.lower()]
        if not received_frames:
            raise AgentError("WebRTC self-test received no H264 video frames")
        if not messages:
            raise AgentError("WebRTC self-test channel 0 message was not received")
        if not video_sdp:
            raise AgentError("WebRTC self-test did not negotiate H264")
        if not audio_sdp:
            raise AgentError("WebRTC self-test did not negotiate Opus")
        return {
            "ok": True,
            "frames_received": len(received_frames),
            "first_frame": received_frames[0],
            "audio_frames_received": audio_frames[0],
            "channel_messages": messages[:1],
            "h264_sdp": video_sdp[:2],
            "opus_sdp": audio_sdp[:1],
            "packets_sent": int(getattr(outbound[0], "packetsSent", 0)) if outbound else 0,
        }
    finally:
        for peer in (pc2, pc1):
            try:
                await peer.close()
            except Exception:
                pass


def self_test(
    fps: float = 30.0,
    seconds: float = 1.5,
    capture=None,
    composite_cursor: bool = False,
) -> dict:
    """Synchronous entry point for ``--webrtc-self-test`` and tests."""
    return asyncio.run(
        _self_test_async(
            fps=fps,
            seconds=seconds,
            capture=capture,
            composite_cursor=composite_cursor,
        )
    )
