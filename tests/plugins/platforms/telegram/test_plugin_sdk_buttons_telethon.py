"""Plugin SDK buttons (register_sdk_button) on the fork Telethon transport.

Upstream mounts TelegramButtons on a Bot API application; the fork's native
client is Telethon, which dispatches every matching handler, so taps route
through the adapter's _plugin_buttons registry from _on_callback_query.
"""

import asyncio
from types import SimpleNamespace

from gateway.platforms.plugin import TelegramButtons
from plugins.platforms.telegram.telethon_adapter import TelethonAdapter


class _Event:
    def __init__(self, data=b"vote:yes"):
        self.data = data
        self.chat_id = -100123
        self.sender_id = 42
        self.message_id = 7
        self.is_private = False
        self.is_channel = False
        self.sender = SimpleNamespace(first_name="Ada")
        self.answers = []

    async def answer(self, text=None, alert=False):
        self.answers.append(text)


def _adapter(authorized=True):
    adapter = object.__new__(TelethonAdapter)
    adapter._plugin_buttons = {}
    adapter._is_callback_user_authorized = lambda *args, **kwargs: authorized
    return adapter


def test_telethon_mount_registers_and_tap_answers_with_press_reply():
    presses = []

    async def press(tap):
        presses.append(tap)
        return f"voted {tap.payload}"

    adapter = _adapter()
    buttons = TelegramButtons("vote", press)
    # Native is a Telethon client (no Bot API handlers dict): mount via adapter.
    buttons(SimpleNamespace(), adapter)
    assert adapter._plugin_buttons["vote"] is buttons

    event = _Event()
    asyncio.run(adapter._on_callback_query(event))
    assert event.answers == ["voted yes"]
    [tap] = presses
    assert (tap.platform, tap.chat_id, tap.user_id, tap.payload, tap.message_id) == (
        "telegram", "-100123", "42", "yes", "7")


def test_telethon_tap_refuses_unauthorized_and_retired():
    async def press(tap):
        raise AssertionError("press must not run")

    adapter = _adapter(authorized=False)
    buttons = TelegramButtons("vote", press)
    buttons(SimpleNamespace(), adapter)
    event = _Event()
    asyncio.run(adapter._on_callback_query(event))
    assert event.answers == ["You are not allowed to use this button."]

    adapter = _adapter()
    buttons = TelegramButtons("vote", press)
    buttons(SimpleNamespace(), adapter)
    buttons.retire()
    event = _Event()
    asyncio.run(adapter._on_callback_query(event))
    assert event.answers == ["This button is no longer available."]


def test_button_handler_carries_callback_and_pattern():
    adapter = _adapter()
    handler = adapter.button_handler(lambda update, context: None, r"^vote:")
    assert handler.pattern == r"^vote:"
    assert callable(handler.callback)
