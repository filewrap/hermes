---
name: telegram-assistant-buttons
description: Press inline buttons via the assistant user account.
version: 1.0.0
author: Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [telegram, assistant, buttons, callback, user-account]
    category: messaging
    related_skills: [telegram-sessions, telegram-client]
---

# Telegram Assistant Buttons Skill

Pressing an inline callback button is a **user-account** operation
(`telethon.tl.functions.messages.GetBotCallbackAnswerRequest`,
installed Telethon layer 237). A bot account
cannot press buttons — not its own, not another bot's. Hermes therefore
does this through the saved assistant user session, the same session
Live Voice uses.

## When the tools exist

`assistant_press_button`, `assistant_read_chat`, and
`assistant_start_chat` are deferred tools. They appear only when the
assistant account is activated:

- a saved session: `TELEGRAM_ASSISTANT_SESSION_STRING`, or
  `voice/assistant.session` under the Hermes home (config
  `voice_live.assistant_session` / `assistant_session_string` overrides);
- `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` set on the host.

If those are missing, the tools do not appear in any request — that
absence is the state. Do not claim button pressing is available, and do
not improvise it through the gateway bot session. Activation is checked
again at call time, and the session must still be authorized; an
unauthorized session fails with a plain error and nothing is pressed.

## How to use

1. **Read first.** `assistant_read_chat` with the chat (username, id, or
   link the assistant account can see) returns recent messages with
   their buttons: text, callback data, URL. Never guess a button.
2. **Press by identity.** `assistant_press_button` with chat,
   message_id, and exactly one of button_text (exact), button_data, or
   button_index. The result carries the callback answer: alert flag,
   message text, optional URL.
3. **URL buttons are not opened.** A URL button returns its URL with
   `opened: false`. Open it only when the user asked for opening;
   otherwise report the URL.
4. **Start/run a bot.** `assistant_start_chat` sends `/start` (or a
   given text) as the assistant account, then read the chat for the
   reply and its buttons.

## Limits

- The assistant account only sees chats it is a member of / has opened.
  A chat it cannot see fails plainly; joining is a separate decision.
- Callback answers can be empty, an alert, or a URL — report what came
  back, do not invent a result screen. Read the chat again to see any
  edited message.
- One short-lived client per call: connect, act, disconnect. The
  gateway bot session is never touched by these tools.
