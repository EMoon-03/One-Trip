"""What each slash command does, with no Discord in sight.

Every function takes a Session and the signed-in User and returns a Reply
(title + text) that app/bot/client.py turns into an embed. That split keeps
this file testable with the same in-memory database as the API tests.

The routers ARE the service layer. FastAPI endpoint functions are ordinary
Python functions, so the bot calls them directly with explicit arguments:

    trips.create_trip(payload=TripCreate(...), user=user, session=session)

That reuses every rule the API already enforces and tests: ownership (404
for someone else's trip), "end before start", re-arming reminders when a
stop moves, the 30-day coordinate stamp. Errors come back as the same
HTTPException the API would return; explain() turns them into sentences.
"""

import threading
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlmodel import Session, select

from ..geo import GeoError, nominatim
from ..geo.timezones import offline_zone
from ..models import (
    AddToTrip,
    Expense,
    ExpenseCategory,
    ExpenseCreate,
    ItineraryCategory,
    ItineraryItem,
    ItineraryItemCreate,
    PlaceStatus,
    ReminderCreate,
    ReminderStatus,
    ReminderType,
    ReminderUpdate,
    SavedPlace,
    SavedPlaceCreate,
    SavedPlaceUpdate,
    Trip,
    TripCreate,
    User,
)
from ..routers import expenses as expenses_api
from ..routers import itinerary as itinerary_api
from ..routers import reminders as reminders_api
from ..routers import saved_places as saved_api
from ..routers import trips as trips_api
from ..timeutil import utc_to_wall, utcnow
from .parsing import ParseError, format_minutes, parse_date, parse_duration, parse_tags, parse_time, parse_when

# ---------------------------------------------------------------------------
# replies and errors
# ---------------------------------------------------------------------------

NAVY, GREEN, AMBER = 0x16233A, 0x2E7D32, 0xB26A00
EMBED_TEXT_LIMIT = 3900  # Discord allows 4096 in a description; leave room


@dataclass
class Reply:
    title: str
    description: str = ""
    fields: list[tuple[str, str]] = field(default_factory=list)
    footer: str | None = None
    color: int = NAVY


class UserError(Exception):
    """Something the person can fix; shown to them as is."""


def explain(exc: BaseException) -> str | None:
    """A sentence for errors people cause; None for real bugs."""
    if isinstance(exc, (UserError, ParseError)):
        return str(exc)
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, GeoError):
        return f"Place search is having trouble: {exc}"
    if isinstance(exc, ValidationError):
        err = exc.errors()[0]
        where = ".".join(str(p) for p in err.get("loc", ()) if p != "body")
        msg = str(err.get("msg", "invalid value")).removeprefix("Value error, ")
        return f"{where}: {msg}" if where else msg
    return None


# ---------------------------------------------------------------------------
# small formatting helpers
# ---------------------------------------------------------------------------

CATEGORY_ICON = {
    "flight": "✈️", "lodging": "🏨", "food": "🍜", "activity": "🎟️", "transport": "🚆", "other": "📍",
    "flights": "✈️", "activities": "🎟️", "shopping": "🛍️",
}


def zone_label(zone_name: str) -> str:
    """'America/New_York' -> 'New York time'."""
    if "/" not in zone_name:
        return zone_name
    return zone_name.rsplit("/", 1)[1].replace("_", " ") + " time"


def day_label(d: date) -> str:
    return f"{d:%a}, {d:%b} {d.day}"


def short_day(d: date) -> str:
    return f"{d:%b} {d.day}"


def clock(t) -> str:
    return f"{t:%I:%M %p}".lstrip("0")


def money(amount: float, currency: str) -> str:
    return f"{amount:,.2f} {currency}"


def discord_time(moment: datetime, style: str = "f") -> str:
    """Discord renders <t:…> in each reader's own zone."""
    return f"<t:{int(moment.timestamp())}:{style}>"


def date_range(trip: Trip) -> str:
    days = (trip.end_date - trip.start_date).days + 1
    span = (
        f"{short_day(trip.start_date)} – {short_day(trip.end_date)}, {trip.end_date.year}"
        if trip.start_date.year == trip.end_date.year
        else f"{short_day(trip.start_date)}, {trip.start_date.year} – {short_day(trip.end_date)}, {trip.end_date.year}"
    )
    return f"{span} · {days} day{'s' if days != 1 else ''}"


def today_in(zone_name: str) -> date:
    return datetime.now(ZoneInfo(zone_name)).date()


def _clip(lines: list[str], limit: int = EMBED_TEXT_LIMIT) -> str:
    out, used = [], 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > limit:
            out.append(f"…and {len(lines) - i} more lines")
            break
        out.append(line)
        used += len(line) + 1
    return "\n".join(out)


def _trip(session: Session, user: User, trip_id: int) -> Trip:
    return trips_api.get_owned_trip(trip_id, user, session)


def _check_in_trip(trip: Trip, d: date) -> None:
    if not trip.start_date <= d <= trip.end_date:
        raise UserError(f"{day_label(d)} isn't part of {trip.name} ({date_range(trip)}).")


# ---------------------------------------------------------------------------
# place search (OpenStreetMap)
# ---------------------------------------------------------------------------
#
# Discord can't show a Google map, and Google's terms only allow Places data
# on one, so the bot always searches OpenStreetMap's Nominatim. Its usage
# policy: at most one request a second and no search-as-you-type. So
# searches run once, when the command is sent, through this throttle.

_search_lock = threading.Lock()
_last_search = 0.0


def search_places(query: str, limit: int = 5) -> list[dict]:
    global _last_search
    query = query.strip()
    if not query:
        return []
    with _search_lock:
        wait = 1.1 - (_time.monotonic() - _last_search)
        if wait > 0:
            _time.sleep(wait)
        try:
            return nominatim.search(query)[:limit]
        finally:
            _last_search = _time.monotonic()


def _zone_of(place: dict | None) -> str | None:
    if not place or place.get("lat") is None or place.get("lng") is None:
        return None
    return offline_zone(place["lat"], place["lng"])


# ---------------------------------------------------------------------------
# trips
# ---------------------------------------------------------------------------


def _trips(session: Session, user: User) -> list[Trip]:
    return list(session.exec(select(Trip).where(Trip.user_id == user.id).order_by(Trip.start_date)))


def create_trip(
    session: Session,
    user: User,
    *,
    name: str,
    destination: str,
    start: str,
    end: str,
    budget: float | None = None,
    currency: str | None = None,
    timezone: str | None = None,
    place: dict | None = None,
) -> Reply:
    start_d = parse_date(start)
    end_d = parse_date(end, near=start_d)
    zone = timezone or _zone_of(place) or "UTC"
    payload = TripCreate(
        name=name.strip(),
        destination=destination.strip(),
        start_date=start_d,
        end_date=end_d,
        base_currency=(currency or "USD").strip().upper()[:3],
        total_budget=budget or 0.0,
        timezone=zone,
    )
    trip = trips_api.create_trip(payload=payload, user=user, session=session)
    note = "" if zone != "UTC" or timezone else "\n⚠️ No time zone found, so times use UTC. Fix it with `/trip timezone`."
    return Reply(
        title=f"🧳 {trip.name}",
        description=f"{trip.destination}\n{date_range(trip)}\nTimes are in **{zone_label(trip.timezone)}**.{note}",
        footer="Next: /stop add · /expense add · /remind before",
        color=GREEN,
    )


def list_trips(session: Session, user: User) -> Reply:
    trips = _trips(session, user)
    if not trips:
        return Reply(title="No trips yet", description="Start one with `/trip new`.")
    lines = []
    for t in trips:
        today = today_in(t.timezone)
        phase = "🟢 now" if t.start_date <= today <= t.end_date else ("✅ done" if t.end_date < today else "🗓️ upcoming")
        lines.append(f"**{t.name}** · {t.destination}\n{date_range(t)} · {phase}")
    return Reply(title="Your trips", description=_clip(lines))


def show_trip(session: Session, user: User, trip_id: int) -> Reply:
    trip = _trip(session, user, trip_id)
    summary = trips_api.trip_summary(trip_id=trip.id, user=user, session=session)
    stops = itinerary_api.list_items(trip_id=trip.id, user=user, session=session)
    pending = [r for r in reminders_api.list_reminders(trip_id=trip.id, user=user, session=session)
               if r.status == ReminderStatus.pending and r.remind_at > utcnow()]

    per_day: dict[date, int] = {}
    for s in stops:
        per_day[s.date] = per_day.get(s.date, 0) + 1
    strip, d = [], trip.start_date
    while d <= trip.end_date and len(strip) < 21:
        n = per_day.get(d, 0)
        strip.append(f"`{short_day(d):>6}` {'●' * min(n, 8) or '·'}")
        d += timedelta(days=1)

    fields = [("Days", "\n".join(strip) or "—")]
    if summary.total_budget:
        fields.append(("Budget", f"{_bar(summary.pct_used)} {summary.pct_used:.0f}%\n"
                                 f"{money(summary.total_spent, trip.base_currency)} of {money(summary.total_budget, trip.base_currency)}"))
    if pending:
        nxt = pending[0]
        fields.append(("Next reminder", f"{nxt.message}\n{discord_time(nxt.remind_at)} ({discord_time(nxt.remind_at, 'R')})"))
    desc = f"{trip.destination}\n{date_range(trip)}\nTimes in **{zone_label(trip.timezone)}**"
    if trip.notes:
        desc += f"\n\n{trip.notes[:500]}"
    return Reply(title=f"🧳 {trip.name}", description=desc, fields=fields, footer="Full plan: /stop list")


def set_trip_timezone(session: Session, user: User, trip_id: int, timezone: str) -> Reply:
    from ..models import TripUpdate

    trip = trips_api.update_trip(trip_id=trip_id, payload=TripUpdate(timezone=timezone), user=user, session=session)
    return Reply(
        title="Time zone updated",
        description=f"{trip.name} now runs on **{zone_label(trip.timezone)}**. Stop times stay as typed; "
        "reminders moved to match.",
        color=GREEN,
    )


def delete_trip(session: Session, user: User, trip_id: int) -> Reply:
    trip = _trip(session, user, trip_id)
    name = trip.name
    trips_api.delete_trip(trip_id=trip_id, user=user, session=session)
    return Reply(title="Trip deleted", description=f"{name} and its stops, expenses and reminders are gone.")


# ---------------------------------------------------------------------------
# itinerary
# ---------------------------------------------------------------------------


def _stop_line(stop: ItineraryItem, trip: Trip) -> str:
    when = f"`{clock(stop.start_time):>8}`" if stop.start_time else "`  any time`"
    if stop.start_time and stop.end_time:
        when = f"`{clock(stop.start_time)}–{clock(stop.end_time)}`"
    line = f"{when} {CATEGORY_ICON.get(stop.category.value, '📍')} **{stop.title}**"
    if stop.location_name and stop.location_name != stop.title:
        line += f" · {stop.location_name[:60]}"
    if stop.timezone and stop.timezone != trip.timezone:
        line += f" _({zone_label(stop.timezone)})_"
    if stop.saved_place_id:
        line += " 🔖"
    return line


def show_itinerary(session: Session, user: User, trip_id: int, day: str | None = None) -> Reply:
    trip = _trip(session, user, trip_id)
    stops = itinerary_api.list_items(trip_id=trip.id, user=user, session=session)
    by_day: dict[date, list[ItineraryItem]] = {}
    for s in stops:
        by_day.setdefault(s.date, []).append(s)

    if day:
        d = parse_date(day, near=trip.start_date)
        days = [d]
    else:
        total = (trip.end_date - trip.start_date).days + 1
        all_days = [trip.start_date + timedelta(days=i) for i in range(total)]
        # Short trips show every day, planned or not; long ones only planned days.
        days = all_days if total <= 14 else sorted(by_day)
        days += [d for d in sorted(by_day) if d not in days]  # stops outside the dates

    lines: list[str] = []
    for d in days:
        lines.append(f"**{day_label(d)}**" + ("" if trip.start_date <= d <= trip.end_date else " _(outside the trip dates)_"))
        lines.extend(_stop_line(s, trip) for s in by_day.get(d, []))
        if not by_day.get(d):
            lines.append("_nothing planned_")
        lines.append("")
    return Reply(
        title=f"🗺️ {trip.name}" + (f" · {day_label(days[0])}" if day else ""),
        description=_clip(lines),
        footer=f"Times in {zone_label(trip.timezone)} unless marked · 🔖 = from your saved places",
    )


def check_stop(session: Session, user: User, trip_id: int, date_text: str, start: str | None, end: str | None) -> None:
    """Fail fast (wrong trip, bad date or time) before searching for a place."""
    trip = _trip(session, user, trip_id)
    _check_in_trip(trip, parse_date(date_text, near=trip.start_date))
    for t in (start, end):
        if t:
            parse_time(t)


def add_stop(
    session: Session,
    user: User,
    *,
    trip_id: int,
    date_text: str,
    title: str,
    start: str | None = None,
    end: str | None = None,
    category: ItineraryCategory | None = None,
    notes: str | None = None,
    location: str | None = None,
    place: dict | None = None,
) -> Reply:
    trip = _trip(session, user, trip_id)
    d = parse_date(date_text, near=trip.start_date)
    _check_in_trip(trip, d)
    start_t = parse_time(start) if start else None
    end_t = parse_time(end) if end else None

    zone = _zone_of(place)
    payload = ItineraryItemCreate(
        date=d,
        start_time=start_t,
        end_time=end_t,
        title=title.strip(),
        category=category or ItineraryCategory.activity,
        location_name=(place["label"] if place else location or None),
        place_id=place["place_id"] if place else None,
        lat=place["lat"] if place else None,
        lng=place["lng"] if place else None,
        notes=notes,
        timezone=zone if zone and zone != trip.timezone else None,
    )
    stop = itinerary_api.create_item(trip_id=trip.id, payload=payload, user=user, session=session)
    extra = f"\nRuns on **{zone_label(stop.timezone)}** (not the trip's zone)." if stop.timezone else ""
    return Reply(
        title="Stop added",
        description=f"{day_label(stop.date)}\n{_stop_line(stop, trip)}{extra}",
        footer="Add a reminder: /remind before",
        color=GREEN,
    )


def remove_stop(session: Session, user: User, stop_id: int) -> Reply:
    stop = itinerary_api.get_owned_item(stop_id, user, session)
    title = stop.title
    itinerary_api.delete_item(item_id=stop_id, user=user, session=session)
    return Reply(title="Stop removed", description=f"{title} is off the plan. Its expenses and reminders were kept.")


def bookmark_stop(session: Session, user: User, stop_id: int) -> Reply:
    response = Response()
    place = saved_api.save_stop(item_id=stop_id, response=response, user=user, session=session)
    new = response.status_code == 201
    return Reply(
        title="Saved" if new else "Already saved",
        description=f"🔖 **{place.name}** is in your saved places.",
        color=GREEN,
    )


# ---------------------------------------------------------------------------
# money
# ---------------------------------------------------------------------------


def _bar(pct: float, width: int = 12) -> str:
    filled = max(0, min(width, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def add_expense(
    session: Session,
    user: User,
    *,
    trip_id: int,
    amount: float,
    description: str,
    category: ExpenseCategory | None = None,
    date_text: str | None = None,
    planned: bool = False,
    stop_id: int | None = None,
    currency: str | None = None,
) -> Reply:
    if amount <= 0:
        raise UserError("The amount has to be more than zero.")
    trip = _trip(session, user, trip_id)
    spend_date = parse_date(date_text, near=trip.start_date) if date_text else today_in(trip.timezone)
    payload = ExpenseCreate(
        description=description.strip(),
        amount=round(amount, 2),
        category=category or ExpenseCategory.other,
        spend_date=spend_date,
        is_planned=planned,
        activity_id=stop_id,
        currency=currency.strip().upper()[:3] if currency else None,
    )
    exp = expenses_api.create_expense(trip_id=trip.id, payload=payload, user=user, session=session)
    summary = trips_api.trip_summary(trip_id=trip.id, user=user, session=session)
    left = ""
    if summary.total_budget:
        left = f"\n{money(summary.remaining, trip.base_currency)} left of {money(summary.total_budget, trip.base_currency)}"
    kind = "Planned" if exp.is_planned else "Spent"
    return Reply(
        title=f"{kind}: {money(exp.amount, exp.currency)}",
        description=f"{CATEGORY_ICON.get(exp.category.value, '💸')} {exp.description} · {day_label(exp.spend_date)}{left}",
        color=GREEN,
    )


def remove_expense(session: Session, user: User, expense_id: int) -> Reply:
    exp = expenses_api.get_owned_expense(expense_id, user, session)
    text = f"{exp.description} ({money(exp.amount, exp.currency)})"
    expenses_api.delete_expense(expense_id=expense_id, user=user, session=session)
    return Reply(title="Expense removed", description=text)


def show_budget(session: Session, user: User, trip_id: int) -> Reply:
    trip = _trip(session, user, trip_id)
    s = trips_api.trip_summary(trip_id=trip.id, user=user, session=session)
    cur = trip.base_currency
    lines = []
    if s.total_budget:
        lines.append(f"{_bar(s.pct_used)} **{s.pct_used:.0f}%** used")
        lines.append(f"Spent {money(s.total_spent, cur)} of {money(s.total_budget, cur)} · "
                     f"**{money(s.remaining, cur)} left**")
    else:
        lines.append(f"Spent {money(s.total_spent, cur)} · no budget set")
    if s.total_planned:
        lines.append(f"Planned (not spent yet): {money(s.total_planned, cur)}")

    fields = []
    if s.by_category:
        fields.append(("By category", "\n".join(
            f"{CATEGORY_ICON.get(c.category.value, '💸')} {c.category.value}: {money(c.spent, cur)}"
            + (f" · planned {money(c.planned, cur)}" if c.planned else "")
            for c in s.by_category)))
    recent = expenses_api.list_expenses(trip_id=trip.id, user=user, session=session)[:6]
    if recent:
        fields.append(("Latest", "\n".join(
            f"{short_day(e.spend_date)} · {e.description[:40]} · {money(e.amount, e.currency)}"
            + (" _(planned)_" if e.is_planned else "") for e in recent)))
    if s.daily_spend:
        avg = s.total_spent / len(s.daily_spend)
        fields.append(("Daily burn", f"{money(avg, cur)} a day across {len(s.daily_spend)} day(s) with spending"))

    mixed = any(e.currency != cur for e in recent)
    return Reply(
        title=f"💰 {trip.name}",
        description="\n".join(lines),
        fields=fields,
        footer="Other currencies are added as-is (no exchange rates yet)." if mixed else None,
    )


# ---------------------------------------------------------------------------
# reminders
# ---------------------------------------------------------------------------


def _when_line(r) -> str:
    local = utc_to_wall(r.remind_at, r.effective_timezone)
    return (f"{day_label(local.date())}, {clock(local.time())} {zone_label(r.effective_timezone)}"
            f" · {discord_time(r.remind_at)} your time ({discord_time(r.remind_at, 'R')})")


def remind_at(
    session: Session,
    user: User,
    *,
    trip_id: int,
    when: str,
    message: str,
    timezone: str | None = None,
    kind: ReminderType | None = None,
) -> Reply:
    trip = _trip(session, user, trip_id)
    local = parse_when(when, near=trip.start_date)
    payload = ReminderCreate(message=message.strip(), type=kind or ReminderType.task, remind_at=local, timezone=timezone)
    r = reminders_api.create_reminder(trip_id=trip.id, payload=payload, user=user, session=session)
    past = "\n⚠️ That time has already passed, so it's due now." if r.remind_at <= utcnow() else ""
    return Reply(title=f"⏰ {r.message}", description=f"{_when_line(r)}\nI'll DM you then.{past}", color=GREEN)


def remind_before(
    session: Session, user: User, *, trip_id: int, stop_id: int, before: str, message: str | None = None
) -> Reply:
    trip = _trip(session, user, trip_id)
    minutes = parse_duration(before)
    stop = itinerary_api.get_owned_item(stop_id, user, session)
    text = (message or "").strip() or f"{stop.title} in {format_minutes(minutes)}"
    payload = ReminderCreate(message=text, type=ReminderType.departure, offset_minutes=minutes, activity_id=stop_id)
    r = reminders_api.create_reminder(trip_id=trip.id, payload=payload, user=user, session=session)
    return Reply(
        title=f"⏰ {r.message}",
        description=f"{format_minutes(minutes)} before **{stop.title}**\n{_when_line(r)}\n"
        "If the stop moves, this reminder moves with it.",
        color=GREEN,
    )


def list_reminder_rows(session: Session, user: User, trip_id: int | None = None):
    """(trip, ReminderRead) pairs, pending first, soonest first."""
    trips = [_trip(session, user, trip_id)] if trip_id else _trips(session, user)
    rows = [(t, r) for t in trips for r in reminders_api.list_reminders(trip_id=t.id, user=user, session=session)]
    rows.sort(key=lambda tr: (tr[1].status != ReminderStatus.pending, tr[1].remind_at))
    return rows


def list_reminders(session: Session, user: User, trip_id: int | None = None) -> Reply:
    rows = list_reminder_rows(session, user, trip_id)
    if not rows:
        return Reply(title="No reminders", description="Add one with `/remind at` or `/remind before`.")
    now = utcnow()
    lines = []
    for trip, r in rows[:25]:
        icon = {"done": "✅", "dismissed": "➖"}.get(r.status.value) or ("🔔" if r.remind_at <= now else "⏰")
        head = f"{icon} **{r.message}**" + ("" if trip_id else f" · {trip.name}")
        if r.offset_minutes is not None:
            head += f" _({format_minutes(r.offset_minutes)} before a stop)_"
        lines.append(head)
        lines.append(_when_line(r))
        problems = [d for d in r.deliveries if d.status.value in ("failed", "skipped") and d.last_error]
        for d in problems[:2]:
            lines.append(f"⚠️ {d.channel}: {d.last_error[:120]}")
    return Reply(title="Reminders", description=_clip(lines), footer="Mark one done: /remind done")


def set_reminder_status(session: Session, user: User, reminder_id: int, status: ReminderStatus) -> Reply:
    r = reminders_api.update_reminder(
        reminder_id=reminder_id, payload=ReminderUpdate(status=status), user=user, session=session
    )
    return Reply(title=f"{'✅' if status == ReminderStatus.done else '➖'} {r.message}", description=f"Marked {status.value}.")


def delete_reminder(session: Session, user: User, reminder_id: int) -> Reply:
    r = reminders_api.get_owned_reminder(reminder_id, user, session)
    text = r.message
    reminders_api.delete_reminder(reminder_id=reminder_id, user=user, session=session)
    return Reply(title="Reminder deleted", description=text)


# ---------------------------------------------------------------------------
# saved places
# ---------------------------------------------------------------------------


def _place_line(p) -> str:
    stars = "⭐" * (p.rating or 0)
    line = f"{CATEGORY_ICON.get(p.category.value, '📍')} **{p.name}**"
    if stars:
        line += f" {stars}"
    line += " · ✅ been there" if p.status == PlaceStatus.visited else ""
    if p.tags:
        line += " · " + " ".join(f"#{t.replace(' ', '-')}" for t in p.tags[:5])
    if p.address and p.address != p.name:
        line += f"\n  {p.address[:80]}"
    if p.in_trips:
        line += "\n  On " + ", ".join(f"{t.trip_name} ({short_day(t.date)})" for t in p.in_trips[:3])
    return line


def save_place(
    session: Session,
    user: User,
    *,
    name: str,
    category: ItineraryCategory | None = None,
    tags: str | None = None,
    notes: str | None = None,
    location: str | None = None,
    place: dict | None = None,
) -> Reply:
    payload = SavedPlaceCreate(
        name=name.strip(),
        category=category or ItineraryCategory.activity,
        tags=parse_tags(tags),
        notes=notes,
        address=(place["address"][:300] if place else (location or None)),
        place_id=place["place_id"] if place else None,
        lat=place["lat"] if place else None,
        lng=place["lng"] if place else None,
    )
    p = saved_api.create_place(payload=payload, user=user, session=session)
    return Reply(title="🔖 Saved", description=_place_line(p), footer="Put it on a trip: /saved trip", color=GREEN)


def list_saved(session: Session, user: User, status: PlaceStatus | None = None, tag: str | None = None) -> Reply:
    places = saved_api.list_places(status=status, tag=tag, collection_id=None, q=None, user=user, session=session)
    if not places:
        return Reply(title="No saved places", description="Save one with `/saved add`.")
    # Places you've visited on a trip but not marked yet come first, like the web app.
    today = date.today()
    def overdue(p) -> bool:
        return p.status == PlaceStatus.want and any(t.date < today for t in p.in_trips)
    places = sorted(places, key=lambda p: not overdue(p))
    lines = []
    for p in places[:20]:
        lines.append(_place_line(p) + ("\n  👉 You were there. `/saved visited` to rate it." if overdue(p) else ""))
    title = "Saved places" + (f" · #{tag}" if tag else "") + (f" · {status.value}" if status else "")
    return Reply(title=title, description=_clip(lines))


def saved_to_trip(
    session: Session, user: User, *, saved_id: int, trip_id: int, date_text: str, start: str | None = None
) -> Reply:
    trip = _trip(session, user, trip_id)
    d = parse_date(date_text, near=trip.start_date)
    payload = AddToTrip(trip_id=trip.id, date=d, start_time=parse_time(start) if start else None)
    stop = saved_api.add_to_trip(saved_id=saved_id, payload=payload, user=user, session=session)
    return Reply(title="Added to the trip", description=f"{trip.name} · {day_label(stop.date)}\n{_stop_line(stop, trip)}", color=GREEN)


def mark_visited(session: Session, user: User, saved_id: int, rating: int | None = None) -> Reply:
    p = saved_api.update_place(
        saved_id=saved_id, payload=SavedPlaceUpdate(status=PlaceStatus.visited, rating=rating), user=user, session=session
    )
    return Reply(title="✅ Been there", description=_place_line(p), color=GREEN)


def remove_saved(session: Session, user: User, saved_id: int) -> Reply:
    p = saved_api.get_owned_place(saved_id, user, session)
    name = p.name
    saved_api.delete_place(saved_id=saved_id, user=user, session=session)
    return Reply(title="Removed from saved places", description=f"{name}. Stops made from it stay on their trips.")


def nearby(session: Session, user: User, trip_id: int) -> Reply:
    trip = _trip(session, user, trip_id)
    hits = saved_api.nearby_for_trip(trip_id=trip.id, user=user, session=session)
    if not hits:
        return Reply(
            title="Nothing nearby",
            description="None of your want-to-go places are within 30 km of this trip's stops "
            "(stops need a location for this to work).",
        )
    lines = [f"**{h.name}** · {h.distance_km} km from {h.near_stop}" for h in hits]
    return Reply(title=f"📍 Near {trip.name}", description=_clip(lines), footer="Add one: /saved trip")


# ---------------------------------------------------------------------------
# autocomplete choices: (label, id), at most 25, labels ≤ 100 chars
# ---------------------------------------------------------------------------


def _match(current: str, *texts: str) -> bool:
    c = (current or "").strip().lower()
    return not c or any(c in (t or "").lower() for t in texts)


def trip_choices(session: Session, user: User, current: str) -> list[tuple[str, int]]:
    trips = sorted(_trips(session, user), key=lambda t: (t.end_date < date.today(), t.start_date))
    return [(f"{t.name} · {short_day(t.start_date)}–{short_day(t.end_date)} {t.end_date.year}"[:100], t.id)
            for t in trips if _match(current, t.name, t.destination)][:25]


def stop_choices(session: Session, user: User, trip_id: int | None, current: str) -> list[tuple[str, int]]:
    if not trip_id:
        return []
    try:
        trip = _trip(session, user, trip_id)
    except HTTPException:
        return []
    stops = itinerary_api.list_items(trip_id=trip.id, user=user, session=session)
    out = []
    for s in stops:
        if _match(current, s.title, s.location_name or ""):
            when = f" {clock(s.start_time)}" if s.start_time else ""
            out.append((f"{short_day(s.date)}{when} · {s.title}"[:100], s.id))
    return out[:25]


def saved_choices(session: Session, user: User, current: str, status: PlaceStatus | None = None) -> list[tuple[str, int]]:
    q = select(SavedPlace).where(SavedPlace.user_id == user.id)
    if status:
        q = q.where(SavedPlace.status == status)
    places = session.exec(q.order_by(SavedPlace.updated_at.desc())).all()  # type: ignore[attr-defined]
    return [
        ((p.name + (f" · {p.address}" if p.address else ""))[:100], p.id)
        for p in places
        if _match(current, p.name, p.address or "", " ".join(p.tags))
    ][:25]


def reminder_choices(session: Session, user: User, current: str, pending_only: bool = True) -> list[tuple[str, int]]:
    rows = list_reminder_rows(session, user)
    out = []
    for trip, r in rows:
        if pending_only and r.status != ReminderStatus.pending:
            continue
        if _match(current, r.message, trip.name):
            local = utc_to_wall(r.remind_at, r.effective_timezone)
            out.append((f"{r.message} · {short_day(local.date())} {clock(local.time())} · {trip.name}"[:100], r.id))
    return out[:25]


def expense_choices(session: Session, user: User, trip_id: int | None, current: str) -> list[tuple[str, int]]:
    if not trip_id:
        return []
    try:
        trip = _trip(session, user, trip_id)
    except HTTPException:
        return []
    rows = session.exec(
        select(Expense).where(Expense.trip_id == trip.id).order_by(Expense.spend_date.desc(), Expense.id.desc())  # type: ignore[union-attr]
    ).all()
    return [(f"{short_day(e.spend_date)} · {e.description} · {money(e.amount, e.currency)}"[:100], e.id)
            for e in rows if _match(current, e.description)][:25]
