"""
publishing/publisher.py
-------------------------
Orchestrates "publish this clip everywhere I have a real, compliant
integration for" -- concurrently, with one platform's failure never
taking down another's.

CHANNEL_ID is required: with multi-channel support there's no longer a
single implicit "the" YouTube account to upload to. Callers (main.py's
publish routes, autopublish.py) resolve which channel_id to use via
pipeline_channel_selection (see database.py) before calling this.

CURRENT COVERAGE: YouTube Shorts only, via the official API (see
youtube_uploader.py). No TikTok function on purpose -- see that
module's docstring for why.
"""

import asyncio
from pathlib import Path

from publishing.youtube_uploader import upload_to_youtube_shorts


async def publish_clip(video_path: Path, title: str, description: str,
                        hashtags: list[str], channel_id: str, log) -> dict:
    tasks = {
        "youtube": upload_to_youtube_shorts(video_path, title, description, hashtags, channel_id, log),
        # "tiktok": upload_to_tiktok(...),  # add once you have official API access
    }

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    outcome = {}
    for platform, result in zip(tasks.keys(), results):
        if isinstance(result, Exception):
            log(f"[publish] {platform} upload FAILED: {result}")
            outcome[platform] = {"success": False, "error": str(result)}
        else:
            outcome[platform] = {"success": True, "id_or_url": result}

    return outcome