"""
agents.py
---------
Defines the named "agent village" roster and computes each agent's
live status by reading the SAME job tables the rest of the app already
uses (jobs, content_jobs) -- there's no separate "agent process"
running anywhere; a named agent is a friendly face mapped onto a real
pipeline stage. When a clip job's status is RENDERING, that's Chip
"working" -- it's a presentation layer over data that already exists,
not a new tracking system.

WHY THIS DESIGN: it means the village view can never drift out of sync
with reality -- there's exactly one source of truth (the job tables),
and agents.py just interprets it differently for display. No risk of
"the dashboard says Chip is idle but a render is actually running,"
because there's nothing for the two to disagree about.
"""

import database
import autopublish
import trends
from config import CHANNEL_ALERT_THRESHOLD_HOURS

# Each agent's `stages` maps a pipeline name ("jobs" = the clip
# pipeline, "content_jobs" = the generation pipeline) to the list of
# status strings that mean "this agent is the one currently working."
AGENT_ROSTER = {
    "scout": {
        "name": "Scout",
        "role": "Finds and fetches source material",
        "sprite": "scout",
        "stages": {"jobs": ["QUEUED", "DOWNLOADING"], "content_jobs": ["RESEARCHING"]},
    },
    "echo": {
        "name": "Echo",
        "role": "Transcribes speech to text",
        "sprite": "echo",
        "stages": {"jobs": ["TRANSCRIBING"]},
    },
    "ledger": {
        "name": "Ledger",
        "role": "Picks the best moments",
        "sprite": "ledger",
        "stages": {"jobs": ["ANALYZING"]},
    },
    "prose": {
        "name": "Prose",
        "role": "Writes scripts",
        "sprite": "prose",
        "stages": {"content_jobs": ["SCRIPTING"]},
    },
    "vox": {
        "name": "Vox",
        "role": "Records the voiceover",
        "sprite": "vox",
        "stages": {"content_jobs": ["VOICEOVER"]},
    },
    "lens": {
        "name": "Lens",
        "role": "Sources background visuals",
        "sprite": "lens",
        "stages": {"content_jobs": ["SOURCING_VISUALS"]},
    },
    "chip": {
        "name": "Chip",
        "role": "Renders and edits the final video",
        "sprite": "chip",
        "stages": {"jobs": ["RENDERING"], "content_jobs": ["ASSEMBLING"]},
    },
    "herald": {
        "name": "Herald",
        "role": "Publishes finished videos",
        "sprite": "herald",
        "stages": {},  # no async job tracking for publishing yet -- see note in get_agent_statuses
    },
    "pulse": {
        "name": "Pulse",
        "role": "Watches for trending topics",
        "sprite": "pulse",
        "stages": {},  # not a pipeline stage -- reads trends.current_activity, same pattern as Herald
    },
    "warden": {
        "name": "Warden",
        "role": "Supervises the whole village",
        "sprite": "warden",
        "stages": {},  # never "assigned" a stage -- computed specially, see below
    },
}


def _find_active_task(agent_id: str, jobs: list[dict], content_jobs: list[dict]) -> dict | None:
    """Returns the most recently updated in-progress job this agent is
    currently responsible for, or None if it has nothing to do right now."""
    stages = AGENT_ROSTER[agent_id]["stages"]
    candidates = []

    for job in jobs:
        if job["status"] in stages.get("jobs", []):
            candidates.append({"kind": "clip", "label": job["url"], "updated_at": job["updated_at"]})
    for job in content_jobs:
        if job["status"] in stages.get("content_jobs", []):
            label = job.get("title") or job["niche_prompt"]
            candidates.append({"kind": "content", "label": label, "updated_at": job["updated_at"]})

    if not candidates:
        return None
    return max(candidates, key=lambda c: c["updated_at"])


def get_agent_statuses() -> list[dict]:
    """
    Returns the full village roster with live status baked in:
        [{"id": "chip", "name": "Chip", "role": "...", "sprite": "chip",
          "status": "working", "current_task": "...", "stats": {...}}, ...]
    `status` is one of "working", "idle", "error".
    """
    jobs = database.list_jobs()
    content_jobs = database.list_content_jobs()

    # dismissed_at excludes an ERROR job you've already acknowledged
    # (see database.dismiss_job/dismiss_content_job) -- without this, a
    # single failure from weeks ago (never deleted, same as every other
    # terminal job) would keep Warden permanently red with no way to
    # clear it short of editing the database by hand.
    active_job_errors = [j for j in jobs if j["status"] == "ERROR" and not j.get("dismissed_at")]
    active_content_errors = [j for j in content_jobs if j["status"] == "ERROR" and not j.get("dismissed_at")]
    any_error = bool(active_job_errors) or bool(active_content_errors)
    error_count = len(active_job_errors) + len(active_content_errors)

    results = []
    for agent_id, meta in AGENT_ROSTER.items():
        if agent_id == "warden":
            # Warden is special: not tied to one pipeline stage, just
            # reflects overall village health.
            results.append({
                "id": agent_id, "name": meta["name"], "role": meta["role"], "sprite": meta["sprite"],
                "status": "error" if any_error else "idle",
                "current_task": f"{error_count} job(s) need attention" if any_error else "All agents healthy",
                "stats": {"errors_caught (lifetime approx.)": error_count},
            })
            continue

        if agent_id == "herald":
            # BUGFIX: this used to call database.get_autopublish_settings()
            # with no arguments, but that function requires a pipeline_type
            # -- it would raise a TypeError on every single call to
            # get_agent_statuses(). Herald represents publishing across
            # ALL pipeline types, not one, so list_autopublish_settings()
            # (every type's row) + any(enabled) is the correct check here.
            all_settings = database.list_autopublish_settings()
            any_enabled = any(s["enabled"] for s in all_settings)

            # "alarm" is a 4th status on top of working/idle/error --
            # see upload_watchdog.py: a channel going quiet for
            # CHANNEL_ALERT_THRESHOLD_HOURS is Herald's problem to flag
            # (it owns publishing), and it should visibly override
            # whatever Herald's normal working/idle state would be,
            # since a stale channel matters more than "nothing to
            # publish right now."
            stale_channels = [
                c for c in database.get_channel_upload_status()
                if c["hours_since_last_upload"] is None or c["hours_since_last_upload"] >= CHANNEL_ALERT_THRESHOLD_HOURS
            ]

            if stale_channels:
                status = "alarm"
                names = ", ".join(c["label"] for c in stale_channels)
                task = f"ALERT: {names} hasn't uploaded in {CHANNEL_ALERT_THRESHOLD_HOURS}h+"
            elif not any_enabled:
                status, task = "idle", "Autopublish is OFF everywhere -- finished clips wait for manual publish"
            elif autopublish.current_activity:
                status, task = "working", autopublish.current_activity
            else:
                status, task = "idle", "Autopublish is ON -- watching for new finished clips"

            results.append({
                "id": agent_id, "name": meta["name"], "role": meta["role"], "sprite": meta["sprite"],
                "status": status, "current_task": task,
                "stats": {},
                "stale_channels": stale_channels,
            })
            continue

        if agent_id == "pulse":
            niches = database.list_trend_niches()
            if not niches:
                status, task = "idle", "No niches configured yet"
            elif trends.current_activity:
                status, task = "working", trends.current_activity
            else:
                status, task = "idle", f"Watching {len(niches)} niche(s) for trends"
            results.append({
                "id": agent_id, "name": meta["name"], "role": meta["role"], "sprite": meta["sprite"],
                "status": status, "current_task": task,
                "stats": {"suggestions found (lifetime)": len(database.list_trend_suggestions())},
            })
            continue

        task = _find_active_task(agent_id, jobs, content_jobs)
        status = "working" if task else "idle"
        current_task = f"Working on: {task['label'][:60]}" if task else "Nothing to do right now"

        results.append({
            "id": agent_id, "name": meta["name"], "role": meta["role"], "sprite": meta["sprite"],
            "status": status, "current_task": current_task,
            "stats": _get_agent_stats(agent_id),
        })

    return results


def _get_agent_stats(agent_id: str) -> dict:
    """
    Lifetime stats per agent. Labeled honestly: these are the best
    available PROXIES given we only store current job status, not a
    full stage-transition history -- not a precise audit log. Chip's
    clip count is exact (every row in `clips` really is a clip Chip
    rendered); the rest are "how many full pipeline runs completed,"
    which is a reasonable stand-in since every completed run
    necessarily passed through every agent along the way.
    """
    all_jobs = database.list_jobs()
    all_content_jobs = database.list_content_jobs()
    completed_content = [j for j in all_content_jobs if j["status"] == "DONE"]

    if agent_id == "scout":
        return {"jobs launched (exact)": len(all_jobs) + len(all_content_jobs)}
    if agent_id == "chip":
        total_clips = sum(len(database.list_clips_for_job(j["id"])) for j in all_jobs)
        return {"clips rendered (exact)": total_clips, "generated videos assembled (exact)": len(completed_content)}
    if agent_id in ("prose", "vox", "lens"):
        return {"videos completed (exact)": len(completed_content)}
    if agent_id in ("echo", "ledger"):
        return {"clip jobs processed (approx.)": len(all_jobs)}
    return {}