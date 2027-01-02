"""Voice Note to Task (Telegram Beta): qualification, bundle state machine,
rendering, kanban frontend operations, and the runner intercept flow.

Off by default; while an ask is pending nothing from the sender auto-enters
the session, one press acts on the whole bundle, and a dedicated task is a
kanban card whose exact words stay beside the cleaned instruction.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from gateway.config import Platform
from gateway.run_voice_task import GatewayVoiceTaskMixin
from gateway.session import SessionSource
from gateway.voice_task import (
    BundleItem,
    PendingBundle,
    VoiceCard,
    amend_voice_task,
    apply_card_state,
    cancel_voice_task,
    clean_instruction,
    create_voice_task,
    qualifies,
    read_voice_task,
    render_ask_html,
    render_card_html,
    render_completion_text,
    resume_voice_task,
    set_desired_model,
    subscribe_voice_task,
    task_body,
    voice_note_task_enabled,
)

ON = {"platforms": {"telegram": {"voice_note_task": True}}}


def test_beta_off_by_default_and_telegram_only():
    assert voice_note_task_enabled(None, "telegram") is False
    assert voice_note_task_enabled({}, "telegram") is False
    assert voice_note_task_enabled(ON, "telegram") is True
    assert voice_note_task_enabled(ON, "discord") is False


def test_qualification_duration_and_dense_content():
    assert qualifies(10.0, "short") is True
    assert qualifies(30.0, "") is True  # long note, STT unavailable: owner decides
    assert qualifies(9.0, " ".join(["word"] * 30)) is True  # dense 9s note
    assert qualifies(6.0, "Fix the login redirect. Then run the full test suite "
                          "and report every failure you find.") is True
    assert qualifies(5.0, "ok thanks") is False
    assert qualifies(3.0, "") is False
    assert qualifies(None, "hi") is False


def _bundle(**kw):
    return PendingBundle(token="tok123", session_key="s1", chat_key="telegram:1:",
                         created_at=1000.0, **kw)


def test_bundle_holds_everything_and_timer_restarts():
    bundle = _bundle()
    bundle.add(BundleItem(kind="voice", exact="first note", message_id="1"), now=1000.0)
    assert bundle.deadline == 1030.0
    bundle.add(BundleItem(kind="voice", exact="short one", message_id="2"), now=1020.0)
    bundle.add(BundleItem(kind="text", exact="and this", message_id="3"), now=1025.0)
    assert bundle.deadline == 1055.0  # restarted from the last message
    assert bundle.exact_words == "first note\n\nshort one\n\nand this"
    assert bundle.last_message_id == "3"
    assert bundle.expired(now=1054.0) is False
    assert bundle.expired(now=1055.0) is True


def test_extend_offer_window_and_sixty_second_total():
    bundle = _bundle()
    bundle.add(BundleItem(kind="voice", exact="note"), now=1000.0)
    assert bundle.extend_offer_due(now=1010.0) is False
    assert bundle.extend_offer_due(now=1022.0) is True  # 20-25s window
    assert bundle.extend(now=1022.0) is True
    assert bundle.deadline == 1060.0  # 60 seconds total
    assert bundle.extend(now=1030.0) is False  # once only
    assert bundle.extend_offer_due(now=1055.0) is False


def test_ask_rendering_buttons_and_no_analogy_wording():
    bundle = _bundle(running_task_id="t-1")
    bundle.add(BundleItem(kind="voice", exact="fix the <b>thing</b>"), now=1000.0)
    html = render_ask_html(bundle, show_extend=True)
    assert "Dedicated task" in html and "Same session" in html
    assert "Add to running task" in html
    assert "Add 30 seconds more" in html
    assert "vt:tok123:task" in html and "vt:tok123:add" in html
    assert "&lt;b&gt;" in html  # exact words are data, escaped
    assert "train" not in html.lower() and "seat" not in html.lower()
    plain = render_ask_html(_bundle())
    assert "Add to running task" not in plain
    assert "Add 30 seconds more" not in plain


def test_card_rendering_badge_collapsibles_and_buttons():
    card = VoiceCard(task_id="t-9", token="ctok", session_key="s1",
                     chat_key="telegram:1:", title="Fix login",
                     exact_words="exact words here", cleaned="Fix the login.",
                     amendments=["also check signup"])
    html = render_card_html(card, status="running", live_state="Elapsed 1m 0s.")
    assert "Fix login" in html and "Running" in html
    assert "<details><summary>Exact words</summary>" in html
    assert "<details><summary>Cleaned instruction</summary>" in html
    assert "Amendment 1 (exact words)" in html
    assert "Cancel task" in html and "View result" in html
    done = render_card_html(card, status="done", result="All fixed.")
    assert "Done" in done and "Cancel task" not in done
    assert "<details><summary>Result</summary>" in done


def test_completion_text_full_result_and_task_end_line():
    text = render_completion_text(title="Fix login", status="done",
                                  result="x" * 5000, task_end_line="— Done: fix · 1m")
    assert "x" * 5000 in text  # unclipped
    assert text.endswith("— Done: fix · 1m")


def test_clean_instruction_aux_and_fallback():
    def caller(**kwargs):
        assert kwargs["task"] == "voice_task_clean"
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="Fix the login redirect."))])

    assert clean_instruction("um fix login", caller=caller) == "Fix the login redirect."

    def broken(**kwargs):
        raise RuntimeError("no provider")

    assert clean_instruction("um, fix the login redirect", caller=broken) == \
        "Fix the login redirect."


def test_task_body_keeps_exact_beside_cleaned():
    body = task_body(cleaned="Fix it.", exact="exact spoken words", origin="chat 1")
    assert "## Instruction (cleaned from voice note)\nFix it." in body
    assert "## Exact words\nexact spoken words" in body
    assert "amendment" in body.lower()


def test_kanban_frontend_operations(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_notify as kbn

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="42",
                           chat_type="dm", user_id="7")
    task_id = create_voice_task(title="Fix login", body="body", assignee="default",
                                idempotency_key="voice-task:test1")
    assert create_voice_task(title="Fix login", body="body", assignee="default",
                             idempotency_key="voice-task:test1") == task_id
    subscribe_voice_task(task_id=task_id, source=source,
                         metadata={"voice_task": True, "voice_message_id": "99"})
    amend_voice_task(task_id, "correction in exact words")
    state = read_voice_task(task_id)
    assert state["status"] in {"ready", "running", "todo"}
    assert "correction in exact words" in state["last_activity"]

    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        subs = kbn.list_notify_subs(conn, task_id)
        comments = kb.list_comments(conn, task_id)
    finally:
        conn.close()
    assert len(subs) == 1 and subs[0]["chat_id"] == "42"
    assert subs[0]["delivery_mode"] == "notify"
    assert any("correction in exact words" in c.body for c in comments)
    assert cancel_voice_task(task_id) is True
    assert read_voice_task(task_id)["status"] == "archived"


# -- runner intercept flow -----------------------------------------------------


class _FakeAdapter:
    def __init__(self):
        self.sent = []
        self.rich = []
        self.edits = []
        self._next_id = 500

    async def _send_rich_ui(self, source, text, markup, reply_to=None):
        self._next_id += 1
        self.rich.append({"text": text, "reply_to": reply_to, "id": self._next_id})
        return SimpleNamespace(id=self._next_id)

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append({"chat_id": chat_id, "content": content,
                          "reply_to": reply_to, "metadata": metadata})
        return SimpleNamespace(success=True, message_id="900")


class _FakeRunner(GatewayVoiceTaskMixin):
    def __init__(self, transcripts):
        self.adapter = _FakeAdapter()
        self.transcripts = transcripts  # message_id -> (exact, duration)
        self.turns = []

    def _voice_task_config(self):
        return ON

    def _delivery_adapter_for(self, source):
        return self.adapter

    def _thread_metadata_for_source(self, source, anchor):
        return None

    def _pending_event_audio_paths(self, event):
        return list(event.media_urls)

    async def _transcribe_pending_audio_event_once(self, event):
        exact, _duration = self.transcripts[event.message_id]
        return exact, [exact] if exact else []

    async def _voice_transcribe(self, event):
        return self.transcripts[event.message_id]

    async def _handle_message_impl(self, event):
        self.turns.append(event)
        return "turn reply"


def _event(message_id, *, text="", voice=False, reply_to=None):
    return SimpleNamespace(
        text=text, message_id=message_id, media_urls=["a.ogg"] if voice else [],
        media_types=["audio/ogg"] if voice else [], internal=False,
        allow_gateway_control=True, reply_to_message_id=reply_to,
        get_command=lambda: None)


def _source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="42",
                         chat_type="dm", user_id="7")


def test_intercept_holds_bundle_then_same_session_one_turn():
    async def run():
        runner = _FakeRunner({
            "1": ("fix the login redirect and run tests", 12.0),
            "2": ("short correction", 3.0),
        })
        source = _source()
        assert await runner._hm_voice_task_intercept(
            _event("1", voice=True), source, "s1") == ""
        # Short voice note and text while the ask is pending: held, not a turn.
        assert await runner._hm_voice_task_intercept(
            _event("2", voice=True), source, "s1") == ""
        assert await runner._hm_voice_task_intercept(
            _event("3", text="also check signup"), source, "s1") == ""
        assert runner.turns == []
        bundle = runner._voice_task_store().pending["s1"]
        assert len(bundle.items) == 3
        toast = await runner._hm_voice_task_callback(
            source, f"vt:{bundle.token}:same")
        from tests.waiting import async_wait_until
        await async_wait_until(lambda: len(runner.turns) == 1)
        assert toast == "Continuing in this session."
        assert len(runner.turns) == 1
        assert runner.turns[0].text == (
            "fix the login redirect and run tests\n\nshort correction\n\n"
            "also check signup")
        assert runner.adapter.sent[-1]["content"] == "turn reply"
        assert "s1" not in runner._voice_task_store().pending

    asyncio.run(run())


def test_intercept_short_note_passes_and_beta_off_passes():
    async def run():
        runner = _FakeRunner({"1": ("ok thanks", 3.0)})
        assert await runner._hm_voice_task_intercept(
            _event("1", voice=True), _source(), "s1") is None
        runner._voice_task_config = dict
        runner.transcripts["2"] = ("a very long instruction " * 5, 20.0)
        assert await runner._hm_voice_task_intercept(
            _event("2", voice=True), _source(), "s1") is None

    asyncio.run(run())


def test_dedicated_task_creates_card_and_correction_attaches(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()

    async def run():
        runner = _FakeRunner({
            "1": ("fix the login redirect and run the tests", 14.0),
            "2": ("no wait, signup not login", 3.0),
        })
        source = _source()
        assert await runner._hm_voice_task_intercept(
            _event("1", voice=True), source, "s1") == ""
        bundle = runner._voice_task_store().pending["s1"]
        toast = await runner._hm_voice_task_callback(
            source, f"vt:{bundle.token}:task")
        assert toast == "Dedicated task created."
        cards = list(runner._voice_task_store().cards.values())
        assert len(cards) == 1
        card = cards[0]
        assert card.exact_words == "fix the login redirect and run the tests"
        assert card.card_message_id
        # Short correction while the task runs: ask gains the third button,
        # and Add attaches the whole bundle as an amendment.
        assert await runner._hm_voice_task_intercept(
            _event("2", voice=True), source, "s1") == ""
        bundle2 = runner._voice_task_store().pending["s1"]
        assert bundle2.running_task_id == card.task_id
        toast = await runner._hm_voice_task_callback(
            source, f"vt:{bundle2.token}:add")
        assert toast == "Added to the running task."
        assert card.amendments == ["no wait, signup not login"]
        state = read_voice_task(card.task_id)
        assert "no wait, signup not login" in state["last_activity"]
        if card.poller:
            card.poller.cancel()

    asyncio.run(run())


# -- card progress / issues / model / resume ----------------------------------


def _card(**kw):
    kw.setdefault("task_id", "t-9")
    return VoiceCard(token="ctok", session_key="s1",
                     chat_key="telegram:42:", title="Fix login",
                     exact_words="exact words here", cleaned="Fix the login.",
                     **kw)


def test_running_badge_green_and_progress_issues_separate_blocks():
    card = _card(progress=["Worker started.", "Tests are running."],
                 issues=["Rate limited by provider — requeued."],
                 model="model-b", provider="prov", model_pending=True)
    html = render_card_html(card, status="running")
    assert 'style="success">Running</tg-button>' in html  # green Running badge
    assert "<b>Progress</b>" in html and "Tests are running." in html
    assert "<b>Issues</b>" in html and "Rate limited by provider" in html
    assert html.index("<b>Progress</b>") < html.index("<b>Issues</b>")
    assert "model-b" in html and "next turn boundary" in html
    assert "Resume task" not in html


def test_blocked_card_offers_resume_cancelled_and_done_do_not():
    card = _card()
    blocked = render_card_html(card, status="blocked")
    assert "Blocked" in blocked and "Resume task" in blocked
    assert "vt:ctok:resume" in blocked and "Cancel task" in blocked
    for status in ("done", "archived"):
        html = render_card_html(card, status=status)
        assert "Resume task" not in html and "Cancel task" not in html


def test_apply_card_state_progress_vs_issues_deduped():
    card = _card()
    state = {
        "status": "blocked", "model_override": "model-b",
        "provider_override": "prov", "current_step_key": "run-tests",
        "last_failure_error": "provider rate limit (429)",
        "events": [
            {"id": 1, "kind": "spawned", "payload": {}},
            {"id": 2, "kind": "heartbeat", "payload": {"note": "editing login.py"}},
            {"id": 3, "kind": "rate_limited", "payload": {"error": "429 quota"}},
            {"id": 4, "kind": "blocked",
             "payload": {"reason": "needs the staging password", "kind": "needs_input"}},
            {"id": 5, "kind": "commented", "payload": {}},
        ],
        "comments": [
            {"id": 1, "author": "default", "body": "Login fix drafted; running tests."},
            {"id": 2, "author": "voice-note-task",
             "body": "Amendment from the originating chat (exact words):\n\nsignup too"},
        ],
    }
    apply_card_state(card, state)
    apply_card_state(card, state)  # a second poll must not duplicate lines
    assert any("editing login.py" in line for line in card.progress)
    assert any("Login fix drafted" in line for line in card.progress)
    assert not any("429" in line for line in card.progress)
    assert any("429" in line for line in card.issues)
    assert any("staging password" in line for line in card.issues)
    assert len(card.progress) == len(set(card.progress))
    assert len(card.issues) == len(set(card.issues))
    assert card.status == "blocked" and card.model == "model-b"


def test_desired_model_persisted_and_resume_same_card_last_step(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()
    task_id = create_voice_task(title="Fix login", body="body", assignee="default",
                                idempotency_key="voice-task:resume1")
    assert set_desired_model(task_id, "model-b", "prov") is True
    state = read_voice_task(task_id)
    assert state["model_override"] == "model-b"
    assert state["provider_override"] == "prov"

    conn = kbc.connect()
    try:
        assert kb.block_task(conn, task_id, reason="rate limited", kind="transient")
    finally:
        conn.close()
    assert read_voice_task(task_id)["status"] == "blocked"

    assert resume_voice_task(task_id, model="model-c", provider="prov",
                             last_step="run-tests") is True
    state = read_voice_task(task_id)
    assert state["status"] in {"ready", "todo"}
    assert state["model_override"] == "model-c"  # chosen model on resume
    conn = kbc.connect()
    try:
        comments = kb.list_comments(conn, task_id)
    finally:
        conn.close()
    assert any("Resume" in c.body and "run-tests" in c.body
               and "model-c" in c.body for c in comments)

    # Cancel is final: a cancelled card never resumes.
    assert cancel_voice_task(task_id) is True
    assert resume_voice_task(task_id, model="model-c", provider="prov",
                             last_step="run-tests") is False
    assert read_voice_task(task_id)["status"] == "archived"


def test_model_change_on_running_card_saved_with_progress_line(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()

    async def run():
        runner = _FakeRunner({})
        runner._session_model_overrides = {
            "s1": {"model": "model-b", "provider": "prov"}}
        task_id = create_voice_task(title="Fix login", body="body",
                                    assignee="default",
                                    idempotency_key="voice-task:model1")
        conn = kbc.connect()
        try:
            assert kb.claim_task(conn, task_id) is not None  # now running
        finally:
            conn.close()
        card = _card(task_id=task_id, model="model-a", provider="prov",
                     card_message_id="501", source=_source())
        runner._voice_task_store().register_card(card)
        await runner._voice_sync_card(card)
        # Desired model is durable on the card: the worker/dispatcher reads
        # it at the next turn boundary (next dispatch), context on the card.
        assert read_voice_task(task_id)["model_override"] == "model-b"
        assert card.model == "model-b" and card.model_pending is True
        assert any("model-a" in line and "model-b" in line
                   for line in card.progress)
        # A second sync with no further change adds no duplicate line.
        lines = list(card.progress)
        await runner._voice_sync_card(card)
        assert [l for l in card.progress if "model-b" in l] == \
            [l for l in lines if "model-b" in l]

    asyncio.run(run())


def test_resume_callback_and_cancel_is_final(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()

    async def run():
        runner = _FakeRunner({})
        runner._session_model_overrides = {
            "s1": {"model": "model-c", "provider": "prov"}}
        task_id = create_voice_task(title="Fix login", body="body",
                                    assignee="default",
                                    idempotency_key="voice-task:resume2")
        card = _card(task_id=task_id, model="model-a", provider="prov",
                     card_message_id="501", source=_source(),
                     progress=["Drafted the fix."])
        runner._voice_task_store().register_card(card)
        conn = kbc.connect()
        try:
            assert kb.block_task(conn, task_id, reason="stuck", kind="needs_input")
        finally:
            conn.close()
        toast = await runner._hm_voice_task_callback(_source(), "vt:ctok:resume")
        assert "esumed" in toast
        state = read_voice_task(task_id)
        assert state["status"] in {"ready", "todo"}
        assert state["model_override"] == "model-c"
        assert card.finished is False
        assert any("Resumed" in line for line in card.progress)
        if card.poller:
            card.poller.cancel()

        toast = await runner._hm_voice_task_callback(_source(), "vt:ctok:cancel")
        assert "cancelled" in toast.lower()
        assert read_voice_task(task_id)["status"] == "archived"
        toast = await runner._hm_voice_task_callback(_source(), "vt:ctok:resume")
        assert "final" in toast.lower()
        assert read_voice_task(task_id)["status"] == "archived"

    asyncio.run(run())
