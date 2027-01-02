"""Auxiliary search sub-requests (owner design 2026-12-27).

Search work that does not need the main turn — query planning, gap and
contradiction checks over already-retrieved sources, cited synthesis of
supplied evidence — goes through the auxiliary caller with the shared
custom search prompt (gateway/search_prompt.py) as its system prompt:
multi-round search discipline, open sources, cross-check, cited answers,
how to answer. The auxiliary request itself has no tools; it works only
on the question and evidence supplied, and must say plainly what still
needs a real web_search/web_extract round instead of inventing sources.
"""

import logging
from typing import Any

from tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


def search_auxiliary(question: Any = None, evidence: Any = None) -> str:
    question = str(question or "").strip()
    if not question:
        return tool_error("search_auxiliary needs a question", status="invalid")
    evidence = str(evidence or "").strip()
    from gateway.search_prompt import SEARCH_CUSTOM_PROMPT

    user = question
    if evidence:
        user += "\n\nEvidence already retrieved (cite only this; name any gap that needs another search round):\n" + evidence
    messages = [
        {"role": "system", "content": SEARCH_CUSTOM_PROMPT},
        {"role": "user", "content": user},
    ]
    try:
        from agent.auxiliary_client import call_llm
        from agent.auxiliary_unavailable import AuxiliaryClientUnavailable
    except Exception as exc:  # pragma: no cover - import failure
        logger.debug("search_auxiliary: auxiliary client import failed", exc_info=True)
        return tool_error(f"auxiliary client unavailable: {exc}", status="unavailable")
    try:
        resp = call_llm(task="search", messages=messages)
    except AuxiliaryClientUnavailable as exc:
        return tool_error(f"auxiliary search unavailable: {exc}", status="unavailable")
    except Exception as exc:
        logger.info("search_auxiliary call failed: %s", exc, exc_info=True)
        return tool_error(f"auxiliary search call failed: {type(exc).__name__}: {exc}",
                          status="unavailable")
    try:
        text = resp.choices[0].message.content or ""
    except Exception:
        text = ""
    if not text.strip():
        return tool_error("auxiliary search returned no text", status="unavailable")
    return tool_result({"status": "ok", "answer": text})


SEARCH_AUXILIARY_SCHEMA = {
    "name": "search_auxiliary",
    "description": (
        "Run a search sub-request on the auxiliary model. "
        "It uses the shared custom search prompt (multi-round discipline, open "
        "sources, cross-check, cited answers). Use for query planning, "
        "gap/contradiction checks, or cited "
        "synthesis over evidence you already retrieved. "
        "The auxiliary request has no tools and sees only the question and evidence "
        "you pass; it names gaps needing another real search round instead of "
        "inventing sources."),
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["question"],
        "properties": {
            "question": {"type": "string",
                         "description": "The search sub-question to plan, check, or answer."},
            "evidence": {"type": "string",
                         "description": "Already-retrieved source text/links to work from, if any."},
        },
    },
}

registry.register(
    name="search_auxiliary",
    toolset="web",
    schema=SEARCH_AUXILIARY_SCHEMA,
    handler=lambda args, **kw: search_auxiliary(
        question=args.get("question"), evidence=args.get("evidence")),
    emoji="🔎")
