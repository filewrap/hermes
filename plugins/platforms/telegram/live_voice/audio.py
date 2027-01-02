"""PCM conversion for live voice: VC boundary <-> Gemini Live rates.

The ntgcalls raw path delivers and expects 16-bit little-endian PCM at
48 kHz stereo in 10 ms frames. Gemini Live takes 16 kHz mono in and
returns 24 kHz mono out. Pure stdlib linear interpolation (Parlay used
numpy; speech at these rates does not need it, and Hermes must not
gain a hard dependency for this).
"""
from __future__ import annotations

import array
import sys

CALL_RATE = 48_000
CALL_CHANNELS = 2
FRAME_MS = 10
SAMPLE_WIDTH = 2
CALL_FRAME_BYTES = (CALL_RATE * FRAME_MS // 1000) * CALL_CHANNELS * SAMPLE_WIDTH
GEMINI_INPUT_RATE = 16_000
GEMINI_OUTPUT_RATE = 24_000


def _decode(pcm: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _encode(samples: list[int]) -> bytes:
    out = array.array("h", [max(-32768, min(32767, s)) for s in samples])
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _resample(mono: list[float], src_rate: int, dst_rate: int) -> list[int]:
    if not mono:
        return []
    dst_n = round(len(mono) / src_rate * dst_rate)
    if dst_n <= 0:
        return []
    step = (len(mono) - 1) / max(dst_n - 1, 1)
    out: list[int] = []
    for i in range(dst_n):
        pos = i * step
        lo = int(pos)
        hi = min(lo + 1, len(mono) - 1)
        frac = pos - lo
        out.append(round(mono[lo] * (1 - frac) + mono[hi] * frac))
    return out


def pcm_level(pcm: bytes) -> tuple[int, int]:
    """(peak, rms) of 16-bit PCM; diagnostics only, never content."""
    samples = _decode(pcm)
    if not samples:
        return 0, 0
    peak = max(abs(s) for s in samples)
    rms = int((sum(s * s for s in samples) / len(samples)) ** 0.5)
    return peak, rms


def call_to_gemini(pcm: bytes) -> bytes:
    """48 kHz stereo VC frame -> 16 kHz mono for Gemini input."""
    samples = _decode(pcm)
    mono = [(samples[i] + samples[i + 1]) / 2
            for i in range(0, len(samples) - 1, CALL_CHANNELS)]
    return _encode(_resample(mono, CALL_RATE, GEMINI_INPUT_RATE))


def gemini_to_call(pcm: bytes) -> bytes:
    """24 kHz mono Gemini output -> 48 kHz stereo for the VC."""
    mono = [float(s) for s in _decode(pcm)]
    up = _resample(mono, GEMINI_OUTPUT_RATE, CALL_RATE)
    stereo: list[int] = []
    for sample in up:
        stereo.extend((sample, sample))
    return _encode(stereo)
