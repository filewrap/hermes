#!/usr/bin/env python3
"""Measure the local (no-Gemini) voice pipeline services on the box.

Benchmarks the two services the local Live Voice route depends on:

  * ASR (sherpa-onnx service): POSTs the PCM from a WAV file to
    ``<asr-url>/transcribe`` and times it.
  * TTS (Piper service): POSTs text as JSON to ``<tts-url>/synthesize``
    and times it.

For each, it reports elapsed wall time, the audio duration involved,
and the real-time factor (RTF = elapsed / audio duration; below 1.0
means faster than real time for that clip). It also sums a simple
turn-latency estimate: VAD silence threshold + ASR time + TTS time.

This script only measures. It does not claim the pipeline works, does
not judge transcript or voice quality, and its latency sum excludes
LLM reply time, which is unmeasured. Numbers describe this run, on
this box, with the clip and text given — nothing more.

Standard library only. Examples:

    python3 measure_voice_pipeline.py \
        --asr-url http://127.0.0.1:8001 \
        --tts-url http://127.0.0.1:8002 \
        --wav sample.wav \
        --text "Namaste, aaj ka mausam kaisa hai?"

    # Full endpoint URLs are also accepted:
    python3 measure_voice_pipeline.py \
        --asr-url http://127.0.0.1:8001/transcribe \
        --tts-url http://127.0.0.1:8002/synthesize --wav sample.wav

Output is JSON on stdout. Errors are plain text on stderr plus an
``errors`` list in the JSON; exit code is 0 only if every requested
measurement succeeded.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import wave

ASR_SAMPLE_RATE = 16000  # contract: PCM16, 16 kHz, mono
DEFAULT_TEXT = "Namaste, aaj ka mausam kaisa hai?"
DEFAULT_SILENCE_MS = 700


def endpoint(url: str, path: str) -> str:
    """Accept a base URL or a full endpoint URL; return the endpoint."""
    url = url.rstrip("/")
    if url.endswith(path):
        return url
    return url + path


def post(url: str, body: bytes, content_type: str, timeout: float):
    """POST bytes; return (elapsed_s, headers, response_body)."""
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    start = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        headers = resp.headers
    return time.perf_counter() - start, headers, data


def read_wav_pcm(path: str) -> tuple[bytes, float]:
    """Read a WAV file; return (PCM bytes, duration_s).

    The ASR contract is PCM16 16 kHz mono, so anything else is a plain
    error rather than a silent resample this script cannot do.
    """
    try:
        with wave.open(path, "rb") as wav:
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            frames = wav.getnframes()
            pcm = wav.readframes(frames)
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError(f"cannot read WAV file {path!r}: {exc}") from exc
    if width != 2 or channels != 1 or rate != ASR_SAMPLE_RATE:
        raise ValueError(
            f"{path!r} is {width * 8}-bit, {channels} channel(s), {rate} Hz; "
            f"the ASR contract needs PCM16, mono, {ASR_SAMPLE_RATE} Hz. "
            "Convert the clip first, then measure again."
        )
    if frames == 0:
        raise ValueError(f"{path!r} contains no audio frames.")
    return pcm, frames / rate


def measure_asr(asr_url: str, wav_path: str, timeout: float) -> dict:
    pcm, duration_s = read_wav_pcm(wav_path)
    url = endpoint(asr_url, "/transcribe")
    elapsed, _headers, data = post(url, pcm, "application/octet-stream", timeout)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"ASR service at {url} did not return JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict) or "text" not in payload:
        raise ValueError(
            f"ASR service at {url} returned JSON without a 'text' field: "
            f"{str(payload)[:200]}"
        )
    return {
        "url": url,
        "wav": wav_path,
        "audio_duration_s": round(duration_s, 3),
        "elapsed_s": round(elapsed, 3),
        "rtf": round(elapsed / duration_s, 3),
        "transcript": payload["text"],
    }


def measure_tts(tts_url: str, text: str, timeout: float) -> dict:
    url = endpoint(tts_url, "/synthesize")
    body = json.dumps({"text": text}).encode("utf-8")
    elapsed, headers, data = post(url, body, "application/json", timeout)
    rate_header = headers.get("X-Sample-Rate")
    if rate_header is None:
        raise ValueError(
            f"TTS service at {url} returned no X-Sample-Rate header; "
            "audio duration cannot be computed."
        )
    try:
        sample_rate = int(rate_header)
    except ValueError as exc:
        raise ValueError(
            f"TTS service at {url} returned X-Sample-Rate "
            f"{rate_header!r}, which is not an integer."
        ) from exc
    if sample_rate <= 0:
        raise ValueError(
            f"TTS service at {url} returned X-Sample-Rate {sample_rate}."
        )
    if len(data) == 0 or len(data) % 2 != 0:
        raise ValueError(
            f"TTS service at {url} returned {len(data)} bytes; "
            "expected non-empty PCM16 (an even byte count)."
        )
    duration_s = (len(data) // 2) / sample_rate
    return {
        "url": url,
        "text": text,
        "text_chars": len(text),
        "sample_rate": sample_rate,
        "audio_bytes": len(data),
        "audio_duration_s": round(duration_s, 3),
        "elapsed_s": round(elapsed, 3),
        "rtf": round(elapsed / duration_s, 3),
    }


def describe_http_error(service: str, url: str, exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace").strip()[:200]
        except Exception:
            pass
        return (
            f"{service} service at {url} returned HTTP {exc.code} "
            f"{exc.reason}" + (f": {detail}" if detail else "")
        )
    if isinstance(exc, urllib.error.URLError):
        return (
            f"cannot reach {service} service at {url}: {exc.reason}. "
            "Is the service running?"
        )
    if isinstance(exc, TimeoutError):
        return f"{service} service at {url} did not answer in time."
    return f"{service} measurement failed: {exc}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Benchmark the local voice pipeline ASR and TTS services. "
            "Measures only; claims nothing about quality or live calls."
        )
    )
    parser.add_argument(
        "--asr-url",
        help="ASR service base URL or full /transcribe URL",
    )
    parser.add_argument(
        "--tts-url",
        help="TTS service base URL or full /synthesize URL",
    )
    parser.add_argument(
        "--wav",
        help="PCM16 16 kHz mono WAV clip to send to ASR (required with --asr-url)",
    )
    parser.add_argument(
        "--text",
        default=DEFAULT_TEXT,
        help=f"text to send to TTS (default: {DEFAULT_TEXT!r})",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=DEFAULT_SILENCE_MS,
        help=(
            "VAD trailing-silence threshold in ms, added into the "
            f"latency sum (default: {DEFAULT_SILENCE_MS})"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="per-request timeout in seconds (default: 60)",
    )
    args = parser.parse_args(argv)

    if not args.asr_url and not args.tts_url:
        parser.error("give at least one of --asr-url and --tts-url")
    if args.asr_url and not args.wav:
        parser.error("--wav is required with --asr-url")
    if args.silence_ms < 0:
        parser.error("--silence-ms cannot be negative")
    if not args.text.strip():
        parser.error("--text cannot be empty")

    result: dict = {
        "silence_ms": args.silence_ms,
        "asr": None,
        "tts": None,
        "latency_estimate_s": None,
        "errors": [],
        "notes": [
            "Measurement of this run only; no claim about transcript "
            "or voice quality, or about live-call behaviour.",
            "Latency estimate = silence threshold + ASR elapsed + TTS "
            "elapsed. LLM reply time is not included and is unmeasured.",
        ],
    }

    if args.asr_url:
        try:
            result["asr"] = measure_asr(args.asr_url, args.wav, args.timeout)
        except (ValueError, urllib.error.URLError, TimeoutError) as exc:
            url = endpoint(args.asr_url, "/transcribe")
            msg = (
                str(exc)
                if isinstance(exc, ValueError)
                else describe_http_error("ASR", url, exc)
            )
            result["errors"].append(msg)
            print(f"error: {msg}", file=sys.stderr)

    if args.tts_url:
        try:
            result["tts"] = measure_tts(args.tts_url, args.text, args.timeout)
        except (ValueError, urllib.error.URLError, TimeoutError) as exc:
            url = endpoint(args.tts_url, "/synthesize")
            msg = (
                str(exc)
                if isinstance(exc, ValueError)
                else describe_http_error("TTS", url, exc)
            )
            result["errors"].append(msg)
            print(f"error: {msg}", file=sys.stderr)

    if result["asr"] and result["tts"]:
        total = (
            args.silence_ms / 1000.0
            + result["asr"]["elapsed_s"]
            + result["tts"]["elapsed_s"]
        )
        result["latency_estimate_s"] = {
            "silence_s": round(args.silence_ms / 1000.0, 3),
            "asr_s": result["asr"]["elapsed_s"],
            "tts_s": result["tts"]["elapsed_s"],
            "llm_s": None,
            "total_without_llm_s": round(total, 3),
        }

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if not result["errors"] else 1


if __name__ == "__main__":
    sys.exit(main())
