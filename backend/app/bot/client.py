"""The Discord side: slash commands, pickers and buttons.

Everything here is presentation. The work happens in app/bot/actions.py,
which runs on a thread (asyncio.to_thread) because the database layer is
synchronous and the bot's event loop must keep answering Discord's
heartbeats. Every reply is ephemeral (only the person who ran the command
sees it) unless they pass share:True, because trips are personal.

Commands work in servers, in DMs with the bot, and in group DMs, and the app
can be installed to a server or to a person's own account.
"""

import asyncio
import logging
import re
from functools import lru_cache
from typing import Awaitable, Callable, Optional
from zoneinfo import available_timezones

import discord
from discord import app_commands
from sqlmodel import Session

from .. import database
from ..geo import GeoError
from ..models import ExpenseCategory, ItineraryCategory, PlaceStatus, ReminderStatus, ReminderType
from ..notify.channels import DONE_BUTTON_PREFIX
from . import actions
from .actions import Reply, explain
from .identity import get_or_create_user
from .parsing import ParseError, parse_date

log = logging.getLogger("onetrip.bot")

ANYWHERE = app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True)
INSTALLS = app_commands.AppInstallationType(guild=True, user=True)
RED = 0xB3261E


# ---------------------------------------------------------------------------
# plumbing: run an action for the person who clicked, render a Reply
# ---------------------------------------------------------------------------


async def call(interaction: discord.Interaction, fn: Callable[..., object], *args, **kwargs):
    """Run actions.fn(session, user, …) on a worker thread."""
    discord_id, name = interaction.user.id, interaction.user.display_name

    def work():
        with Session(database.engine) as session:
            user = get_or_create_user(session, discord_id, name)
            return fn(session, user, *args, **kwargs)

    return await asyncio.to_thread(work)


def to_embed(reply: Reply) -> discord.Embed:
    embed = discord.Embed(title=reply.title[:256], description=reply.description or None, color=reply.color)
    for name, value in reply.fields[:25]:
        embed.add_field(name=name[:256], value=(value or "—")[:1024], inline=False)
    if reply.footer:
        embed.set_footer(text=reply.footer[:2048])
    return embed


def error_reply(exc: BaseException) -> Reply:
    message = explain(exc)
    if message is None:
        log.exception("command failed", exc_info=exc)
        message = "Something went wrong on my side. Try again in a moment."
    return Reply(title="Couldn't do that", description=message, color=RED)


async def run(interaction: discord.Interaction, fn, *args, share: bool = False, **kwargs) -> None:
    """Defer (Discord wants an answer within 3 s), do the work, send the reply."""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=not share, thinking=True)
    try:
        reply = await call(interaction, fn, *args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — every failure becomes a readable reply
        reply = error_reply(exc)
    await interaction.followup.send(embed=to_embed(reply), ephemeral=not share)


async def safe(coro: Awaitable[Reply]) -> Reply:
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        return error_reply(exc)


# ---------------------------------------------------------------------------
# "Which place did you mean?" — one OpenStreetMap search, then a menu
# ---------------------------------------------------------------------------


class PlacePicker(discord.ui.View):
    def __init__(self, owner_id: int, results: list[dict], finish: Callable[[Optional[dict]], Awaitable[Reply]]):
        super().__init__(timeout=300)
        self.owner_id, self.results, self.finish = owner_id, results, finish
        options = [
            discord.SelectOption(label=(r["label"] or r["name"])[:100], description=r["address"][:100], value=str(i))
            for i, r in enumerate(results)
        ]
        options.append(
            discord.SelectOption(label="None of these", description="Keep what I typed, without a map location", value="none")
        )
        self.menu = discord.ui.Select(placeholder="Which place did you mean?", options=options)
        self.menu.callback = self.picked  # type: ignore[method-assign]
        self.add_item(self.menu)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    async def picked(self, interaction: discord.Interaction) -> None:
        value = self.menu.values[0]
        place = None if value == "none" else self.results[int(value)]
        self.stop()
        await interaction.response.defer()
        reply = await safe(self.finish(place))
        await interaction.edit_original_response(embed=to_embed(reply), view=None)


async def with_place(
    interaction: discord.Interaction, query: str, finish: Callable[[Optional[dict]], Awaitable[Reply]]
) -> None:
    """Search once; 1 result is used as is, several get a menu, none falls back to text."""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        results = await asyncio.to_thread(actions.search_places, query)
        note = None if results else f"No map match for “{query}”, so it's saved as text."
    except GeoError as exc:
        results, note = [], f"Place search is unavailable ({exc}), so it's saved as text."

    if len(results) > 1:
        view = PlacePicker(interaction.user.id, results, finish)
        prompt = Reply(title=f"📍 “{query}”", description="Pick the right one. Its location sets the time zone.")
        await interaction.followup.send(embed=to_embed(prompt), view=view, ephemeral=True)
        return
    reply = await safe(finish(results[0] if results else None))
    if note and reply.color != RED:
        reply.footer = note
    await interaction.followup.send(embed=to_embed(reply), ephemeral=True)


class ConfirmDelete(discord.ui.View):
    def __init__(self, owner_id: int, action: Callable[[], Awaitable[Reply]]):
        super().__init__(timeout=120)
        self.owner_id, self.action = owner_id, action

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.defer()
        reply = await safe(self.action())
        await interaction.edit_original_response(embed=to_embed(reply), view=None)

    @discord.ui.button(label="Keep it", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(embed=to_embed(Reply(title="Nothing deleted")), view=None)


class ReminderDoneButton(
    discord.ui.DynamicItem[discord.ui.Button], template=re.escape(DONE_BUTTON_PREFIX) + r"(?P<id>\d+)"
):
    """The "Mark done" button on reminder DMs. The worker sends those DMs over
    plain REST (app/notify/channels.py); a DynamicItem lets this process
    handle the clicks even after a restart, by matching the custom_id."""

    def __init__(self, reminder_id: int):
        super().__init__(
            discord.ui.Button(
                label="Mark done", style=discord.ButtonStyle.success, custom_id=f"{DONE_BUTTON_PREFIX}{reminder_id}"
            )
        )
        self.reminder_id = reminder_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            await call(interaction, actions.set_reminder_status, self.reminder_id, ReminderStatus.done)
        except Exception as exc:  # noqa: BLE001
            await interaction.followup.send(embed=to_embed(error_reply(exc)), ephemeral=True)
            return
        done = discord.ui.View()
        done.add_item(discord.ui.Button(label="Done", emoji="✅", style=discord.ButtonStyle.success, disabled=True))
        await interaction.edit_original_response(view=done)


# ---------------------------------------------------------------------------
# autocomplete
# ---------------------------------------------------------------------------


async def _choices(interaction: discord.Interaction, fn, *args) -> list[app_commands.Choice[int]]:
    try:
        rows = await call(interaction, fn, *args)
    except Exception:  # noqa: BLE001 — a failed suggestion list just shows nothing
        log.exception("autocomplete failed")
        return []
    return [app_commands.Choice(name=label, value=value) for label, value in rows]


def _picked_trip(interaction: discord.Interaction) -> int | None:
    value = getattr(interaction.namespace, "trip", None)
    return value if isinstance(value, int) else None


async def trip_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.trip_choices, current)


async def stop_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.stop_choices, _picked_trip(interaction), current)


async def expense_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.expense_choices, _picked_trip(interaction), current)


async def saved_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.saved_choices, current)


async def want_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.saved_choices, current, PlaceStatus.want)


async def pending_reminder_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.reminder_choices, current, True)


async def any_reminder_ac(interaction: discord.Interaction, current: str):
    return await _choices(interaction, actions.reminder_choices, current, False)


@lru_cache(maxsize=1)
def _zones() -> list[str]:
    return sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/")))


async def zone_ac(_interaction: discord.Interaction, current: str):
    c = current.strip().lower().replace(" ", "_")
    hits = [z for z in _zones() if c in z.lower()] if c else ["America/New_York", "Europe/London", "Asia/Tokyo"]
    return [app_commands.Choice(name=z, value=z) for z in hits[:25]]


# ---------------------------------------------------------------------------
# /trip
# ---------------------------------------------------------------------------

trip_group = app_commands.Group(name="trip", description="Create and look at your trips")


@trip_group.command(name="new", description="Start a trip")
@app_commands.describe(
    name="What you call it, e.g. Tokyo in the fall",
    destination="Where you're going. Its location sets the trip's time zone",
    start="First day, e.g. 2026-11-03 or Nov 3",
    end="Last day",
    budget="Total budget (optional)",
    currency="3-letter code, default USD",
    timezone="Skip the place search and use this zone",
)
@app_commands.autocomplete(timezone=zone_ac)
async def trip_new(
    interaction: discord.Interaction,
    name: app_commands.Range[str, 1, 100],
    destination: app_commands.Range[str, 1, 120],
    start: str,
    end: str,
    budget: Optional[app_commands.Range[float, 0.0, 100_000_000.0]] = None,
    currency: Optional[app_commands.Range[str, 3, 3]] = None,
    timezone: Optional[str] = None,
):
    kwargs = dict(name=name, destination=destination, start=start, end=end, budget=budget, currency=currency)
    try:  # bad dates fail now, before a place search
        parse_date(end, near=parse_date(start))
    except ParseError as exc:
        await interaction.response.send_message(embed=to_embed(error_reply(exc)), ephemeral=True)
        return
    if timezone:
        await run(interaction, actions.create_trip, timezone=timezone, **kwargs)
        return
    await with_place(interaction, destination, lambda place: call(interaction, actions.create_trip, place=place, **kwargs))


@trip_group.command(name="list", description="All your trips")
async def trip_list(interaction: discord.Interaction):
    await run(interaction, actions.list_trips)


@trip_group.command(name="show", description="A trip at a glance: days, budget, next reminder")
@app_commands.describe(trip="Which trip", share="Post it for everyone in this channel")
@app_commands.autocomplete(trip=trip_ac)
async def trip_show(interaction: discord.Interaction, trip: int, share: bool = False):
    await run(interaction, actions.show_trip, trip, share=share)


@trip_group.command(name="timezone", description="Fix a trip's time zone (times stay as typed)")
@app_commands.describe(trip="Which trip", timezone="IANA zone, e.g. Asia/Tokyo")
@app_commands.autocomplete(trip=trip_ac, timezone=zone_ac)
async def trip_timezone(interaction: discord.Interaction, trip: int, timezone: str):
    await run(interaction, actions.set_trip_timezone, trip, timezone)


@trip_group.command(name="delete", description="Delete a trip with its stops, expenses and reminders")
@app_commands.describe(trip="Which trip")
@app_commands.autocomplete(trip=trip_ac)
async def trip_delete(interaction: discord.Interaction, trip: int):
    view = ConfirmDelete(interaction.user.id, lambda: call(interaction, actions.delete_trip, trip))
    prompt = Reply(title="Delete this trip?", description="Its stops, expenses and reminders go too. This can't be undone.", color=RED)
    await interaction.response.send_message(embed=to_embed(prompt), view=view, ephemeral=True)


# ---------------------------------------------------------------------------
# /stop
# ---------------------------------------------------------------------------

stop_group = app_commands.Group(name="stop", description="The itinerary: places and times")


@stop_group.command(name="add", description="Add a stop to a day of a trip")
@app_commands.describe(
    trip="Which trip",
    date="Which day, e.g. Nov 4",
    title="What it is, e.g. Flight to Tokyo",
    time="Start time, e.g. 10:30am (in the stop's local time)",
    end="End time",
    category="Kind of stop",
    location="Where. Searched on OpenStreetMap; a place in another zone gets that zone",
    notes="Anything else",
)
@app_commands.autocomplete(trip=trip_ac)
async def stop_add(
    interaction: discord.Interaction,
    trip: int,
    date: str,
    title: app_commands.Range[str, 1, 200],
    time: Optional[str] = None,
    end: Optional[str] = None,
    category: Optional[ItineraryCategory] = None,
    location: Optional[app_commands.Range[str, 1, 200]] = None,
    notes: Optional[app_commands.Range[str, 1, 2000]] = None,
):
    kwargs = dict(trip_id=trip, date_text=date, title=title, start=time, end=end, category=category, notes=notes)
    if not location:
        await run(interaction, actions.add_stop, **kwargs)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:  # a wrong trip or a bad date fails before the place search
        await call(interaction, actions.check_stop, trip, date, time, end)
    except Exception as exc:  # noqa: BLE001
        await interaction.followup.send(embed=to_embed(error_reply(exc)), ephemeral=True)
        return
    await with_place(
        interaction, location, lambda place: call(interaction, actions.add_stop, location=location, place=place, **kwargs)
    )


@stop_group.command(name="list", description="A trip's day-by-day plan")
@app_commands.describe(trip="Which trip", day="Just one day, e.g. Nov 4", share="Post it for everyone in this channel")
@app_commands.autocomplete(trip=trip_ac)
async def stop_list(interaction: discord.Interaction, trip: int, day: Optional[str] = None, share: bool = False):
    await run(interaction, actions.show_itinerary, trip, day, share=share)


@stop_group.command(name="remove", description="Take a stop off the plan (its expenses and reminders stay)")
@app_commands.describe(trip="Which trip", stop="Which stop")
@app_commands.autocomplete(trip=trip_ac, stop=stop_ac)
async def stop_remove(interaction: discord.Interaction, trip: int, stop: int):
    await run(interaction, actions.remove_stop, stop)


@stop_group.command(name="save", description="Bookmark a stop in your saved places")
@app_commands.describe(trip="Which trip", stop="Which stop")
@app_commands.autocomplete(trip=trip_ac, stop=stop_ac)
async def stop_save(interaction: discord.Interaction, trip: int, stop: int):
    await run(interaction, actions.bookmark_stop, stop)


# ---------------------------------------------------------------------------
# /expense and /budget
# ---------------------------------------------------------------------------

expense_group = app_commands.Group(name="expense", description="Money in and out of a trip")


@expense_group.command(name="add", description="Log what you spent (or plan to)")
@app_commands.describe(
    trip="Which trip",
    amount="How much",
    description="What for",
    category="Kind of spending",
    date="When (default: today in the trip's zone)",
    planned="A planned cost, not spent yet",
    stop="Tie it to a stop, e.g. dinner's bill",
    currency="3-letter code (default: the trip's)",
)
@app_commands.autocomplete(trip=trip_ac, stop=stop_ac)
async def expense_add(
    interaction: discord.Interaction,
    trip: int,
    amount: app_commands.Range[float, 0.01, 100_000_000.0],
    description: app_commands.Range[str, 1, 200],
    category: Optional[ExpenseCategory] = None,
    date: Optional[str] = None,
    planned: bool = False,
    stop: Optional[int] = None,
    currency: Optional[app_commands.Range[str, 3, 3]] = None,
):
    await run(
        interaction, actions.add_expense, trip_id=trip, amount=amount, description=description, category=category,
        date_text=date, planned=planned, stop_id=stop, currency=currency,
    )


@expense_group.command(name="remove", description="Delete an expense")
@app_commands.describe(trip="Which trip", expense="Which expense")
@app_commands.autocomplete(trip=trip_ac, expense=expense_ac)
async def expense_remove(interaction: discord.Interaction, trip: int, expense: int):
    await run(interaction, actions.remove_expense, expense)


@app_commands.command(name="budget", description="Spent vs budget, by category, with the latest expenses")
@app_commands.describe(trip="Which trip", share="Post it for everyone in this channel")
@app_commands.autocomplete(trip=trip_ac)
async def budget(interaction: discord.Interaction, trip: int, share: bool = False):
    await run(interaction, actions.show_budget, trip, share=share)


# ---------------------------------------------------------------------------
# /remind
# ---------------------------------------------------------------------------

remind_group = app_commands.Group(name="remind", description="Reminders, sent to you as DMs")


@remind_group.command(name="at", description="Remind me at a date and time")
@app_commands.describe(
    trip="Which trip",
    when="e.g. Nov 9 8:30pm (in the trip's zone unless you pick one)",
    message="What to remind you about",
    timezone="Read the time in this zone instead",
    kind="Task, departure or budget",
)
@app_commands.autocomplete(trip=trip_ac, timezone=zone_ac)
async def remind_at(
    interaction: discord.Interaction,
    trip: int,
    when: str,
    message: app_commands.Range[str, 1, 300],
    timezone: Optional[str] = None,
    kind: Optional[ReminderType] = None,
):
    await run(interaction, actions.remind_at, trip_id=trip, when=when, message=message, timezone=timezone, kind=kind)


@remind_group.command(name="before", description="Remind me some time before a stop (follows it if it moves)")
@app_commands.describe(trip="Which trip", stop="Which stop", before="e.g. 3h, 90m, 1d", message="Default: '<stop> in <time>'")
@app_commands.autocomplete(trip=trip_ac, stop=stop_ac)
async def remind_before(
    interaction: discord.Interaction,
    trip: int,
    stop: int,
    before: str,
    message: Optional[app_commands.Range[str, 1, 300]] = None,
):
    await run(interaction, actions.remind_before, trip_id=trip, stop_id=stop, before=before, message=message)


@remind_group.command(name="list", description="Your reminders, with any delivery problems")
@app_commands.describe(trip="Only this trip")
@app_commands.autocomplete(trip=trip_ac)
async def remind_list(interaction: discord.Interaction, trip: Optional[int] = None):
    await run(interaction, actions.list_reminders, trip)


@remind_group.command(name="done", description="Mark a reminder done")
@app_commands.describe(reminder="Which reminder")
@app_commands.autocomplete(reminder=pending_reminder_ac)
async def remind_done(interaction: discord.Interaction, reminder: int):
    await run(interaction, actions.set_reminder_status, reminder, ReminderStatus.done)


@remind_group.command(name="delete", description="Delete a reminder")
@app_commands.describe(reminder="Which reminder")
@app_commands.autocomplete(reminder=any_reminder_ac)
async def remind_delete(interaction: discord.Interaction, reminder: int):
    await run(interaction, actions.delete_reminder, reminder)


# ---------------------------------------------------------------------------
# /saved
# ---------------------------------------------------------------------------

saved_group = app_commands.Group(name="saved", description="Places worth the trip, before there's a trip")


@saved_group.command(name="add", description="Save a place you want to go")
@app_commands.describe(
    name="Your name for it",
    location="Where it is (searched on OpenStreetMap)",
    category="Kind of place",
    tags="Comma-separated, e.g. ramen, late night",
    notes="Anything else",
)
async def saved_add(
    interaction: discord.Interaction,
    name: app_commands.Range[str, 1, 120],
    location: Optional[app_commands.Range[str, 1, 200]] = None,
    category: Optional[ItineraryCategory] = None,
    tags: Optional[app_commands.Range[str, 1, 300]] = None,
    notes: Optional[app_commands.Range[str, 1, 1000]] = None,
):
    kwargs = dict(name=name, category=category, tags=tags, notes=notes)
    if not location:
        await run(interaction, actions.save_place, **kwargs)
        return
    await with_place(
        interaction, location, lambda place: call(interaction, actions.save_place, location=location, place=place, **kwargs)
    )


@saved_group.command(name="list", description="Your saved places")
@app_commands.describe(status="Want to go or been there", tag="Only this tag")
async def saved_list(interaction: discord.Interaction, status: Optional[PlaceStatus] = None, tag: Optional[str] = None):
    await run(interaction, actions.list_saved, status, tag)


@saved_group.command(name="trip", description="Put a saved place on a day of a trip")
@app_commands.describe(place="Which saved place", trip="Which trip", date="Which day", time="Start time (optional)")
@app_commands.autocomplete(place=saved_ac, trip=trip_ac)
async def saved_trip(interaction: discord.Interaction, place: int, trip: int, date: str, time: Optional[str] = None):
    await run(interaction, actions.saved_to_trip, saved_id=place, trip_id=trip, date_text=date, start=time)


@saved_group.command(name="visited", description="Mark a saved place as been-there, and rate it")
@app_commands.describe(place="Which saved place", rating="1 to 5 stars")
@app_commands.autocomplete(place=want_ac)
async def saved_visited(
    interaction: discord.Interaction, place: int, rating: Optional[app_commands.Range[int, 1, 5]] = None
):
    await run(interaction, actions.mark_visited, place, rating)


@saved_group.command(name="nearby", description="Want-to-go places within 30 km of a trip's stops")
@app_commands.describe(trip="Which trip")
@app_commands.autocomplete(trip=trip_ac)
async def saved_nearby(interaction: discord.Interaction, trip: int):
    await run(interaction, actions.nearby, trip)


@saved_group.command(name="remove", description="Forget a saved place (stops made from it stay)")
@app_commands.describe(place="Which saved place")
@app_commands.autocomplete(place=saved_ac)
async def saved_remove(interaction: discord.Interaction, place: int):
    await run(interaction, actions.remove_saved, place)


# ---------------------------------------------------------------------------
# /help
# ---------------------------------------------------------------------------

HELP = Reply(
    title="🧳 One Trip",
    description="Plan the days, mind the budget, never miss a departure.",
    fields=[
        ("Trips", "`/trip new` · `/trip list` · `/trip show` · `/trip timezone` · `/trip delete`"),
        ("Itinerary", "`/stop add` · `/stop list` · `/stop remove` · `/stop save`"),
        ("Money", "`/expense add` · `/expense remove` · `/budget`"),
        ("Reminders", "`/remind at` · `/remind before` · `/remind list` · `/remind done` · `/remind delete`"),
        ("Saved places", "`/saved add` · `/saved list` · `/saved trip` · `/saved visited` · `/saved nearby`"),
        ("Getting reminders", "They arrive as DMs from this bot, with a Mark done button. Discord only "
                              "delivers them if you share a server with the bot and allow DMs from its members."),
        ("Times", "Stop and reminder times are local to the trip (or the stop). DMs also show the time in "
                  "your own zone."),
    ],
)


@app_commands.command(name="help", description="What One Trip can do")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(embed=to_embed(HELP), ephemeral=True)


# ---------------------------------------------------------------------------
# the client
# ---------------------------------------------------------------------------

COMMANDS = [trip_group, stop_group, expense_group, budget, remind_group, saved_group, help_cmd]


class OneTripBot(discord.Client):
    def __init__(self, guild_id: int | None = None):
        # Slash commands need no gateway intents: Discord sends interactions regardless.
        super().__init__(intents=discord.Intents.none())
        self.guild_id = guild_id
        self.tree = app_commands.CommandTree(self, allowed_contexts=ANYWHERE, allowed_installs=INSTALLS)
        for command in COMMANDS:
            self.tree.add_command(command)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(ReminderDoneButton)
        if self.guild_id:
            # Dev: commands in one test server update instantly.
            guild = discord.Object(id=self.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
        else:
            synced = await self.tree.sync()
        log.info("synced %d commands%s", len(synced), f" to guild {self.guild_id}" if self.guild_id else " globally")

    async def on_ready(self) -> None:
        log.info("signed in as %s (%s)", self.user, getattr(self.user, "id", "?"))
