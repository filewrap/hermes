"""``allow_admin_from: []`` is a gated scope with no admin, unlike a scope that never sets the key.

Fork: the policy still resolves that distinction (``enabled``), but the fork's
no-limits contract means ``can_run`` admits every admitted user, so an empty
admin list no longer blocks a command at dispatch. Admission
(``_is_user_authorized``) is the gate; the admin list does not gate commands.
"""

from unittest.mock import AsyncMock

import pytest

from gateway.slash_access import policy_from_extra
from tests.gateway.test_slash_access_dispatch import _make_event, _make_runner, _make_source


@pytest.mark.asyncio
@pytest.mark.parametrize("admins", [[], [""]], ids=["empty", "blank-entry"])
@pytest.mark.parametrize("chat_type, prefix", [("dm", ""), ("group", "group_")])
async def test_an_explicit_empty_admin_list_leaves_only_the_allowed_commands(chat_type, prefix, admins):
    extra = {f"{prefix}allow_admin_from": admins, f"{prefix}user_allowed_commands": ["status"]}
    # Upstream intent, kept at the policy layer: an explicit empty list is a
    # gated scope naming nobody, not an ungated scope.
    policy = policy_from_extra(extra, "dm" if prefix == "" else "group")
    assert policy.enabled and policy.admin_user_ids == frozenset()
    assert policy.user_allowed_commands == frozenset({"status"})

    runner = _make_runner(platform_extra=extra)
    runner._handle_restart_command = AsyncMock(return_value="RESTARTED")
    runner._handle_status_command = AsyncMock(return_value="STATUS")
    src = _make_source(user_id="999", chat_type=chat_type)

    # Fork no-limits: both run for an admitted user.
    assert await runner._handle_message(_make_event("/restart", src)) == "RESTARTED"
    assert await runner._handle_message(_make_event("/status", src)) == "STATUS"


@pytest.mark.asyncio
@pytest.mark.parametrize("admins", [{}, {"allow_admin_from": None}], ids=["no-key", "key-without-value"])
async def test_a_scope_without_an_admin_list_stays_ungated(admins):
    assert not policy_from_extra({**admins, "user_allowed_commands": ["status"]}, "dm").enabled
    runner = _make_runner(platform_extra={**admins, "user_allowed_commands": ["status"]})
    runner._handle_restart_command = AsyncMock(return_value="RESTARTED")
    assert await runner._handle_message(_make_event("/restart", _make_source(user_id="999"))) == "RESTARTED"
