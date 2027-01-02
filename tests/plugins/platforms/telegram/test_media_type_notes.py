"""Message-type notes: poll/location/contact/dice/game/invoice/etc."""

from types import SimpleNamespace

from telethon.tl.types import (
    Document,
    DocumentAttributeAudio,
    DocumentAttributeSticker,
    Game,
    GeoPoint,
    InputStickerSetShortName,
    MessageMediaContact,
    MessageMediaDice,
    MessageMediaDocument,
    MessageMediaGame,
    MessageMediaGeo,
    MessageMediaInvoice,
    MessageMediaPaidMedia,
    MessageMediaPoll,
    MessageMediaToDo,
    MessageMediaVenue,
    MessageMediaWebPage,
    Poll,
    PollAnswer,
    PollAnswerVoters,
    PollResults,
    TextWithEntities,
    TodoCompletion,
    TodoItem,
    TodoList,
    WebPage,
)

from plugins.platforms.telegram.telegram_media_notes import media_note


def _msg(media):
    return SimpleNamespace(media=media)


def _twe(text):
    return TextWithEntities(text=text, entities=[])


def test_poll_with_results():
    poll = Poll(id=1, question=_twe("Best?"), hash=0, answers=[
        PollAnswer(text=_twe("A"), option=b"0"),
        PollAnswer(text=_twe("B"), option=b"1")])
    results = PollResults(total_voters=10, results=[
        PollAnswerVoters(option=b"0", voters=7, chosen=True),
        PollAnswerVoters(option=b"1", voters=3)])
    assert media_note(_msg(MessageMediaPoll(poll=poll, results=results))) == (
        "[Poll: Best?]\n- A — 7 votes (70%) (chosen)\n- B — 3 votes (30%)\n"
        "Total voters: 10")


def test_dice_location_venue_contact():
    assert media_note(_msg(MessageMediaDice(value=4, emoticon="🎲"))) == \
        "[Dice rolled: 🎲 4]"
    geo = GeoPoint(long=72.87, lat=19.07, access_hash=0, accuracy_radius=10)
    assert media_note(_msg(MessageMediaGeo(geo=geo))) == \
        "[Location: 19.07, 72.87 (±10 m)]"
    assert media_note(_msg(MessageMediaVenue(
        geo=geo, title="Cafe", address="MG Road", provider="foursquare",
        venue_id="1", venue_type="cafe"))) == \
        "[Venue: Cafe, MG Road, 19.07, 72.87 (±10 m)]"
    assert media_note(_msg(MessageMediaContact(
        phone_number="+91 99999", first_name="Asha", last_name="R",
        vcard="", user_id=42))) == "[Contact: Asha R, +91 99999, user 42]"


def test_game_invoice_paid_webpage():
    game = Game(id=1, access_hash=0, short_name="quiz", title="Quiz",
                description="Answer fast", photo=None)
    assert media_note(_msg(MessageMediaGame(game=game))) == \
        "[Game: Quiz — Answer fast]"
    assert media_note(_msg(MessageMediaInvoice(
        title="Pro", description="Monthly", currency="USD",
        total_amount=499, start_param="x", test=True))) == \
        "[Invoice: Pro — 4.99 USD — Monthly — test invoice]"
    assert media_note(_msg(MessageMediaPaidMedia(
        stars_amount=50, extended_media=[object(), object()]))) == \
        "[Paid media: 2 item(s) locked behind 50 stars]"
    page = WebPage(id=1, url="https://example.com/a", display_url="example.com",
                   hash=0, site_name="Example", title="Hello")
    assert media_note(_msg(MessageMediaWebPage(webpage=page))) == \
        "[Link preview: Example — Hello](https://example.com/a)"


def test_checklist_and_sticker_and_voice():
    todo = TodoList(title=_twe("Trip"), list=[
        TodoItem(id=1, title=_twe("Pack")), TodoItem(id=2, title=_twe("Book"))])
    media = MessageMediaToDo(todo=todo, completions=[
        TodoCompletion(id=1, completed_by=9, date=None)])
    assert media_note(_msg(media)) == "[Checklist: Trip]\n- [x] Pack\n- [ ] Book"

    doc = Document(id=1, access_hash=0, file_reference=b"", date=None,
                   mime_type="image/webp", size=10, dc_id=1, attributes=[
                       DocumentAttributeSticker(
                           alt="😀",
                           stickerset=InputStickerSetShortName(short_name="faces"))])
    assert media_note(_msg(MessageMediaDocument(document=doc))) == \
        "[Sticker 😀 from set faces]"

    doc2 = Document(id=2, access_hash=0, file_reference=b"", date=None,
                    mime_type="audio/ogg", size=10, dc_id=1, attributes=[
                        DocumentAttributeAudio(duration=65, voice=True)])
    assert media_note(_msg(MessageMediaDocument(document=doc2, voice=True))) == \
        "[Voice note, 1:05]"


def test_unknown_media_named_not_unsupported():
    note = media_note(_msg(SimpleNamespace()))
    assert "unsupported" not in note.lower()


def test_venue_and_contact_carry_no_live_reference():
    """Venue/contact text is written by a places provider or whoever first
    sent the pin/card — shown, never expanded as @ references."""
    from agent.context_references import parse_context_references

    geo = GeoPoint(long=72.87, lat=19.07, access_hash=0, accuracy_radius=10)
    venue = media_note(_msg(MessageMediaVenue(
        geo=geo, title="Cafe @file:notes.txt", address="see @diff",
        provider="foursquare", venue_id="1", venue_type="cafe")))
    assert "Cafe" in venue and "notes.txt" in venue
    assert parse_context_references(venue) == []
    contact = media_note(_msg(MessageMediaContact(
        phone_number="+91 99999", first_name="@file:notes.txt", last_name="R",
        vcard="", user_id=42)))
    assert "notes.txt" in contact
    assert parse_context_references(contact) == []
