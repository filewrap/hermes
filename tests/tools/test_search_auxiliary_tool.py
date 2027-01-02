"""Auxiliary search sub-requests carry the shared custom search prompt."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from gateway.search_prompt import SEARCH_CUSTOM_PROMPT
from tools.search_auxiliary_tool import search_auxiliary


def _resp(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def test_auxiliary_request_carries_custom_prompt():
    captured = {}

    def fake_call_llm(**kw):
        captured.update(kw)
        return _resp("cited answer")

    with patch("agent.auxiliary_client.call_llm", fake_call_llm):
        out = json.loads(search_auxiliary(question="q?", evidence="source text"))
    assert out["answer"] == "cited answer"
    assert captured["task"] == "search"
    assert captured["messages"][0] == {"role": "system", "content": SEARCH_CUSTOM_PROMPT}
    assert "source text" in captured["messages"][1]["content"]


def test_empty_question_refused():
    out = json.loads(search_auxiliary(question="  "))
    assert out["status"] == "invalid"
