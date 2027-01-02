"""Canonicalize a user-sent custom-provider base URL into (base, api_mode).

The add-custom flow accepts whatever endpoint shape the user pastes —
OpenAI-style, Anthropic-style, Gemini-style, beta variants, or a full
endpoint URL — and stores the resolved base plus the transport mode that
makes both model listing and chat work against it. Detection is by host
and path suffix only; a shape that cannot be classified returns
``api_mode=None`` with a plain ``problem`` instead of a broken entry.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

_SUFFIX_MODES = (
    ("/chat/completions", "chat_completions"),
    ("/responses", "codex_responses"),
    ("/messages", "anthropic_messages"),
)
_GENERATE_RE = re.compile(
    r"/models/[^/]+:(?:stream)?[gG]enerateContent$")
_GEMINI_VERSION_RE = re.compile(r"^/(v1|v1beta|v1alpha|v1beta1)(?:/|$)")


@dataclass(frozen=True)
class CanonicalEndpoint:
    base_url: str
    api_mode: str | None
    problem: str = ""


def canonicalize_custom_endpoint(url: str) -> CanonicalEndpoint:
    raw = str(url or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.rstrip("/")
    if parsed.scheme not in {"http", "https"} or not host:
        return CanonicalEndpoint(raw, None,
                                 "Enter a full http(s) endpoint URL.")
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))

    # Gemini native shapes route through Google's OpenAI-compatible
    # surface, which listing (Bearer /models) and chat both speak.
    if host == "generativelanguage.googleapis.com":
        version_match = _GEMINI_VERSION_RE.match(path + "/")
        version = version_match.group(1) if version_match else "v1beta"
        return CanonicalEndpoint(
            f"https://{host}/{version}/openai", "chat_completions")
    if host.endswith("aiplatform.googleapis.com"):
        if "/openapi" in path:
            return CanonicalEndpoint(origin + path, "chat_completions")
        return CanonicalEndpoint(
            raw, None,
            "This Vertex AI URL has no OpenAI-compatible endpoint in it. "
            "Send the endpoint URL ending in /openapi, or a different "
            "provider URL.")

    mode = None
    for suffix, suffix_mode in _SUFFIX_MODES:
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            mode = suffix_mode
            break
    if _GENERATE_RE.search(path):
        path = _GENERATE_RE.sub("", path)
        mode = "chat_completions"

    if host == "api.anthropic.com":
        return CanonicalEndpoint(origin, "anthropic_messages")
    if path.endswith("/anthropic") or path.endswith("/anthropic/v1"):
        return CanonicalEndpoint(origin + path, "anthropic_messages")
    if host in {"api.openai.com", "api.x.ai"} and mode is None:
        base_path = path or "/v1"
        return CanonicalEndpoint(origin + base_path, "codex_responses")
    return CanonicalEndpoint(origin + path, mode or "chat_completions")
