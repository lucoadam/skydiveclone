"""Local filters for Gemini Live. No media is persisted."""

from array import array
from collections import deque

from PIL import ImageChops


class FrameFilter:
    """Skip exact duplicates until a refresh is due. Never ignore a small changed region."""

    def __init__(self, refresh=15.0):
        self.refresh = refresh
        self.last_sent = None
        self.last_time = None

    def accept(self, frame, now, force=False):
        previous = self.last_sent
        if (
            not force
            and previous is not None
            and now - self.last_time < self.refresh
            and previous.size == frame.size
            and previous.mode == frame.mode
            and not ImageChops.difference(previous, frame).getbbox(alpha_only=False)
        ):
            return False
        # Captures hand us a newly allocated RGB image. Only the most recent is kept.
        self.last_sent = frame
        self.last_time = now
        return True


class AudioGate:
    """Filter 100 ms, mono 16-bit PCM blocks with pre-roll and trailing silence."""

    def __init__(self, threshold=100):
        self.threshold = threshold
        self.pending = deque(maxlen=2)
        self.tail = 0

    def feed(self, chunk):
        """Return (audio blocks to transmit, end-of-speech signal)."""
        samples = array("h", chunk)
        if samples and sum(n * n for n in samples) >= len(samples) * self.threshold**2:
            self.tail = 5
            blocks = [*self.pending, chunk]
            self.pending.clear()
            return blocks, False
        if self.tail:
            self.tail -= 1
            return [chunk], self.tail == 0
        self.pending.append(chunk)
        return [], False

    def reset(self):
        active = self.tail > 0
        self.tail = 0
        self.pending.clear()
        return active
