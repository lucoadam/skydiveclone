"""Real loopback WebRTC tests: H264 video, Opus audio, channel 0, prewarm tickets."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image, ImageDraw
from aiortc import RTCPeerConnection, RTCSessionDescription

import skydive
import webrtc_transport as wt
from config import Settings
from errors import AgentError
from webrtc_agent import WebRTCAgent
from webrtc_transport import SignalingError, WebRTCSession


class _Capture:
    point_width = 160
    point_height = 120
    layout = None

    def __init__(self) -> None:
        self.index = 0

    def grab(self, mode="points"):
        self.index += 1
        image = Image.new("RGB", (self.point_width, self.point_height), (20, 30, 45))
        x = (self.index * 9) % 100
        ImageDraw.Draw(image).rectangle((x, 20, x + 30, 70), fill=(240, 120, 30))
        return image

    def screenshot(self, mode="points"):
        return SimpleNamespace(
            context=f"Controls frame {self.index}",
            width=self.point_width,
            height=self.point_height,
        )


class _RemotePeer:
    """In-process remote WebRTC peer used as a deterministic signaling server."""

    def __init__(self, *, mode="answer", on_message=None) -> None:
        self.mode = mode
        self.on_message = on_message
        self.pc: RTCPeerConnection | None = None
        self.dc = None
        self.messages: list[dict] = []
        self.tracks: list[str] = []
        self.video_frames = 0
        self.audio_frames = 0
        self.tasks = []
        self.calls = 0

    async def signal(self, payload: dict) -> dict:
        self.calls += 1
        kind = payload["type"]
        if self.mode == "ticket-unsupported" and kind == "ticket":
            raise SignalingError("ticket endpoint not found", 404)
        if kind == "session" and self.pc is not None:
            # A live fallback request after an expired ticket creates a fresh session.
            old = self.pc
            self.pc = None
            self.dc = None
            asyncio.create_task(old.close())
        if self.pc is None:
            pc = RTCPeerConnection()
            self.pc = pc
            dc = pc.createDataChannel(wt.CHANNEL_LABEL, negotiated=True, id=wt.CHANNEL_ID)
            self.dc = dc

            @dc.on("message")
            def _on_message(message):
                if isinstance(message, bytes):
                    message = message.decode("utf-8", "replace")
                try:
                    obj = json.loads(message)
                except Exception:
                    return
                self.messages.append(obj)
                if self.on_message:
                    self.on_message(self, obj)

            @pc.on("track")
            def _on_track(track):
                self.tracks.append(track.kind)

                async def _read():
                    try:
                        while True:
                            await track.recv()
                            if track.kind == "video":
                                self.video_frames += 1
                            else:
                                self.audio_frames += 1
                    except Exception:
                        pass

                self.tasks.append(asyncio.create_task(_read()))

        await self.pc.setRemoteDescription(
            RTCSessionDescription(sdp=payload["offer"]["sdp"], type="offer")
        )
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        await wt._wait_for_ice(self.pc, timeout=5.0)
        response = {
            "session_id": f"session-{self.calls}",
            "ticket_id": f"ticket-{self.calls}",
            "answer": {"type": "answer", "sdp": self.pc.localDescription.sdp},
            "expires_in": 30,
        }
        return response

    def wait_for(self, predicate, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def close(self, loop=None):
        pc, self.pc = self.pc, None
        for task in self.tasks:
            task.cancel()
        if pc is not None and loop is not None and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(pc.close(), loop)
            try:
                future.result(timeout=2.0)
            except Exception:
                pass


def _settings(**kwargs):
    defaults = dict(
        webrtc_url="http://signaling.invalid",
        webrtc_fps=20.0,
        composite_cursor=False,
        webrtc_ticket_ttl=30.0,
        live_mic=False,
    )
    defaults.update(kwargs)
    return Settings(**defaults)


class WebRTCPipelineTests(unittest.TestCase):
    def test_harness_negotiates_h264_opus_and_channel_zero(self):
        result = wt.self_test(fps=20.0, seconds=0.6)
        self.assertTrue(result["ok"])
        self.assertGreater(result["frames_received"], 0)
        self.assertEqual(result["first_frame"][:2], (320, 240))
        self.assertGreater(result["audio_frames_received"], 0)
        self.assertTrue(any("H264" in line for line in result["h264_sdp"]))
        self.assertTrue(any("opus" in line.lower() for line in result["opus_sdp"]))
        self.assertTrue(result["channel_messages"])

    def test_prewarm_ticket_avoids_signaling_roundtrip_on_connect(self):
        remote = _RemotePeer()
        capture = _Capture()
        session = WebRTCSession(_settings(), capture, signal=remote.signal)
        try:
            session.prewarm()
            self.assertTrue(
                remote.wait_for(lambda: session.state == "warm"),
                f"state stayed {session.state}",
            )
            self.assertEqual(remote.calls, 1)
            session_id = session.connect(timeout=10.0)
            self.assertEqual(session_id, "session-1")
            # Cached ticket answer: no second signaling call.
            self.assertEqual(remote.calls, 1)
            self.assertTrue(
                remote.wait_for(lambda: remote.video_frames >= 2),
                "remote peer received no H264 video",
            )
            self.assertIn("video", remote.tracks)
            self.assertIn("audio", remote.tracks)
            self.assertTrue(
                remote.wait_for(lambda: any(m.get("type") == "frame_telemetry" for m in remote.messages))
            )
            telemetry = next(m for m in remote.messages if m.get("type") == "frame_telemetry")
            for key in ("frame", "wall_time", "monotonic", "rtt_ms", "modifiers", "confirmations"):
                self.assertIn(key, telemetry)
            session.send_json({"type": "ping", "id": "p1"})
            self.assertTrue(remote.wait_for(lambda: any(m.get("type") == "ping" for m in remote.messages)))
            snapshot = session.snapshot()
            self.assertIn("H264", snapshot["codecs"])
            self.assertIn("opus", snapshot["codecs"])
            self.assertEqual(snapshot["dc_state"], "open")
        finally:
            remote.close(session._loop)
            session.close()

    def test_ticket_endpoint_failure_falls_back_to_single_session_request(self):
        remote = _RemotePeer(mode="ticket-unsupported")
        session = WebRTCSession(_settings(), _Capture(), signal=remote.signal)
        try:
            session.prewarm()
            self.assertTrue(remote.wait_for(lambda: session.state == "prepared"))
            self.assertEqual(remote.calls, 1)  # failed ticket attempt
            session.connect(timeout=10.0)
            self.assertEqual(remote.calls, 2)  # one live session request
            self.assertEqual(session.state, "connected")
            self.assertTrue(remote.wait_for(lambda: remote.video_frames >= 1))
        finally:
            remote.close(session._loop)
            session.close()

    def test_expired_ticket_rebuilds_offer_and_requests_new_session(self):
        remote = _RemotePeer()
        session = WebRTCSession(_settings(webrtc_ticket_ttl=30.0), _Capture(), signal=remote.signal)
        try:
            session.prewarm()
            self.assertTrue(remote.wait_for(lambda: session.state == "warm"))
            session._expires = time.monotonic() - 1.0
            session.connect(timeout=10.0)
            self.assertEqual(session.state, "connected")
            call_types = [m["type"] for m in remote.messages]  # pragma: no cover
            # First ticket + fresh session request; no reuse of expired answer.
            self.assertEqual(remote.calls, 2)
        finally:
            remote.close(session._loop)
            session.close()

    def test_agent_executes_remote_action_and_returns_final(self):
        remote_box = {}
        results = []

        def on_message(peer, message):
            kind = message.get("type")
            if kind == "user_task":
                peer.dc.send(
                    json.dumps(
                        {
                            "type": "action",
                            "id": "act-1",
                            "action": {"action": "click", "x": 12, "y": 34},
                        }
                    )
                )
            elif kind == "result":
                results.append(message)
                peer.dc.send(json.dumps({"type": "final", "text": "Remote complete"}))

        remote = _RemotePeer(on_message=on_message)
        remote_box["remote"] = remote
        settings = _settings()
        settings.settle_seconds = 0.0
        executor = Mock()
        executor.perform.return_value = "clicked (12, 34)"
        abort = Mock()
        abort.check = lambda: None
        abort.wait = lambda seconds: False
        abort.aborted = False
        capture = _Capture()
        agent = WebRTCAgent(
            settings,
            capture,
            executor,
            None,
            abort,
            None,
            signal=remote.signal,
            on_status=lambda kind, text: None,
        )
        try:
            result = agent.run("click the button")
            self.assertEqual(result, "Remote complete")
            executor.perform.assert_called_once()
            action = executor.perform.call_args.args[0]
            self.assertEqual(action["type"], "click")
            self.assertEqual((action["x"], action["y"]), (12, 34))
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["result"], "clicked (12, 34)")
            self.assertIn("confirmations", results[0]["telemetry"])
        finally:
            remote.close(agent.session._loop)
            agent.close()


class ScreenCaptureKitTests(unittest.TestCase):
    def test_screencapturekit_capture_delivers_live_frames(self):
        try:
            from screen import ScreenCapture
            from screen_capture_kit import open_screen_capture_kit

            base = ScreenCapture()
            sck = open_screen_capture_kit(base, fps=60.0)
        except Exception as exc:
            self.skipTest(f"ScreenCaptureKit unavailable: {exc}")
        try:
            self.assertEqual(sck.fps, 60.0)
            seq = 0
            frames = 0
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                frame = sck.read_bgra(seq, timeout=0.1)
                if frame is not None and frame.seq > seq:
                    seq = frame.seq
                    frames += 1
                    self.assertEqual(frame.width, sck.point_width)
                    self.assertEqual(frame.height, sck.point_height)
                    self.assertEqual(len(frame.data), frame.width * frame.height * 4)
            self.assertGreater(frames, 5)
            self.assertEqual(sck.errors, 0)
        finally:
            sck.close()
            base.close()


class WebRTCConfigTests(unittest.TestCase):
    def test_cli_flags_and_env_select_webrtc_mode(self):
        settings = Settings()
        args = skydive.parse_args(
            [
                "--webrtc",
                "https://signal.example/session",
                "--webrtc-token",
                "tok",
                "--webrtc-fps",
                "45",
                "--webrtc-bitrate",
                "5000000",
                "--no-composite-cursor",
                "--live-mic",
            ]
        )
        skydive.apply_cli(settings, args)
        self.assertEqual(settings.webrtc_url, "https://signal.example/session")
        self.assertEqual(settings.webrtc_token, "tok")
        self.assertEqual(settings.webrtc_fps, 45.0)
        self.assertEqual(settings.webrtc_bitrate, 5_000_000)
        self.assertFalse(settings.composite_cursor)
        self.assertFalse(settings.direct)
        self.assertTrue(settings.live_mic)

    def test_env_webrtc_settings_parse_and_clamp(self):
        env = {
            "SKYDIVE_WEBRTC_URL": "https://signal.example/session",
            "SKYDIVE_WEBRTC_TOKEN": "env-token",
            "SKYDIVE_WEBRTC_FPS": "120",
            "SKYDIVE_WEBRTC_BITRATE": "999999999",
            "SKYDIVE_WEBRTC_TICKET_TTL": "12",
            "SKYDIVE_COMPOSITE_CURSOR": "false",
            "SKYDIVE_WEBRTC_TELEMETRY": "off",
        }
        from unittest.mock import patch

        with patch.dict(os.environ, env, clear=False):
            settings = Settings.from_env()
        self.assertEqual(settings.webrtc_url, "https://signal.example/session")
        self.assertEqual(settings.webrtc_token, "env-token")
        self.assertEqual(settings.webrtc_fps, 60.0)
        self.assertEqual(settings.webrtc_bitrate, 12_000_000)
        self.assertEqual(settings.webrtc_ticket_ttl, 12.0)
        self.assertFalse(settings.composite_cursor)
        self.assertFalse(settings.webrtc_telemetry)


if __name__ == "__main__":
    unittest.main()
