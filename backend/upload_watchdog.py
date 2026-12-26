"""
upload_watchdog.py
--------------------
A persistent background loop that checks, every CHANNEL_ALERT_POLL_SECONDS,
whether any authorized YouTube channel has gone quiet -- no published
video (from ANY pipeline type) in CHANNEL_ALERT_THRESHOLD_HOURS. See
database.get_channel_upload_status()'s docstring for why this is keyed
on the real channel, not the pipeline type that happened to publish to
it.

RE-ALERT, NOT SPAM: a channel that's still stale on the NEXT poll (15
min later) isn't new information -- re-broadcasting every single poll
would just be noise. CHANNEL_ALERT_REPEAT_HOURS is the minimum gap
between two alerts for the SAME channel; _last_alerted_at (in-memory,
per-process) tracks that. A channel that recovers (publishes something)
clears its own entry, so the next time it goes stale it alerts
immediately rather than waiting out a stale cooldown window.

DELIVERY: broadcasts a `{"type": "channel_alert", ...}` message over the
existing /ws/logs WebSocket (same pipe main.py already uses for job
logs) -- Aquamarine's preload.js listens for this type specifically and
forwards it to the renderer, which is what triggers both the in-app
banner and the native desktop notification.
"""

import asyncio
import time
import traceback

import database
from ws_manager import manager
from config import (
    CHANNEL_ALERT_THRESHOLD_HOURS, CHANNEL_ALERT_POLL_SECONDS, CHANNEL_ALERT_REPEAT_HOURS,
)

_last_alerted_at: dict[str, float] = {}


def _log(message: str):
    manager.broadcast_from_thread({"type": "log", "job_id": "upload_watchdog", "message": message})


def _check_once():
    now = time.time()
    statuses = database.get_channel_upload_status()

    for status in statuses:
        channel_id = status["channel_id"]
        hours_since = status["hours_since_last_upload"]
        is_stale = hours_since is None or hours_since >= CHANNEL_ALERT_THRESHOLD_HOURS

        if not is_stale:
            _last_alerted_at.pop(channel_id, None)
            continue

        last_alert = _last_alerted_at.get(channel_id)
        if last_alert is not None and (now - last_alert) < CHANNEL_ALERT_REPEAT_HOURS * 3600:
            continue  # already alerted recently, still within the repeat cooldown

        _last_alerted_at[channel_id] = now
        _log(f"[upload_watchdog] \"{status['label']}\" hasn't uploaded in "
             f"{'ever (no uploads recorded)' if hours_since is None else f'{hours_since:.1f}h'} "
             f"-- threshold is {CHANNEL_ALERT_THRESHOLD_HOURS}h")
        manager.broadcast_from_thread({
            "type": "channel_alert",
            "channel_id": channel_id,
            "label": status["label"],
            "hours_since_last_upload": hours_since,
            "threshold_hours": CHANNEL_ALERT_THRESHOLD_HOURS,
        })


async def upload_watchdog_loop():
    """Runs forever. Started once at app startup alongside autopublish's
    own background loop (see main.py)."""
    while True:
        try:
            _check_once()
        except Exception as e:
            _log(f"[upload_watchdog] loop error: {e}")
            _log(traceback.format_exc())
        await asyncio.sleep(CHANNEL_ALERT_POLL_SECONDS)
