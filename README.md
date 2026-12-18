# One Trip for Discord

[![CI](https://github.com/EMoon-03/One-Trip/actions/workflows/ci.yml/badge.svg?branch=discord)](https://github.com/EMoon-03/One-Trip/actions/workflows/ci.yml)

*Plan the days, mind the budget, never miss a departure. Without leaving Discord.*

A travel itinerary, budget and reminders bot. One **Trip** is the hub; stops, expenses and reminders all hang off it. Reminders arrive as **DMs from the bot** at the right moment in the right time zone, with a **Mark done** button, whether or not you have Discord open.

> This is the **Discord edition** (branch `discord`). The web edition (React + TypeScript frontend, same backend) lives on [`main`](https://github.com/EMoon-03/One-Trip/tree/main).

**Stack:** Python · discord.py 2.7 (slash commands, user-installable app) · SQLModel · MySQL (or SQLite for zero-config dev) · a background worker that sends DMs over Discord's REST API · OpenStreetMap place search · offline time-zone lookup.

```
 Discord app                     bot (python -m app.bot)                   worker (python -m app.worker)
┌───────────────┐  gateway  ┌──────────────────────────────┐            ┌──────────────────────────────┐
│ /trip /stop   │──────────▶│ client.py  slash commands,   │            │ every 20s:                   │
│ /remind …     │◀──────────│            pickers, buttons  │            │  fan out due reminders       │
│               │  replies  │ actions.py  calls the routers│            │  deliver · retry · record    │
│ 🔔 DM + button│           │            as a service layer│            │  channel: Discord DM (REST)  │
└──────▲────────┘           │ SQLModel ─▶ MySQL / SQLite ◀─┼────────────┼─                             │
       │                    └──────────────────────────────┘            └──────────────┬───────────────┘
       └──────────────────────────── Discord REST API (DM) ◀───────────────────────────┘
```

## Set up the Discord app (once, about 5 minutes)

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → name it One Trip.
2. **Bot** → **Reset Token** → copy it into `backend/.env` as `DISCORD_BOT_TOKEN`. No privileged intents are needed: slash commands don't use any.
3. **Installation** → tick **User Install** and **Guild Install**. Under **Default Install Settings**: User Install gets `applications.commands`; Guild Install gets `applications.commands` and `bot` (permission: Send Messages).
4. Open the **Install Link**. Add the bot to a server you're in (your own private server is fine). Optionally also **Add to My Apps** to use the commands in any server or DM.
5. While developing, set `DISCORD_GUILD_ID` to that server's id (Settings → Advanced → Developer Mode, then right-click the server → Copy Server ID). Commands then appear there instantly.

**Why share a server with the bot?** Discord only lets a bot DM people it shares a server with, and only if they allow DMs from that server's members. If it can't, the reminder is marked failed with that reason, and `/remind list` shows it.

## Quickstart

Commands are for fish; in bash/zsh use `source .venv/bin/activate`.

```fish
cd backend
python -m venv .venv
source .venv/bin/activate.fish
pip install -r requirements-dev.txt
cp .env.example .env                     # then paste DISCORD_BOT_TOKEN (and DISCORD_GUILD_ID)
python -m app.seed --discord-id <your id>  # optional: a demo Tokyo trip on your account
python -m app.bot                        # terminal 1: the bot
python -m app.worker                     # terminal 2: the reminder worker
```

For one process, set `EMBEDDED_WORKER=true` and run only `python -m app.bot`. There's no sign-up: your first command creates your account from your Discord id. Type `/help` in Discord to see everything.

## Commands

| | |
|---|---|
| `/trip new` · `list` · `show` · `timezone` · `delete` | Create a trip (its destination sets the time zone), see it at a glance: days, budget bar, next reminder |
| `/stop add` · `list` · `remove` · `save` | The day-by-day plan. A location is searched once on OpenStreetMap; a stop in another zone (a flight out of JFK) gets that zone |
| `/expense add` · `remove`, `/budget` | Spending vs budget, by category, planned vs spent, daily burn. An expense can belong to a stop |
| `/remind at` · `before` · `list` · `done` · `delete` | "Nov 8 8pm" in the trip's zone, or "3h before the flight", which follows the flight if it moves |
| `/saved add` · `list` · `trip` · `visited` · `nearby` · `remove` | Places worth the trip before there's a trip: tags, ratings, been-there, and suggestions within 30 km of a trip's stops |

Trips, stops, saved places and reminders are picked from **autocomplete** lists, so nobody types ids. Replies are **ephemeral** (only you see them) unless you pass `share:True` on `/trip show`, `/stop list` or `/budget`. Deleting a trip asks first.

## How it works

**The routers are the service layer.** `app/bot/actions.py` calls the FastAPI endpoint functions directly, as plain Python:

```python
trips.create_trip(payload=TripCreate(...), user=user, session=session)
```

So the bot reuses every rule the API enforces and the 104 existing tests cover: ownership (someone else's trip is "not found"), reminders re-arming when a stop moves, the place-provenance stamp. `actions.py` returns plain `Reply` objects, and `client.py` only turns them into embeds, so every command is testable without Discord.

**Identity.** A Discord account is a `User` row keyed by `discord_id`, created on first use (`app/bot/identity.py`). Discord has already authenticated the person, and every interaction carries their id, so the bot never handles passwords or tokens.

**Time zones.** Same rule as before: what you type is wall-clock time plus an IANA zone, and the UTC moment is derived from it. Discord adds one thing: its `<t:unix:f>` markup renders a moment in each **reader's** own zone, so reminders say "8:00 PM Tokyo time" *and* show your local time.

**Reminder DMs.** The worker (unchanged: conditional-UPDATE claims, leases, backoff, at-least-once) delivers through a `DiscordChannel` with the same `available / wants / send` interface as before. It opens a DM and posts over REST, so the worker doesn't need the bot's gateway connection. Errors map onto the existing retry logic: 429/5xx retry with backoff; "can't DM this user" (403) stops. Each DM carries a **nonce** (`enforce_nonce`), so a retry after "sent, but crashed before recording it" doesn't show up twice. The bot handles the **Mark done** button with a `DynamicItem` matched on its `custom_id`, so clicks work even on DMs sent before a restart.

**Place search.** Google's terms only allow Places data on a Google map, which Discord can't show, so the bot always uses OpenStreetMap's Nominatim. Its usage policy allows at most one request per second and no search-as-you-type, so the bot searches once when you send the command, through a throttle. Several matches give you a **"Which place did you mean?"** menu, and the pick sets coordinates and time zone.

**An async bot on a sync database.** discord.py is async; SQLModel is sync. Commands run their database work on a thread (`asyncio.to_thread`) so the bot keeps answering Discord's heartbeats. Discord wants an answer within 3 seconds, so every command defers first.

## The HTTP API

The FastAPI app is still here (`uvicorn app.main:app`, docs at `/docs`), with register/login for email accounts. The bot doesn't need it running; its routers are the bot's service layer, and the test suite drives them over HTTP. Email and Web Push channels are still in the code but have no users here: Discord accounts have no email on file, and there's no browser to push to.

## Tests

```fish
cd backend
python -m pytest -q                       # 135 tests, in-memory SQLite, ~35s
TEST_DATABASE_URL=mysql+pymysql://onetrip:onetrip@localhost/onetrip_test python -m pytest -q
```

CI runs the suite twice on every push and pull request: on SQLite, and on **MySQL 8.4**, which enforces foreign keys and column lengths that SQLite lets slide. `tests/test_bot.py` covers parsing ("Nov 9 8:30pm", "1h30m"), identity, every action, cross-user isolation, Discord embed limits, the DM channel's error handling and payload (local-time markup, Mark done button, nonce), the worker delivering a real due reminder as a DM, and that every slash command is valid for Discord (names, description lengths, install contexts).

## Switching to MySQL

```fish
cd backend
docker compose up -d        # MySQL 8.4 with a onetrip/onetrip user
# then in .env: DATABASE_URL=mysql+pymysql://onetrip:onetrip@localhost:3306/onetrip
```

Upgrading an existing database: the schema changed (`user.discord_id`, `DOUBLE` money and coordinates, `TEXT` notes) and `create_all` doesn't alter existing tables, so recreate it (or `ALTER TABLE` by hand) until Alembic is in.

## Roadmap

1. **Alembic migrations.** Replace startup `create_all`.
2. **Money as integers.** `DOUBLE` keeps cents for now; integer cents or `DECIMAL` is the real fix.
3. **FX rates**, so mixed-currency trips add up.
4. **Shared trips.** A trip in a server channel that friends can add stops and expenses to.
5. **Deploy.** Bot + worker + MySQL on one small host (Railway, Fly.io, a VPS); there's no frontend to host.

## Project layout

```
backend/
  app/
    bot/
      parsing.py     "Nov 9", "8:30pm", "3h" -> dates, times, minutes
      identity.py    Discord account -> User (created on first use)
      actions.py     what each command does; calls the routers; returns Reply objects
      client.py      slash commands, place picker, delete confirm, Mark done button
      __main__.py    python -m app.bot (optionally runs the worker too)
    notify/          channels: discord (DMs), console, email, push; settings
    delivery.py      the worker's tick: fan-out, leases, retries
    worker.py        python -m app.worker
    scheduling.py    reminder intent -> UTC moment; rescheduling when stops/trips change
    timeutil.py      UTC column type, wall-clock <-> UTC conversion
    models.py        SQLModel tables + shapes
    routers/         the service layer (and the optional HTTP API)
    geo/             Nominatim, offline time zones (Google code kept for main)
    seed.py          demo trip, onto your Discord account with --discord-id
  tests/             135 tests; test_bot.py is the Discord edition's
docs/
  reminders.md       time zones and the worker, in depth
```
