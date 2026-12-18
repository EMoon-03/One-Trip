"""One Trip on Discord.

    parsing.py    "Nov 9", "8:30pm", "3h" -> dates, times, minutes
    identity.py   a Discord account -> its User row (created on first use)
    actions.py    what each command does; calls the routers as a service layer
    client.py     slash commands, pickers, the reminder DM's Mark done button
    __main__.py   python -m app.bot

Reminders still go through the worker (app/worker.py), which sends them as
DMs with the Discord channel in app/notify/channels.py.
"""
