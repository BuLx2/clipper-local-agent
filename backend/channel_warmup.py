"""
channel_warmup.py
--------------------
Daily engagement-checklist tracking for a channel with no history
behind it yet -- a companion to upload_watchdog.py's "channel hasn't
uploaded in Xh" alarm, same shape: plain on-demand functions, no
background loop of its own (today's checklist row is created lazily on
first read/write each day -- see database.get_or_create_warmup_day --
the same "compute on demand, no proactive job needed" approach GET
/channels/upload-status already uses).

SCOPE, STATED PLAINLY: this tracks SELF-REPORTED completion of a
checklist. It never watches, likes, subscribes, or comments on
anything itself -- that stays manual, done by the channel's real owner
in their own browser. Automating the actual engagement would be a bot
performing fake activity on YouTube, a different and much riskier
thing than a reminder tool; nothing here does that.
"""

from datetime import datetime

import database
from workers import channel_scraper, warmup_agent


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _build_status(warmup: dict, log) -> dict:
    date = _today()
    today_row = database.get_or_create_warmup_day(warmup["channel_id"], date, len(warmup["tasks"]))
    all_days = database.list_warmup_days(warmup["channel_id"])

    streak = 0
    for d in reversed(all_days):
        if d["date"] == date:
            continue  # today doesn't count toward the streak until it's actually complete
        if d["tasks_done"] and all(d["tasks_done"]):
            streak += 1
        else:
            break

    return {
        "channel_id": warmup["channel_id"],
        "niche_prompt": warmup["niche_prompt"],
        "account_age_hint": warmup["account_age_hint"],
        "active": warmup["active"],
        "tasks": warmup["tasks"],
        "today_date": date,
        "today_tasks_done": today_row["tasks_done"],
        "streak": streak,
        "days_tracked": len(all_days),
        "status": warmup["status"],
        "last_assessment_reasoning": warmup["last_assessment_reasoning"],
        "last_assessment_suggestion": warmup["last_assessment_suggestion"],
        "last_assessed_at": warmup["last_assessed_at"],
        "started_at": warmup["started_at"],
    }


def detect(channel_id: str, log) -> dict:
    """
    Best-effort auto-fill for the warmup start form -- answers "why do I
    have to type the niche, can't you find the channel's age yourself?"
    Read-only, safe to call every time the start form opens; never
    raises. Missing pieces just come back None so the form still falls
    back to manual entry, it never blocks on this.

    Niche: prefers real Aquamarine publish history for this channel
    (database.get_recent_niche_for_channel) over inferring from public
    videos, since that's ground truth for what THIS channel actually
    posts, not a guess. Only bothers scraping public videos (costs a
    network round-trip + an LLM call) if there's no publish history AND
    a real channel_url is on file.

    Account age: only possible at all if a real channel_url is on file
    (see database.youtube_channels.channel_url's docstring for why the
    upload-only OAuth flow doesn't give the app one automatically) --
    scraped from the channel's public /about page, see
    workers/channel_scraper.fetch_channel_joined_date.
    """
    channel = database.get_youtube_channel(channel_id)
    channel_url = channel.get("channel_url") if channel else None

    niche_prompt = database.get_recent_niche_for_channel(channel_id)
    niche_source = "publish_history" if niche_prompt else None

    if not niche_prompt and channel_url:
        videos = channel_scraper.fetch_video_batch(channel_url, log, count=15)
        titles = [v.get("title") for v in videos if v.get("title")]
        niche_prompt = warmup_agent.infer_niche_from_titles(titles, log)
        if niche_prompt:
            niche_source = "channel_videos"

    account_age_hint = None
    age_source = None
    if channel_url:
        joined_ts = channel_scraper.fetch_channel_joined_date(channel_url, log)
        if joined_ts:
            joined_dt = datetime.fromtimestamp(joined_ts)
            years = (datetime.now() - joined_dt).days / 365.25
            age_text = f"~{years:.0f} years old" if years >= 1 else "less than a year old"
            account_age_hint = f"Real account, created {joined_dt.strftime('%B %Y')} ({age_text})"
            age_source = "channel_scrape"

    return {
        "niche_prompt": niche_prompt,
        "niche_source": niche_source,
        "account_age_hint": account_age_hint,
        "age_source": age_source,
    }


def start(channel_id: str, niche_prompt: str, account_age_hint: str | None, log) -> dict:
    tasks = warmup_agent.generate_daily_tasks(niche_prompt, log, variation_seed=channel_id)
    warmup = database.start_channel_warmup(channel_id, niche_prompt, account_age_hint, tasks)
    log(f"[warmup] started tracking for channel {channel_id} ({niche_prompt})")
    return _build_status(warmup, log)


def get_status(channel_id: str, log) -> dict | None:
    warmup = database.get_channel_warmup(channel_id)
    if not warmup or not warmup["active"]:
        return None
    return _build_status(warmup, log)


def toggle_task(channel_id: str, task_index: int, log) -> dict:
    warmup = database.get_channel_warmup(channel_id)
    if not warmup or not warmup["active"]:
        raise ValueError("warmup not active for this channel")
    date = _today()
    today_row = database.get_or_create_warmup_day(channel_id, date, len(warmup["tasks"]))
    if not (0 <= task_index < len(today_row["tasks_done"])):
        raise ValueError(f"task_index {task_index} out of range")
    new_value = not today_row["tasks_done"][task_index]
    database.set_warmup_task_done(channel_id, date, task_index, new_value, len(warmup["tasks"]))
    return _build_status(database.get_channel_warmup(channel_id), log)


def regenerate_tasks(channel_id: str, log) -> dict:
    warmup = database.get_channel_warmup(channel_id)
    if not warmup or not warmup["active"]:
        raise ValueError("warmup not active for this channel")
    tasks = warmup_agent.generate_daily_tasks(warmup["niche_prompt"], log, variation_seed=channel_id)
    database.update_channel_warmup_tasks(channel_id, tasks)
    # Today's row (if any) was sized to the OLD task list -- see
    # database.delete_warmup_day's docstring for why it can't just be
    # reused against the new one.
    database.delete_warmup_day(channel_id, _today())
    return _build_status(database.get_channel_warmup(channel_id), log)


def assess(channel_id: str, log) -> dict:
    warmup = database.get_channel_warmup(channel_id)
    if not warmup or not warmup["active"]:
        raise ValueError("warmup not active for this channel")
    channel = database.get_youtube_channel(channel_id)
    channel_label = channel["label"] if channel else channel_id

    all_days = database.list_warmup_days(channel_id)
    other_count = sum(1 for w in database.list_active_channel_warmups() if w["channel_id"] != channel_id)
    result = warmup_agent.assess_warmup_progress(
        channel_label, warmup["niche_prompt"], warmup["account_age_hint"], all_days, log,
        other_active_channels_count=other_count,
    )
    database.update_channel_warmup_assessment(
        channel_id, result["status"], result.get("reasoning"), result.get("suggestion")
    )
    return _build_status(database.get_channel_warmup(channel_id), log)


def stop(channel_id: str):
    database.stop_channel_warmup(channel_id)


def list_reminder_status() -> list[dict]:
    """Every active channel's today-done state, for the reminder poll
    (GET /channels/warmup-status) -- same shape/purpose as database.
    get_channel_upload_status()."""
    date = _today()
    results = []
    for warmup in database.list_active_channel_warmups():
        channel = database.get_youtube_channel(warmup["channel_id"])
        today_row = database.get_or_create_warmup_day(warmup["channel_id"], date, len(warmup["tasks"]))
        today_done = bool(today_row["tasks_done"]) and all(today_row["tasks_done"])
        results.append({
            "channel_id": warmup["channel_id"],
            "label": channel["label"] if channel else warmup["channel_id"],
            "today_done": today_done,
            "status": warmup["status"],
        })
    return results
