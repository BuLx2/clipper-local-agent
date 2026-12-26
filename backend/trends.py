"""
trends.py
-----------
A persistent background bot that watches a user-configured list of
niches and periodically checks what's trending in each, via the same
$0 Reddit + Google News RSS gathering research_agent.py already uses
for the Content Engine's one-shot research step -- except here the
results PERSIST as browsable suggestions (trend_suggestions) instead
of being discarded the moment a script gets written.

AUTO-QUEUE: an explicit, persisted, OFF-by-default switch
(trend_settings.auto_queue_enabled). When on, each cycle picks -- via
script_agent.pick_best_topic(), the exact same "choose the best
candidate" LLM call the Content Engine already uses -- one not-yet-
queued suggestion per niche and turns it into a Top 5 job
(topfive_pipeline.py, voice_engine="piper" ALWAYS: auto-queue must
never silently spend on the paid ElevenLabs engine). "generate" jobs
are deliberately NOT an auto-queue target -- that pipeline already
does its own internal research step from a niche prompt, so auto-
queueing one from a trend would just be redundant research-on-research.

Mirrors autopublish.py's shape on purpose: a fixed pseudo-job-id log
channel, a module-level `current_activity` (read by agents.py's Pulse
entry, same way Herald already reads autopublish.current_activity),
and a forever loop with its own sleep interval.
"""

import asyncio
import traceback
import uuid

import database
from ws_manager import manager
from workers import research_agent, script_agent, tts_agent
import topfive_pipeline

TRENDS_LOG_ID = "trends"
current_activity: str | None = None


def _log(message: str):
    manager.broadcast_from_thread({"type": "log", "job_id": TRENDS_LOG_ID, "message": message})


async def _maybe_auto_queue(niche_prompt: str):
    global current_activity
    unqueued = database.list_unqueued_trend_suggestions(niche_prompt)
    if not unqueued:
        return

    voices = tts_agent.list_available_voices()
    if not voices:
        _log(f"[trends:{niche_prompt}] auto-queue is ON but no Piper voice is installed -- skipping")
        return

    current_activity = f"Picking the best trend for \"{niche_prompt}\" to auto-queue..."
    chosen = await asyncio.to_thread(script_agent.pick_best_topic, unqueued, niche_prompt, _log)

    job_id = str(uuid.uuid4())
    voice_id = voices[0]
    database.create_content_job(
        job_id, chosen["title"], voice_id,
        pipeline_type="topfive", voice_engine="piper", initial_status="SEARCHING",
    )
    database.mark_trend_suggestion_queued(chosen["id"])
    _log(f"[trends:{niche_prompt}] auto-queued a Top 5 job for \"{chosen['title']}\"")
    asyncio.create_task(topfive_pipeline.run_content_job_in_background(
        job_id, chosen["title"], voice_id, "piper",
    ))


async def _check_one_niche(niche_prompt: str, auto_queue_enabled: bool):
    global current_activity
    current_activity = f"Researching trends for \"{niche_prompt}\"..."
    try:
        candidates = await asyncio.to_thread(research_agent.gather_trending_topics, niche_prompt, _log)

        new_count = 0
        for c in candidates:
            inserted = database.upsert_trend_suggestion(
                str(uuid.uuid4()), niche_prompt, c["title"], c["source"], c.get("link"), c.get("summary"),
            )
            if inserted:
                new_count += 1
        _log(f"[trends:{niche_prompt}] {new_count} new suggestion(s) ({len(candidates)} checked)")

        if auto_queue_enabled:
            await _maybe_auto_queue(niche_prompt)
    except Exception as e:
        _log(f"[trends:{niche_prompt}] ERROR: {e}")
        _log(traceback.format_exc())
    finally:
        current_activity = None


async def trends_background_loop():
    """Runs forever. Re-reads settings (poll interval, auto-queue) every
    cycle so a change takes effect without a backend restart."""
    while True:
        settings = database.get_trend_settings()
        niches = database.list_trend_niches()

        for niche in niches:
            await _check_one_niche(niche["niche_prompt"], bool(settings["auto_queue_enabled"]))

        await asyncio.sleep(settings["poll_interval_seconds"])
