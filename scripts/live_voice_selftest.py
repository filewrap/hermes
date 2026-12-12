#!/usr/bin/env python3
"""End-to-end Gemini Live self-test for Hermes live voice.

Run on the host, inside the Hermes environment:

    python scripts/live_voice_selftest.py

Uses the host's existing GOOGLE_API_KEY / GEMINI_API_KEY (never prints
it), opens a real Gemini Live session with the exact setup live voice
uses (model, tool declaration, transcription, context compression),
sends one text turn asking for a spoken hello plus an ask_hermes tool
call, and reports plainly what came back: setup accepted, audio bytes,
transcript, tool call seen. Exit 0 only when setup + audio arrive.
No Telegram call is joined; this proves the Gemini hop end to end.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from plugins.platforms.telegram.live_voice.gemini_live import (  # noqa: E402
    GeminiLiveClient, GeminiLiveConfig, resolve_model,
)
from plugins.platforms.telegram.live_voice.manager import (  # noqa: E402
    _config, gemini_api_key, token_url,
)
from plugins.platforms.telegram.live_voice.prompt import (  # noqa: E402
    ASK_HERMES_DECLARATION, build_system_instruction, resolve_voice,
)

TIMEOUT_S = 30.0


async def main() -> int:
    cfg = _config()
    key = gemini_api_key(cfg)
    mint_url = token_url(cfg)
    if not key and not mint_url:
        print("FAIL: no GOOGLE_API_KEY / GEMINI_API_KEY on this host. "
              "Add a free AI Studio key as GOOGLE_API_KEY and re-run.")
        return 2
    seen = {"audio_bytes": 0, "transcript": "", "tool_calls": [],
            "pcm24k": bytearray(), "input_transcript": ""}

    async def on_tool_call(name: str, args: dict) -> str:
        seen["tool_calls"].append(name)
        return "Self-test answer from Hermes."

    client = GeminiLiveClient(
        GeminiLiveConfig(
            api_key=key,
            model=resolve_model(str(cfg.get("model") or "")),
            voice=resolve_voice(str(cfg.get("voice") or "")),
            system_instruction=build_system_instruction(""),
            tool_declaration=ASK_HERMES_DECLARATION,
            token_url=mint_url,
        ),
        on_tool_call,
    )
    try:
        await asyncio.wait_for(client.open(), TIMEOUT_S)
    except Exception as exc:  # health: allow BLE001 -- plain report, no key material
        print(f"FAIL: Gemini Live setup not accepted: {type(exc).__name__}: {exc}")
        return 1
    print(f"OK: setup accepted (model={client._config.model})")

    async def collect() -> None:
        async for event in client.events():
            if event.kind == "audio":
                seen["audio_bytes"] += len(event.pcm)
                seen["pcm24k"].extend(event.pcm)
            elif event.kind == "input_transcript":
                seen["input_transcript"] += event.text
            elif event.kind in ("output_transcript", "text"):
                seen["transcript"] += event.text

    task = asyncio.create_task(collect())
    await client.send_context(
        "Self-test: say hello out loud, then call ask_hermes with "
        "request 'self test' and speak its answer.")
    # clientContent with turnComplete=false only seeds context; force a
    # reply with a real user turn through the same socket helper.
    await client._send({"clientContent": {
        "turns": [{"role": "user", "parts": [{"text": "Hello, self-test please."}]}],
        "turnComplete": True,
    }})
    for _ in range(int(TIMEOUT_S * 10)):
        if seen["audio_bytes"] and seen["tool_calls"]:
            break
        await asyncio.sleep(0.1)
    # Audio-input proof: feed Gemini's own spoken hello back over
    # realtimeInput (the exact path call audio takes), 24k -> 16k,
    # paced in real time, then a silence tail so VAD closes the turn.
    # A transcript/reply here proves session setup hears speech; its
    # absence localizes the fault to setup, not call capture.
    from plugins.platforms.telegram.live_voice.audio import (
        gemini_to_call, call_to_gemini,
    )
    pcm16k = call_to_gemini(gemini_to_call(bytes(seen["pcm24k"])))
    print(f"feeding back {len(pcm16k)} bytes of 16k speech audio...")
    chunk = 320  # 10 ms at 16 kHz mono
    for i in range(0, len(pcm16k), chunk):
        await client.send_audio(pcm16k[i:i + chunk])
        await asyncio.sleep(0.01)
    for _ in range(200):  # 2 s silence tail
        await client.send_audio(b"\x00" * chunk)
        await asyncio.sleep(0.01)
    for _ in range(150):
        if seen["input_transcript"]:
            break
        await asyncio.sleep(0.1)
    task.cancel()
    await client.close()
    print(f"input_transcript={seen['input_transcript'][:120]!r}")
    print(f"audio_bytes={seen['audio_bytes']} "
          f"tool_calls={seen['tool_calls']} "
          f"transcript={seen['transcript'][:120]!r}")
    if seen["audio_bytes"]:
        print("PASS: Gemini Live answered with audio end to end.")
        return 0
    print("FAIL: setup accepted but no audio came back.")
    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
