"""The Discord edition: parsing, identity, the actions behind every slash
command, the Discord DM channel, and the command tree itself.

Actions run against the same in-memory database as the API tests, with no
Discord connection: client.py only renders what actions.py returns.
"""

import re
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlmodel import Session, select

from app.bot import actions
from app.bot.actions import Reply, UserError, explain
from app.bot.identity import get_or_create_user
from app.bot.parsing import ParseError, format_minutes, parse_date, parse_duration, parse_tags, parse_time, parse_when
from app.delivery import tick
from app.models import (
    DeliveryStatus,
    ExpenseCategory,
    ItineraryCategory,
    ItineraryItem,
    PlaceStatus,
    Reminder,
    ReminderDelivery,
    ReminderStatus,
    User,
)
from app.notify.channels import (
    DONE_BUTTON_PREFIX,
    DiscordChannel,
    EmailChannel,
    PermanentError,
    TransientError,
    discord_payload,
    Message,
)
from app.notify.settings import get_settings

TOKYO = {"name": "Tokyo", "label": "Tokyo, Japan", "address": "Tokyo, Japan", "place_id": "osm:relation/1543125",
         "lat": 35.6812, "lng": 139.7671, "provider": "nominatim"}
JFK = {"name": "JFK Airport", "label": "JFK Airport, United States",
       "address": "John F. Kennedy International Airport, Queens, New York, United States",
       "place_id": "osm:way/1", "lat": 40.6413, "lng": -73.7781, "provider": "nominatim"}
SENSOJI = {"name": "Senso-ji", "label": "Senso-ji, Japan", "address": "Senso-ji, Asakusa, Taito, Tokyo, Japan",
           "place_id": "osm:way/2", "lat": 35.7148, "lng": 139.7967, "provider": "nominatim"}


@pytest.fixture()
def db(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture()
def eddie(db) -> User:
    return get_or_create_user(db, 111111111111111111, "Eddie")


@pytest.fixture()
def tokyo_trip(db, eddie) -> int:
    actions.create_trip(db, eddie, name="Tokyo in the fall", destination="Tokyo", start="2026-11-03",
                        end="2026-11-09", budget=2000, currency="usd", place=TOKYO)
    return actions.trip_choices(db, eddie, "")[0][1]


def _stop_id(db, title: str) -> int:
    return db.exec(select(ItineraryItem).where(ItineraryItem.title == title)).one().id


# --------------------------------------------------------------- parsing --


def test_dates_in_the_ways_people_type_them():
    near = date(2026, 11, 3)
    assert parse_date("2026-11-09") == date(2026, 11, 9)
    assert parse_date("Nov 9", near) == date(2026, 11, 9)
    assert parse_date("9 november", near) == date(2026, 11, 9)
    assert parse_date("nov 9, 2027", near) == date(2027, 11, 9)
    assert parse_date("11/9", near) == date(2026, 11, 9)
    # No year: the closest one to the trip, so a New Year trip's "Jan 2" is next year.
    assert parse_date("Jan 2", date(2026, 12, 29)) == date(2027, 1, 2)
    for bad in ("someday", "Feb 30", "13/40", ""):
        with pytest.raises(ParseError):
            parse_date(bad, near)


def test_times_durations_and_tags():
    assert parse_time("8:30pm") == time(20, 30)
    assert parse_time("8 am") == time(8, 0)
    assert parse_time("12am") == time(0, 0)
    assert parse_time("20:05") == time(20, 5)
    assert parse_time("0830") == time(8, 30)
    for bad in ("25:00", "13pm", "noonish"):
        with pytest.raises(ParseError):
            parse_time(bad)
    assert parse_when("Nov 9 8:30pm", date(2026, 11, 3)) == datetime(2026, 11, 9, 20, 30)
    assert parse_when("2026-11-09 at 7am") == datetime(2026, 11, 9, 7, 0)
    assert [parse_duration(s) for s in ("3h", "90m", "1h30m", "2d", "1d 6h", "45")] == [180, 90, 90, 2880, 1800, 45]
    with pytest.raises(ParseError):
        parse_duration("31d")
    with pytest.raises(ParseError):
        parse_duration("soon")
    assert format_minutes(90) == "1h 30m" and format_minutes(1440) == "1d"
    assert parse_tags(" ramen, late night ,,") == ["ramen", "late night"]


# -------------------------------------------------------------- identity --


def test_a_discord_account_becomes_one_user(db):
    first = get_or_create_user(db, 42, "Eddie")
    again = get_or_create_user(db, "42", "Eddie M")
    assert first.id == again.id
    assert again.display_name == "Eddie M"  # follows renames
    assert again.email is None and again.hashed_password is None
    assert not again.email_notifications
    assert len(db.exec(select(User)).all()) == 1


# ---------------------------------------------------------- trips + stops --


def test_trip_zone_comes_from_the_destination(db, eddie, tokyo_trip):
    reply = actions.show_trip(db, eddie, tokyo_trip)
    assert "Tokyo time" in reply.description
    assert "Nov 3 – Nov 9, 2026 · 7 days" in reply.description
    listed = actions.list_trips(db, eddie)
    assert "Tokyo in the fall" in listed.description


def test_no_place_means_utc_with_a_warning(db, eddie):
    reply = actions.create_trip(db, eddie, name="Somewhere", destination="?", start="2026-01-01", end="2026-01-02")
    assert "UTC" in reply.description and "/trip timezone" in reply.description


def test_bad_dates_are_explained(db, eddie):
    with pytest.raises(Exception) as exc:
        actions.create_trip(db, eddie, name="Backwards", destination="X", start="2026-05-05", end="2026-05-01",
                            timezone="Europe/Paris")
    assert explain(exc.value) == "end_date is before start_date"


def test_stops_get_their_own_zone_only_when_it_differs(db, eddie, tokyo_trip):
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 3", title="Flight to Tokyo", start="10:30am",
                     category=ItineraryCategory.flight, place=JFK)
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 4", title="Senso-ji", start="9am", place=SENSOJI)
    flight = db.get(ItineraryItem, _stop_id(db, "Flight to Tokyo"))
    temple = db.get(ItineraryItem, _stop_id(db, "Senso-ji"))
    assert flight.timezone == "America/New_York" and flight.coords_source == "nominatim"
    assert temple.timezone is None  # same as the trip's
    plan = actions.show_itinerary(db, eddie, tokyo_trip)
    assert "Flight to Tokyo" in plan.description and "New York time" in plan.description
    assert plan.description.count("_nothing planned_") == 5  # 7 days, 2 planned


def test_a_stop_outside_the_trip_is_refused(db, eddie, tokyo_trip):
    with pytest.raises(UserError, match="isn't part of"):
        actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Dec 25", title="Too late")
    with pytest.raises(UserError):
        actions.check_stop(db, eddie, tokyo_trip, "Dec 25", None, None)
    with pytest.raises(ParseError):
        actions.check_stop(db, eddie, tokyo_trip, "Nov 4", "99:99", None)


def test_someone_elses_trip_is_not_found(db, eddie, tokyo_trip):
    stranger = get_or_create_user(db, 222, "Stranger")
    with pytest.raises(Exception) as exc:
        actions.show_trip(db, stranger, tokyo_trip)
    assert explain(exc.value) == f"Trip {tokyo_trip} not found"
    assert actions.trip_choices(db, stranger, "") == []
    assert actions.stop_choices(db, stranger, tokyo_trip, "") == []


# ------------------------------------------------------------------ money --


def test_expenses_and_the_budget(db, eddie, tokyo_trip):
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 4", title="Ramen dinner")
    reply = actions.add_expense(db, eddie, trip_id=tokyo_trip, amount=52.4, description="Ramen",
                                category=ExpenseCategory.food, date_text="Nov 4",
                                stop_id=_stop_id(db, "Ramen dinner"))
    assert reply.title == "Spent: 52.40 USD" and "1,947.60 USD left" in reply.description
    actions.add_expense(db, eddie, trip_id=tokyo_trip, amount=300, description="Hotel deposit",
                        category=ExpenseCategory.lodging, date_text="Nov 3", planned=True)
    actions.add_expense(db, eddie, trip_id=tokyo_trip, amount=1000, description="Snacks", date_text="Nov 5",
                        currency="jpy")
    budget = actions.show_budget(db, eddie, tokyo_trip)
    assert "1,052.40 USD of 2,000.00 USD" in budget.description
    assert "Planned (not spent yet): 300.00 USD" in budget.description
    assert budget.footer and "exchange rates" in budget.footer  # the JPY snack
    with pytest.raises(UserError):
        actions.add_expense(db, eddie, trip_id=tokyo_trip, amount=0, description="Nothing")
    choices = actions.expense_choices(db, eddie, tokyo_trip, "ramen")
    assert len(choices) == 1
    actions.remove_expense(db, eddie, choices[0][1])
    assert actions.expense_choices(db, eddie, tokyo_trip, "ramen") == []


# -------------------------------------------------------------- reminders --


def test_reminder_before_a_stop_in_another_zone(db, eddie, tokyo_trip):
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 3", title="Flight to Tokyo", start="10:30am",
                     place=JFK)
    reply = actions.remind_before(db, eddie, trip_id=tokyo_trip, stop_id=_stop_id(db, "Flight to Tokyo"), before="3h")
    r = db.exec(select(Reminder)).one()
    # 10:30 in New York on Nov 3 2026 (EST, UTC-5) = 15:30 UTC; minus 3h.
    assert r.remind_at == datetime(2026, 11, 3, 12, 30, tzinfo=UTC)
    assert r.message == "Flight to Tokyo in 3h"
    assert "7:30 AM New York time" in reply.description
    assert f"<t:{int(r.remind_at.timestamp())}:f>" in reply.description


def test_reminder_at_reads_the_trip_zone_and_can_be_finished(db, eddie, tokyo_trip):
    actions.remind_at(db, eddie, trip_id=tokyo_trip, when="Nov 8 8pm", message="Pack")
    r = db.exec(select(Reminder)).one()
    assert r.remind_at == datetime(2026, 11, 8, 11, 0, tzinfo=UTC)  # 20:00 Tokyo = 11:00 UTC
    [(label, rid)] = actions.reminder_choices(db, eddie, "pack")
    assert "Nov 8 8:00 PM" in label
    actions.set_reminder_status(db, eddie, rid, ReminderStatus.done)
    assert actions.reminder_choices(db, eddie, "pack") == []  # only pending ones are offered
    assert "✅" in actions.list_reminders(db, eddie).description


def test_reminder_list_shows_why_a_dm_failed(db, eddie, tokyo_trip):
    actions.remind_at(db, eddie, trip_id=tokyo_trip, when="Nov 8 8pm", message="Pack")
    r = db.exec(select(Reminder)).one()
    db.add(ReminderDelivery(reminder_id=r.id, channel="discord", status=DeliveryStatus.failed,
                            last_error="Discord won't let the bot DM this user."))
    db.commit()
    assert "⚠️ discord: Discord won't let the bot DM this user." in actions.list_reminders(db, eddie).description


# ---------------------------------------------------------- saved places --


def test_saved_places_to_trip_and_nearby(db, eddie, tokyo_trip):
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 4", title="Hotel", place=TOKYO)
    actions.save_place(db, eddie, name="Senso-ji", category=ItineraryCategory.activity,
                       tags="temple, Early Morning", place=SENSOJI)
    with pytest.raises(Exception) as exc:  # same OSM place twice
        actions.save_place(db, eddie, name="Again", place=SENSOJI)
    assert "already saved" in explain(exc.value)

    near = actions.nearby(db, eddie, tokyo_trip)
    assert "Senso-ji" in near.description and "km from Hotel" in near.description

    [(_, saved_id)] = actions.saved_choices(db, eddie, "senso")
    actions.saved_to_trip(db, eddie, saved_id=saved_id, trip_id=tokyo_trip, date_text="Nov 5", start="7am")
    assert actions.nearby(db, eddie, tokyo_trip).title == "Nothing nearby"  # it's on the trip now
    listed = actions.list_saved(db, eddie, tag="early morning")
    assert "#early-morning" in listed.description and "Tokyo in the fall (Nov 5)" in listed.description

    actions.mark_visited(db, eddie, saved_id, rating=5)
    assert actions.saved_choices(db, eddie, "", PlaceStatus.want) == []
    assert "⭐⭐⭐⭐⭐" in actions.list_saved(db, eddie, status=PlaceStatus.visited).description


def test_bookmarking_a_stop(db, eddie, tokyo_trip):
    actions.add_stop(db, eddie, trip_id=tokyo_trip, date_text="Nov 4", title="Senso-ji", place=SENSOJI)
    stop = _stop_id(db, "Senso-ji")
    assert actions.bookmark_stop(db, eddie, stop).title == "Saved"
    assert actions.bookmark_stop(db, eddie, stop).title == "Already saved"


def test_long_itineraries_stay_inside_discords_limits(db, eddie):
    actions.create_trip(db, eddie, name="Long", destination="X", start="2026-01-01", end="2026-12-31",
                        timezone="Europe/Paris")
    trip = actions.trip_choices(db, eddie, "long")[0][1]
    for i in range(120):
        actions.add_stop(db, eddie, trip_id=trip, date_text=str(date(2026, 1, 1) + timedelta(days=i)),
                         title=f"Stop number {i} with a fairly long title")
    reply = actions.show_itinerary(db, eddie, trip)
    assert len(reply.description) <= 4096 and "more lines" in reply.description
    assert len(actions.stop_choices(db, eddie, trip, "")) == 25


# ------------------------------------------------------ the DM channel --


class FakeDiscord:
    def __init__(self, *responses):
        self.calls: list[tuple[str, str, dict]] = []
        self.responses = list(responses) or [(200, {"id": "dm-1"}), (200, {"id": "msg-1"})]

    def __call__(self, method, path, payload):
        self.calls.append((method, path, payload))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _settings(**overrides):
    return replace(get_settings(), discord_bot_token="token", console=False, **overrides)


def test_discord_dm_payload_has_local_time_and_a_done_button():
    at = datetime(2026, 11, 3, 12, 30, tzinfo=UTC)
    payload = discord_payload(Message(title="Leave for JFK", body="Tokyo · Tue, Nov 3, 7:30 AM (New York time)",
                                      url="", tag="reminder-7", reminder_id=7, at=at))
    assert payload["embeds"][0]["title"] == "🔔 Leave for JFK"
    assert f"<t:{int(at.timestamp())}:f>" in payload["embeds"][0]["description"]
    button = payload["components"][0]["components"][0]
    assert button["custom_id"] == f"{DONE_BUTTON_PREFIX}7"
    assert payload["enforce_nonce"] and len(payload["nonce"]) <= 25
    assert payload["allowed_mentions"] == {"parse": []}


def test_worker_delivers_a_due_reminder_as_a_dm(db, eddie, tokyo_trip):
    actions.remind_at(db, eddie, trip_id=tokyo_trip, when="Nov 8 8pm", message="Pack")
    fake = FakeDiscord()
    now = datetime(2026, 11, 8, 11, 0, 30, tzinfo=UTC)
    result = tick(db, now=now, settings=_settings(), channels=[DiscordChannel(_settings(), sender=fake)])
    assert result.sent == 1
    (m1, p1, b1), (m2, p2, b2) = fake.calls
    assert (m1, p1, b1) == ("POST", "/users/@me/channels", {"recipient_id": "111111111111111111"})
    assert p2 == "/channels/dm-1/messages" and b2["embeds"][0]["title"] == "🔔 Pack"
    assert "8:00 PM (Tokyo time)" in b2["embeds"][0]["description"]


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ((403, {"code": 50007, "message": "Cannot send messages to this user"}), PermanentError),
        ((429, {"message": "You are being rate limited."}), TransientError),
        ((502, None), TransientError),
        ((401, {"message": "401: Unauthorized"}), TransientError),
        (OSError("network down"), TransientError),
    ],
)
def test_discord_errors_are_classified(db, eddie, response, error):
    fake = FakeDiscord((200, {"id": "dm-1"}), response)
    channel = DiscordChannel(_settings(), sender=fake)
    with pytest.raises(error):
        channel.send(Message(title="t", body="b", url="", tag="x"), eddie, db)


def test_only_discord_users_get_dms_and_nobody_without_email_gets_mail(db, eddie):
    web_user = User(email="web@example.com", display_name="Web", hashed_password="x")
    assert DiscordChannel(_settings()).wants(eddie, db)
    assert not DiscordChannel(_settings()).wants(web_user, db)
    assert not DiscordChannel(replace(get_settings(), discord_bot_token=None)).available()
    assert not EmailChannel(get_settings()).wants(eddie, db)


# ------------------------------------------------------- the command tree --


def test_every_command_is_valid_for_discord():
    discord = pytest.importorskip("discord")
    from app.bot import client

    bot = client.OneTripBot()
    names = []
    for command in bot.tree.get_commands():
        payload = command.to_dict(bot.tree)  # raises if Discord would reject it
        assert payload["contexts"] == [0, 1, 2] and payload["integration_types"] == [0, 1]
        subs = [o for o in payload.get("options", []) if o["type"] == 1]
        for cmd in subs or [payload]:
            assert 1 <= len(cmd["description"]) <= 100
            names.append(f"{payload['name']} {cmd['name']}".strip())
            for opt in cmd.get("options", []):
                assert 1 <= len(opt["description"]) <= 100, (cmd["name"], opt["name"])
    assert "trip new" in names and "remind before" in names and len(names) == 24
    assert re.fullmatch(client.ReminderDoneButton.__discord_ui_compiled_template__, f"{DONE_BUTTON_PREFIX}123")
    assert isinstance(discord.Embed, type)


def test_replies_render_as_embeds():
    pytest.importorskip("discord")
    from app.bot.client import error_reply, to_embed

    embed = to_embed(Reply(title="T", description="D", fields=[("A", "")], footer="F"))
    assert embed.title == "T" and embed.fields[0].value == "—" and embed.footer.text == "F"
    assert error_reply(UserError("Nope")).description == "Nope"
    assert "my side" in error_reply(RuntimeError("bug")).description


# ------------------------------------------- the Discord plumbing, faked --
#
# Not a Discord connection: just enough of an Interaction to drive the real
# command callbacks, the place picker and the Mark done button.

import asyncio  # noqa: E402
from types import SimpleNamespace  # noqa: E402


class FakeResponse:
    def __init__(self):
        self.done, self.sent = False, []

    def is_done(self):
        return self.done

    async def defer(self, **kwargs):
        self.done = True

    async def send_message(self, **kwargs):
        self.done = True
        self.sent.append(kwargs)

    async def edit_message(self, **kwargs):
        self.done = True
        self.sent.append(kwargs)


class FakeInteraction:
    def __init__(self, user_id=111111111111111111, name="Eddie"):
        self.user = SimpleNamespace(id=user_id, display_name=name)
        self.response = FakeResponse()
        self.followup = SimpleNamespace(sent=[])
        self.followup.send = self._followup
        self.edits, self.namespace = [], SimpleNamespace()

    async def _followup(self, **kwargs):
        self.followup.sent.append(kwargs)

    async def edit_original_response(self, **kwargs):
        self.edits.append(kwargs)


@pytest.fixture()
def bot_client(engine, monkeypatch):
    pytest.importorskip("discord")
    import app.database
    from app.bot import client

    monkeypatch.setattr(app.database, "engine", engine)
    return client


def test_trip_new_asks_which_place_then_creates_the_trip(bot_client, db, monkeypatch):
    searched = []
    monkeypatch.setattr(actions, "search_places", lambda q: searched.append(q) or [TOKYO, JFK])
    first = FakeInteraction()
    asyncio.run(bot_client.trip_new.callback(first, name="Fall", destination="Tokyo", start="Nov 3", end="Nov 9"))
    assert searched == ["Tokyo"]
    [prompt] = first.followup.sent
    picker = prompt["view"]
    assert isinstance(picker, bot_client.PlacePicker) and prompt["ephemeral"]
    assert [o.label for o in picker.menu.options] == ["Tokyo, Japan", "JFK Airport, United States", "None of these"]

    picker.menu = SimpleNamespace(values=["0"])  # the person picks Tokyo
    pick = FakeInteraction()
    asyncio.run(picker.picked(pick))
    [edit] = pick.edits
    assert edit["view"] is None and edit["embed"].title == "🧳 Fall"
    db.rollback()
    trip = db.exec(select(actions.Trip)).one()
    assert trip.timezone == "Asia/Tokyo"


def test_stop_add_fails_fast_before_searching(bot_client, db, eddie, tokyo_trip, monkeypatch):
    monkeypatch.setattr(actions, "search_places", lambda q: pytest.fail("searched despite a bad date"))
    inter = FakeInteraction()
    asyncio.run(bot_client.stop_add.callback(inter, trip=tokyo_trip, date="Dec 25", title="X", location="Tokyo"))
    [sent] = inter.followup.sent
    assert sent["embed"].title == "Couldn't do that" and "isn't part of" in sent["embed"].description


def test_one_match_is_used_without_asking(bot_client, db, eddie, tokyo_trip, monkeypatch):
    monkeypatch.setattr(actions, "search_places", lambda q: [JFK])
    inter = FakeInteraction()
    asyncio.run(bot_client.stop_add.callback(inter, trip=tokyo_trip, date="Nov 3", title="Flight", time="10:30am",
                                             location="JFK"))
    [sent] = inter.followup.sent
    assert sent["embed"].title == "Stop added" and "view" not in sent
    db.rollback()  # end this session's snapshot (MySQL REPEATABLE READ) to see the bot's commit
    assert db.get(ItineraryItem, _stop_id(db, "Flight")).timezone == "America/New_York"


def test_someone_elses_trip_reads_as_an_error_reply(bot_client, db, eddie, tokyo_trip):
    inter = FakeInteraction(user_id=999, name="Stranger")
    asyncio.run(bot_client.trip_show.callback(inter, trip=tokyo_trip))
    [sent] = inter.followup.sent
    assert sent["embed"].title == "Couldn't do that" and sent["ephemeral"]


def test_mark_done_button_on_a_dm(bot_client, db, eddie, tokyo_trip):
    actions.remind_at(db, eddie, trip_id=tokyo_trip, when="Nov 8 8pm", message="Pack")
    r = db.exec(select(Reminder)).one()
    inter = FakeInteraction()
    asyncio.run(bot_client.ReminderDoneButton(r.id).callback(inter))
    db.rollback()  # see the bot's commit (MySQL keeps a snapshot per transaction)
    db.refresh(r)
    assert r.status == ReminderStatus.done
    [edit] = inter.edits
    assert edit["view"].children[0].disabled
    # Someone else clicking a forwarded copy can't touch it.
    other = FakeInteraction(user_id=999, name="Stranger")
    asyncio.run(bot_client.ReminderDoneButton(r.id).callback(other))
    assert other.followup.sent[0]["embed"].title == "Couldn't do that"
