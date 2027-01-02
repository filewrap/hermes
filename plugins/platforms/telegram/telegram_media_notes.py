"""Message-type notes for inbound Telegram media that is not a file.

Polls, locations, contacts, dice, games, invoices and friends carry
their meaning in the media object, not in text — and a media-only
message used to produce no turn at all. Each note names the thing in
plain words with the fields that matter. Unknown media is described
by its type name, never as "unsupported".
"""

from __future__ import annotations

from typing import Any

from agent.context_references import inert_references

from .telegram_buttons import append_buttons_notes
from .telegram_entities import render_text_with_entities


def _text(value: Any) -> str:
    """TextWithEntities or plain string, formatting rendered."""
    if value is None:
        return ""
    raw = getattr(value, "text", None)
    if isinstance(raw, str):
        return render_text_with_entities(raw, getattr(value, "entities", None) or [])
    return str(value)


def _duration(seconds: Any) -> str:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return ""
    return f"{total // 60}:{total % 60:02d}"


def _poll_note(media: Any) -> str:
    poll = getattr(media, "poll", None)
    results = getattr(media, "results", None)
    if poll is None:
        return "[Poll]"
    kind = "Quiz" if getattr(poll, "quiz", False) else "Poll"
    flags = []
    if getattr(poll, "closed", False):
        flags.append("closed")
    if getattr(poll, "multiple_choice", False):
        flags.append("multiple choice")
    if getattr(poll, "public_voters", False):
        flags.append("public voters")
    header = kind + (f" ({', '.join(flags)})" if flags else "")
    votes = {}
    for entry in getattr(results, "results", None) or []:
        votes[bytes(getattr(entry, "option", b"") or b"")] = entry
    total = getattr(results, "total_voters", None)
    lines = [f"[{header}: {_text(getattr(poll, 'question', ''))}]"]
    for answer in getattr(poll, "answers", None) or []:
        line = f"- {_text(getattr(answer, 'text', ''))}"
        entry = votes.get(bytes(getattr(answer, "option", b"") or b""))
        if entry is not None:
            count = getattr(entry, "voters", 0) or 0
            line += f" — {count} votes"
            if total:
                line += f" ({round(count * 100 / total)}%)"
            if getattr(entry, "chosen", False):
                line += " (chosen)"
            if getattr(entry, "correct", False):
                line += " (correct)"
        lines.append(line)
    if total is not None:
        lines.append(f"Total voters: {total}")
    solution = _text(getattr(results, "solution", None))
    if solution:
        lines.append(f"Solution: {solution}")
    return "\n".join(lines)


def _geo_label(geo: Any) -> str:
    lat, long = getattr(geo, "lat", None), getattr(geo, "long", None)
    label = f"{lat}, {long}"
    accuracy = getattr(geo, "accuracy_radius", None)
    if accuracy:
        label += f" (±{accuracy} m)"
    return label


def _invoice_note(media: Any) -> str:
    currency = str(getattr(media, "currency", "") or "")
    amount = getattr(media, "total_amount", 0) or 0
    price = f"{amount} stars" if currency == "XTR" else f"{amount / 100:.2f} {currency}"
    parts = [f"Invoice: {getattr(media, 'title', '')}", price]
    description = str(getattr(media, "description", "") or "").strip()
    if description:
        parts.append(description)
    if getattr(media, "test", False):
        parts.append("test invoice")
    if getattr(media, "receipt_msg_id", None):
        parts.append("already paid (receipt)")
    return "[" + " — ".join(str(p) for p in parts if p) + "]"


def _giveaway_note(media: Any, results: bool) -> str:
    parts = ["Giveaway results" if results else "Giveaway"]
    if getattr(media, "prize_description", None):
        parts.append(str(media.prize_description))
    if getattr(media, "months", None):
        parts.append(f"{media.months} months Premium")
    if getattr(media, "stars", None):
        parts.append(f"{media.stars} stars")
    if results:
        parts.append(f"{getattr(media, 'winners_count', 0)} winners")
        if getattr(media, "unclaimed_count", None):
            parts.append(f"{media.unclaimed_count} unclaimed")
        if getattr(media, "refunded", False):
            parts.append("refunded")
    else:
        parts.append(f"{getattr(media, 'quantity', 0)} prizes")
        until = getattr(media, "until_date", None)
        if hasattr(until, "strftime"):
            parts.append(f"until {until.strftime('%d %b %Y')}")
        if getattr(media, "only_new_subscribers", False):
            parts.append("new subscribers only")
    return "[" + ", ".join(parts) + "]"


def _todo_note(media: Any) -> str:
    todo = getattr(media, "todo", None)
    done = {getattr(c, "id", None) for c in getattr(media, "completions", None) or []}
    lines = [f"[Checklist: {_text(getattr(todo, 'title', ''))}]"]
    for item in getattr(todo, "list", None) or []:
        mark = "x" if getattr(item, "id", None) in done else " "
        lines.append(f"- [{mark}] {_text(getattr(item, 'title', ''))}")
    return "\n".join(lines)


def _webpage_note(media: Any) -> str:
    page = getattr(media, "webpage", None)
    if page is None or type(page).__name__ in {"WebPageEmpty", "WebPageNotModified"}:
        return ""
    site = str(getattr(page, "site_name", "") or "").strip()
    title = str(getattr(page, "title", "") or "").strip()
    url = str(getattr(page, "url", "") or "").strip()
    if not (site or title):
        return ""
    label = " — ".join(p for p in (site, title) if p)
    return f"[Link preview: {label}]({url})" if url else f"[Link preview: {label}]"


def _document_note(media: Any) -> str:
    """Only what the attachment intake does not already say: sticker
    identity, spoiler, audio title/performer, durations."""
    document = getattr(media, "document", None)
    notes = []
    if getattr(media, "spoiler", False):
        notes.append("[Spoiler media]")
    for attribute in getattr(document, "attributes", None) or []:
        kind = type(attribute).__name__
        if kind == "DocumentAttributeSticker":
            alt = str(getattr(attribute, "alt", "") or "")
            stickerset = getattr(attribute, "stickerset", None)
            set_name = str(getattr(stickerset, "short_name", "") or "")
            label = f"Sticker {alt}".strip()
            if set_name:
                label += f" from set {set_name}"
            notes.append(f"[{label}]")
        elif kind == "DocumentAttributeAudio":
            duration = _duration(getattr(attribute, "duration", None))
            if getattr(attribute, "voice", False):
                notes.append(f"[Voice note, {duration}]" if duration else "[Voice note]")
            else:
                title = str(getattr(attribute, "title", "") or "").strip()
                performer = str(getattr(attribute, "performer", "") or "").strip()
                label = " — ".join(p for p in (performer, title) if p) or "Audio"
                notes.append(f"[{label}, {duration}]" if duration else f"[{label}]")
        elif kind == "DocumentAttributeVideo":
            duration = _duration(getattr(attribute, "duration", None))
            if duration:
                kind_word = "Video note" if getattr(attribute, "round_message", False) else "Video"
                notes.append(f"[{kind_word}, {duration}]")
    return "\n".join(notes)


def media_note(message: Any) -> str:
    """Plain-words note for one message's media, "" for plain text/file."""
    media = getattr(message, "media", None)
    if media is None:
        return ""
    kind = type(media).__name__
    if kind == "MessageMediaPoll":
        return _poll_note(media)
    if kind == "MessageMediaDice":
        return f"[Dice rolled: {getattr(media, 'emoticon', '🎲')} {getattr(media, 'value', '')}]".strip()
    if kind == "MessageMediaGeo":
        return f"[Location: {_geo_label(getattr(media, 'geo', None))}]"
    if kind == "MessageMediaGeoLive":
        period = getattr(media, "period", None)
        left = f", live for {_duration(period)}" if period else ", live"
        return f"[Live location: {_geo_label(getattr(media, 'geo', None))}{left}]"
    if kind == "MessageMediaVenue":
        parts = [str(getattr(media, "title", "") or ""), str(getattr(media, "address", "") or ""),
                 _geo_label(getattr(media, "geo", None))]
        # Title/address are a places provider's words, not the sender's:
        # shown, never expanded as @ references.
        return inert_references("[Venue: " + ", ".join(p for p in parts if p) + "]")
    if kind == "MessageMediaContact":
        name = " ".join(p for p in (str(getattr(media, "first_name", "") or ""),
                                    str(getattr(media, "last_name", "") or "")) if p)
        parts = [name, str(getattr(media, "phone_number", "") or "")]
        if getattr(media, "user_id", None):
            parts.append(f"user {media.user_id}")
        # The contact's name is not the sender's words: same inert rule.
        return inert_references("[Contact: " + ", ".join(p for p in parts if p) + "]")
    if kind == "MessageMediaGame":
        game = getattr(media, "game", None)
        parts = [str(getattr(game, "title", "") or ""),
                 str(getattr(game, "description", "") or "")]
        return "[Game: " + " — ".join(p for p in parts if p) + "]"
    if kind == "MessageMediaInvoice":
        return _invoice_note(media)
    if kind == "MessageMediaGiveaway":
        return _giveaway_note(media, results=False)
    if kind == "MessageMediaGiveawayResults":
        return _giveaway_note(media, results=True)
    if kind == "MessageMediaPaidMedia":
        count = len(getattr(media, "extended_media", None) or [])
        return (f"[Paid media: {count} item(s) locked behind "
                f"{getattr(media, 'stars_amount', 0)} stars]")
    if kind == "MessageMediaStory":
        return f"[Story {getattr(media, 'id', '')}]".replace(" ]", "]")
    if kind == "MessageMediaToDo":
        return _todo_note(media)
    if kind == "MessageMediaWebPage":
        return _webpage_note(media)
    if kind == "MessageMediaPhoto":
        return "[Spoiler photo]" if getattr(media, "spoiler", False) else ""
    if kind == "MessageMediaDocument":
        return _document_note(media)
    if kind == "MessageMediaEmpty":
        return ""
    return f"[Attachment: {kind.removeprefix('MessageMedia')}]"


def append_media_notes(messages: list, model_text: str) -> str:
    """Media-type note(s) under the agent-visible text, deduped."""
    notes: list[str] = []
    for message in messages or []:
        note = media_note(message)
        if note and note not in notes:
            notes.append(note)
    if not notes:
        return model_text
    return "\n".join([model_text, *notes]).strip()


def append_inbound_notes(messages: list, model_text: str) -> str:
    """Buttons + media-type notes under the agent-visible text."""
    return append_media_notes(messages, append_buttons_notes(messages, model_text))
