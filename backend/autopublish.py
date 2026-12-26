"""
autopublish.py
-----------------
A persistent background loop that, every POLL_INTERVAL_SECONDS, checks
EACH pipeline type's (database.PIPELINE_TYPES) own independent
autopublish switch and, if it's on, publishes up to that type's own
max_clips unpublished items CREATED SINCE THE SWITCH WAS LAST TURNED
ON (see database.py's watermark_at) to that type's own selected
YouTube channel -- waiting cooldown_seconds between each publish.

WATERMARK, NOT BACKLOG SWEEP: turning a tab's switch on does NOT
publish everything that happens to be sitting there unpublished --
only items finished AFTER that switch flip. A clip that was rendered
before you turned autopublish on (maybe its quality wasn't good enough
to auto-post, maybe you just hadn't gotten to it) stays untouched
forever unless you publish it manually. This was a deliberate
correction: an earlier version of this loop swept the full backlog on
every check, which surprised more than it helped.

INDEPENDENCE GUARANTEE: each pipeline_type's enabled flag, max_clips,
cooldown, channel selection, AND watermark are stored and read
completely separately.
"""

import asyncio
import traceback
from pathlib import Path

import database
from ws_manager import manager
from workers import metadata_agent
from publishing.publisher import publish_clip

AUTOPUBLISH_LOG_ID = "autopublish"
POLL_INTERVAL_SECONDS = 60

current_activity: str | None = None


def _log(message: str):
    manager.broadcast_from_thread({"type": "log", "job_id": AUTOPUBLISH_LOG_ID, "message": message})


async def _publish_one_clip(clip: dict, channel_id: str) -> bool:
    global current_activity
    clip_path = Path(clip["file_path"]) if clip["file_path"] else None
    if not clip_path or not clip_path.exists():
        _log(f"[autopublish] skipping clip {clip['id'][:8]} -- file missing on disk")
        return False

    try:
        current_activity = f"Publishing clip {clip['id'][:8]}..."
        _log(f"[autopublish] --- clip {clip['id'][:8]} ---")
        metadata = await asyncio.to_thread(metadata_agent.generate_clip_metadata, clip_path, _log)
        result = await publish_clip(
            clip_path, metadata["title"], metadata["description"], metadata.get("hashtags", []),
            channel_id, _log,
        )
        youtube_result = result.get("youtube", {})
        if youtube_result.get("success"):
            database.mark_clip_published(clip["id"], youtube_result["id_or_url"], channel_id)
            _log(f"[autopublish] clip {clip['id'][:8]} published: "
                 f"https://youtube.com/shorts/{youtube_result['id_or_url']}")
            return True
        else:
            _log(f"[autopublish] clip {clip['id'][:8]} FAILED to publish: {youtube_result.get('error')}")
            return False
    except Exception as e:
        _log(f"[autopublish] clip {clip['id'][:8]} ERROR: {e}")
        _log(traceback.format_exc())
        return False
    finally:
        current_activity = None


async def _publish_one_content_job(job: dict, channel_id: str) -> bool:
    global current_activity
    output_path = Path(job["output_path"]) if job["output_path"] else None
    if not output_path or not output_path.exists():
        _log(f"[autopublish] skipping content job {job['id'][:8]} -- file missing on disk")
        return False

    try:
        current_activity = f"Publishing content job {job['id'][:8]}..."
        _log(f"[autopublish] --- content job {job['id'][:8]} ---")
        result = await publish_clip(
            output_path, job.get("title") or "Untitled", job.get("description") or "",
            job.get("hashtags") or [], channel_id, _log,
        )
        youtube_result = result.get("youtube", {})
        if youtube_result.get("success"):
            database.mark_content_job_published(job["id"], youtube_result["id_or_url"], channel_id)
            _log(f"[autopublish] content job {job['id'][:8]} published: "
                 f"https://youtube.com/shorts/{youtube_result['id_or_url']}")
            return True
        else:
            _log(f"[autopublish] content job {job['id'][:8]} FAILED to publish: {youtube_result.get('error')}")
            return False
    except Exception as e:
        _log(f"[autopublish] content job {job['id'][:8]} ERROR: {e}")
        _log(traceback.format_exc())
        return False
    finally:
        current_activity = None


async def _run_batch_for_pipeline_type(pipeline_type: str):
    settings = database.get_autopublish_settings(pipeline_type)
    if not settings["enabled"]:
        return

    channel_id = database.get_pipeline_channel_selection(pipeline_type)
    if not channel_id:
        _log(f"[autopublish:{pipeline_type}] switch is ON but no channel is selected for this tab -- "
             f"pick one in the channel switcher. Skipping this batch (switch stays ON).")
        return

    watermark = settings["watermark_at"]

    if pipeline_type in ("generate", "topfive"):
        candidates = database.list_unpublished_content_jobs(
            created_after=watermark, pipeline_type=pipeline_type
        )[: settings["max_clips"]]
    else:
        candidates = database.list_unpublished_clips(pipeline_type, created_after=watermark)[: settings["max_clips"]]

    if not candidates:
        # NOTE: unlike before, this is expected steady-state most of the
        # time now -- the switch STAYS ON between checks (it no longer
        # auto-disables after a batch of zero, since "nothing new yet"
        # isn't a reason to turn a per-job-going-forward switch off).
        return

    _log(f"[autopublish:{pipeline_type}] switch is ON -- publishing {len(candidates)} item(s) this batch "
         f"to channel {channel_id}")
    for i, item in enumerate(candidates):
        if pipeline_type in ("generate", "topfive"):
            await _publish_one_content_job(item, channel_id)
        else:
            await _publish_one_clip(item, channel_id)
        if i < len(candidates) - 1:
            _log(f"[autopublish:{pipeline_type}] cooling down for {settings['cooldown_seconds']}s before the next one...")
            await asyncio.sleep(settings["cooldown_seconds"])

    _log(f"[autopublish:{pipeline_type}] batch of {len(candidates)} complete")


async def autopublish_background_loop():
    """Runs forever. Each poll cycle checks all of database.PIPELINE_TYPES in
    turn, fully independently."""
    while True:
        for pipeline_type in database.PIPELINE_TYPES:
            try:
                await _run_batch_for_pipeline_type(pipeline_type)
            except Exception as e:
                _log(f"[autopublish:{pipeline_type}] background loop error: {e}")
                _log(traceback.format_exc())

        await asyncio.sleep(POLL_INTERVAL_SECONDS)