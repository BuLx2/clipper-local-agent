"""
channel_replicator.py
------------------------
One-shot "analyze this public YouTube channel's niche and success
formula" report -- type in ANY channel (URL, @handle, or plain search
text), not just your own authorized ones (that's podcast_scout.py's
job, and it's an ongoing watch loop, not a one-shot report).

STAGES: resolve the channel (workers/channel_scraper.resolve_channel)
-> flat-list its recent uploads (fetch_video_batch, cheap, one call) ->
targeted non-flat resolve for the highest-viewed CHANNEL_REPLICATOR_
DETAIL_COUNT of them (resolve_video_details -- thumbnail/description/
upload date, for the UI's sample-video grid and any cadence signal) ->
one LLM pass (workers/channel_niche_agent.analyze_channel_niche) over
ALL the flat-listed titles/views/durations (not just the resolved
subset -- more titles is a richer signal for spotting patterns) ->
persist the result.

Fired via asyncio.create_task from main.py's POST /channel-analyzer/
analyses route, same "create a PENDING row, return it immediately, do
the real work in the background, client re-polls" contract as
podcast_scout.py's check-now route.
"""

import asyncio
import traceback

import database
from ws_manager import manager
from workers import channel_scraper, channel_niche_agent
from config import CHANNEL_REPLICATOR_DETAIL_COUNT


def _log(analysis_id: str, message: str):
    manager.broadcast_from_thread({"type": "log", "job_id": analysis_id, "message": message})


async def run_channel_analysis(analysis_id: str, channel_input: str):
    def log(message: str):
        _log(analysis_id, message)

    try:
        log(f"[channel-replicator] resolving \"{channel_input}\"...")
        resolved = await asyncio.to_thread(channel_scraper.resolve_channel, channel_input, log)
        if not resolved:
            database.update_channel_analysis_result(
                analysis_id, status="ERROR",
                error=f"Couldn't resolve a real channel from \"{channel_input}\" -- "
                      "try pasting the full channel URL or an @handle.",
            )
            return

        channel_url, channel_label = resolved["channel_url"], resolved["label"]
        log(f"[channel-replicator] resolved to {channel_label} ({channel_url})")

        batch = await asyncio.to_thread(channel_scraper.fetch_video_batch, channel_url, log)
        if not batch:
            database.update_channel_analysis_result(
                analysis_id, status="ERROR", channel_url=channel_url, channel_label=channel_label,
                error=f"No videos found for {channel_label} -- the channel may be empty, private, or unlisted.",
            )
            return

        # Highest-viewed subset gets the targeted non-flat resolve (cost
        # tradeoff -- see module docstring). "Highest-viewed" rather than
        # "most recent" because a channel's most-viewed videos are the
        # strongest signal for what actually WORKS, which is the whole
        # point of a replication playbook.
        by_views = sorted(batch, key=lambda e: e.get("view_count") or 0, reverse=True)
        detail_subset = by_views[:CHANNEL_REPLICATOR_DETAIL_COUNT]

        sample_videos = []
        for entry in detail_subset:
            video_id = entry.get("id")
            if not video_id:
                continue
            details = await asyncio.to_thread(channel_scraper.resolve_video_details, video_id, log)
            sample_videos.append({
                "title": entry.get("title") or "Untitled",
                "views": entry.get("view_count"),
                "duration": entry.get("duration"),
                "url": entry.get("url") or f"https://www.youtube.com/watch?v={video_id}",
                "thumbnail": details.get("thumbnail"),
                "uploaded_at": details.get("uploaded_at"),
            })

        # Every flat-listed video (not just the resolved subset) feeds the
        # LLM pass -- more titles is a richer pattern signal, and title/
        # views/duration are already free from the flat listing.
        all_videos = [
            {"title": e.get("title") or "Untitled", "views": e.get("view_count"), "duration": e.get("duration")}
            for e in batch
        ]

        niche_result = await asyncio.to_thread(channel_niche_agent.analyze_channel_niche, channel_label, all_videos, log)

        database.update_channel_analysis_result(
            analysis_id, status="DONE", channel_url=channel_url, channel_label=channel_label,
            niche_summary=niche_result["niche_summary"],
            content_pillars=niche_result["content_pillars"],
            title_patterns=niche_result["title_patterns"],
            cadence_notes=niche_result["cadence_notes"],
            replication_playbook=niche_result["replication_playbook"],
            sample_videos=sample_videos,
        )
        log(f"[channel-replicator] analysis of {channel_label} complete")

    except Exception as e:
        log(f"[channel-replicator] ERROR: {e}")
        log(traceback.format_exc())
        database.update_channel_analysis_result(analysis_id, status="ERROR", error=str(e))
