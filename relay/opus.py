"""Opus <-> PCM, so the slow link only ever carries Opus.

Phone -> relay : Opus packets (WebCodecs AudioEncoder, 16 kHz mono, ~20 kbps)
relay -> Live  : raw 16-bit PCM, 16 kHz, little-endian   (what the Live API takes)
Live  -> relay : raw 16-bit PCM, 24 kHz, little-endian   (what the Live API returns)
relay -> phone : Opus packets, 24 kHz mono, 20 ms frames (WebCodecs AudioDecoder)

Math for the talk: 16,000 samples/s x 16 bits = 256 kbps of raw PCM upstream,
vs roughly 16-24 kbps of Opus.
"""
from __future__ import annotations

import av
import numpy as np


class OpusDecoder:
    """Opus packets from the phone -> PCM16 @ 16 kHz for the Live API."""

    def __init__(self, out_rate: int = 16000):
        self.ctx = av.CodecContext.create("opus", "r")
        self.ctx.sample_rate = 48000
        self.ctx.layout = "mono"
        self.resampler = av.AudioResampler(format="s16", layout="mono", rate=out_rate)

    def decode(self, packet: bytes) -> bytes:
        out = bytearray()
        for frame in self.ctx.decode(av.Packet(packet)):
            for rf in self.resampler.resample(frame):
                out += rf.to_ndarray().astype("<i2").tobytes()
        return bytes(out)


class OpusEncoder:
    """PCM16 @ 24 kHz from the Live API -> 20 ms Opus packets for the phone."""

    def __init__(self, rate: int = 24000, bitrate: int = 24000):
        self.rate = rate
        self.frame_samples = rate // 50          # 20 ms
        self.ctx = av.CodecContext.create("libopus", "w")
        self.ctx.sample_rate = rate
        self.ctx.layout = "mono"
        self.ctx.format = "s16"
        self.ctx.bit_rate = bitrate
        self.ctx.options = {"application": "voip", "frame_duration": "20"}
        self._buf = bytearray()
        self._pts = 0

    def encode(self, pcm: bytes) -> list[bytes]:
        self._buf += pcm
        packets: list[bytes] = []
        nbytes = self.frame_samples * 2
        while len(self._buf) >= nbytes:
            chunk, self._buf = bytes(self._buf[:nbytes]), self._buf[nbytes:]
            packets += self._encode_frame(chunk)
        return packets

    def flush_partial(self) -> list[bytes]:
        """Pad and send whatever is left at the end of a model turn."""
        if not self._buf:
            return []
        chunk = bytes(self._buf) + b"\x00" * (self.frame_samples * 2 - len(self._buf))
        self._buf = bytearray()
        return self._encode_frame(chunk)

    def reset(self) -> None:
        """Barge-in: drop anything half-encoded."""
        self._buf = bytearray()

    def _encode_frame(self, chunk: bytes) -> list[bytes]:
        arr = np.frombuffer(chunk, dtype="<i2").reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
        frame.sample_rate = self.rate
        frame.pts = self._pts
        self._pts += self.frame_samples
        return [bytes(p) for p in self.ctx.encode(frame)]
