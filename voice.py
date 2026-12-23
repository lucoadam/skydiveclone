"""Push-to-talk microphone input using OpenAI speech-to-text transcription."""

from __future__ import annotations

import io
import wave


def record_push_to_talk(
    prompt: str = "🎤 Press Enter to record, Enter again to stop",
    max_seconds: float = 120.0,
) -> bytes | None:
    """Record mono 16 kHz WAV until Enter is pressed again. Returns WAV bytes."""
    try:
        import sounddevice as sd
    except Exception as exc:
        print(f"[voice] sounddevice unavailable: {exc}")
        return None

    try:
        input(prompt + "... ")
    except (EOFError, KeyboardInterrupt):
        return None

    sample_rate = 16000
    frames: list[bytes] = []

    def callback(indata, frame_count, time_info, status) -> None:
        frames.append(bytes(indata))

    stream = None
    try:
        stream = sd.InputStream(
            samplerate=sample_rate, channels=1, dtype="int16", callback=callback
        )
        stream.start()
        print("   recording... press Enter to stop")
        input()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"[voice] microphone error: {exc}")
        return None
    finally:
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    data = b"".join(frames)
    if len(data) < sample_rate:  # < ~0.5 s of audio
        print("[voice] recording too short")
        return None
    max_bytes = int(max_seconds * sample_rate * 2)
    data = data[:max_bytes]

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(data)
    return buf.getvalue()


def transcribe(client, wav_bytes: bytes, model: str) -> str:
    response = client.audio.transcriptions.create(
        model=model,
        file=("speech.wav", wav_bytes, "audio/wav"),
    )
    text = getattr(response, "text", None)
    if text is None:
        text = str(response)
    return text.strip()
