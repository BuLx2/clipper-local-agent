"""
podcast_scout.py
-------------------
A persistent background bot that recommends which source podcast to
clip next, PER DESTINATION CHANNEL -- one of YOUR OWN authorized
YouTube channels (database.list_youtube_channels(), the exact same
list the Publishing panel's channel switcher uses), not some separate
channel you type in to watch.

NO TYPING, NO EXTERNAL WATCHLIST: each destination channel's "niche" is
INFERRED from what's already been published there -- its most recently
published clips are traced back to their source video's own channel
(_resolve_source_channel), and whichever source channel(s) recur most
become this destination's tracked sources (_infer_source_channels_
from_history). A destination channel you haven't published anything to
yet has no history to infer from; for that case ONLY, you can set a
one-time bootstrap niche (database.set_podcast_scout_channel_niche) and
this searches YouTube broadly for it instead
(_discover_channels_from_bootstrap_niche) -- once real publish history
exists, inference takes over from there.

SCORING (see config.py's PODCAST_SCOUT_* constants), unchanged from the
original design -- discover_channel_candidates() doesn't care whether a
source channel was inferred or bootstrap-discovered, it scores either
one's recent uploads identically. Each source channel's
PODCAST_SCOUT_BASELINE_VIDEO_COUNT most recent uploads establish that
channel's own baseline average view count. Of those, the
PODCAST_SCOUT_CANDIDATE_COUNT newest get scored on three signals:
  - recency: how long ago it actually went up (real upload date,
    resolved only for these few candidates -- see
    _resolve_upload_timestamp).
  - velocity: views achieved so far relative to the channel's own
    baseline average, divided by how little time it's had -- a video
    already matching or beating the channel's typical total within a
    day is a much stronger signal than one that took two weeks to get
    there. This is a heuristic approximation (we don't have per-video
    ages for the whole baseline batch, only the candidates), not a
    precise view-velocity calculation.
  - topic heat: does the video's own title match something currently
    being talked about on Reddit/Google News right now -- reuses
    workers/topic_relevance_agent.py's LLM key-phrase extraction, but
    the signal here is HIT COUNT (how much buzz exists), not
    vocabulary harvesting like that module does.

WHY ONE FLAT LISTING + A FEW TARGETED RESOLVES, NOT 15 FULL RESOLVES:
yt-dlp's flat channel-videos listing already returns
title/url/view_count/duration for free in one request -- enough for the
baseline average. Upload date isn't included in flat mode though, so
the extra non-flat resolve cost is paid ONLY for the handful of
candidates that actually get scored/surfaced, mirroring
workers/youtube_search.py's "resolve just the finalists" approach for
its own landscape check. Source-channel resolves (for inference) are
cached per job_id (database.cache_job_source_channel) so a historical
clip's source is only ever resolved once, not every poll cycle.

NO AUTO-QUEUE: unlike trends.py, this never queues a job on its own --
every suggestion sits until QUEUE is clicked. Recommending WHICH video
to clip is squarely a "you decide" call, not something with a "safe to
run unattended" opt-in the way autopublish has.
"""

import asyncio
import traceback
import uuid
from datetime import datetime, timezone

import yt_dlp

import database
from ws_manager import manager
from workers.research_agent import fetch_reddit_rss, fetch_google_news_rss
from workers.topic_relevance_agent import ask_llm_for_key_phrases
from config import (
    PODCAST_SCOUT_BASELINE_VIDEO_COUNT, PODCAST_SCOUT_CANDIDATE_COUNT,
    PODCAST_SCOUT_RECENCY_WEIGHT, PODCAST_SCOUT_VELOCITY_WEIGHT, PODCAST_SCOUT_TOPIC_WEIGHT,
    PODCAST_SCOUT_HISTORY_LOOKBACK, PODCAST_SCOUT_INFERRED_SOURCE_COUNT, PODCAST_SCOUT_BOOTSTRAP_SEARCH_COUNT,
)

PODCAST_SCOUT_LOG_ID = "podcast_scout"
current_activity: str | None = None


def _log(message: str):
    manager.broadcast_from_thread({"type": "log", "job_id": PODCAST_SCOUT_LOG_ID, "message": message})


def _fetch_channel_videos(channel_url: str, log) -> list[dict]:
    """One flat listing call -- title/url/view_count/duration for the
    channel's PODCAST_SCOUT_BASELINE_VIDEO_COUNT most recent uploads,
    newest first (YouTube's own default sort for a channel's Videos
    tab)."""
    videos_url = channel_url.rstrip("/") + "/videos"
    ydl_opts = {
        "quiet": True, "no_warnings": True, "extract_flat": True,
        "skip_download": True, "playlistend": PODCAST_SCOUT_BASELINE_VIDEO_COUNT,
    }
    log(f"[podcast_scout] listing recent uploads for {channel_url}")
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(videos_url, download=False)
    return [e for e in ((info or {}).get("entries") or []) if e]


def _resolve_upload_timestamp(video_id: str, log) -> float | None:
    """Non-flat, single-video resolve -- ONLY called for the few
    finalist candidates (see module docstring for why not all
    PODCAST_SCOUT_BASELINE_VIDEO_COUNT)."""
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        ts = info.get("timestamp") or info.get("release_timestamp")
        if ts:
            return float(ts)
        upload_date = info.get("upload_date")  # "YYYYMMDD"
        if upload_date:
            dt = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception as e:
        log(f"[podcast_scout] WARNING: couldn't resolve upload date for {video_id} ({e})")
    return None


def _topic_heat_score(title: str, log) -> int:
    """How much current Reddit/Google News chatter matches this video's
    own title. Reuses topic_relevance_agent's LLM key-phrase extraction
    (same call clip-relevance scoring uses elsewhere), but the signal
    here is HIT COUNT (how much buzz exists right now), not vocabulary
    harvesting."""
    try:
        phrases = ask_llm_for_key_phrases(title, "", log)
    except Exception as e:
        log(f"[podcast_scout] WARNING: topic-heat key phrase extraction failed ({e})")
        return 0
    if not phrases:
        return 0
    phrase = phrases[0]
    try:
        hits = len(fetch_reddit_rss(phrase, log)) + len(fetch_google_news_rss(phrase, log))
    except Exception as e:
        log(f"[podcast_scout] WARNING: topic-heat search failed for \"{phrase}\" ({e})")
        return 0
    return hits


def _normalize(values: list[float]) -> list[float]:
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.5] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def discover_channel_candidates(channel_url: str, log) -> list[dict]:
    """
    Returns up to PODCAST_SCOUT_CANDIDATE_COUNT ranked candidates,
    best-first:
        [{"video_url", "title", "views", "uploaded_at",
          "recency_score", "velocity_score", "topic_score", "combined_score"}, ...]
    Empty list if the channel has no videos or the listing fails.
    """
    entries = _fetch_channel_videos(channel_url, log)
    if not entries:
        log(f"[podcast_scout] no videos found for {channel_url}")
        return []

    baseline_views = [e.get("view_count") or 0 for e in entries]
    channel_avg_views = (sum(baseline_views) / len(baseline_views)) if baseline_views else 0

    now = datetime.now(timezone.utc).timestamp()
    candidate_count = min(PODCAST_SCOUT_CANDIDATE_COUNT, len(entries))
    raw = []

    for rank, entry in enumerate(entries[:candidate_count]):
        video_id = entry.get("id")
        title = entry.get("title") or "Untitled"
        views = entry.get("view_count") or 0
        uploaded_at = _resolve_upload_timestamp(video_id, log) if video_id else None

        if uploaded_at:
            days_since_upload = max((now - uploaded_at) / 86400.0, 0.5)
            # Rank-position fallback keeps a sane recency ordering even
            # when the exact date resolve above failed for a sibling
            # candidate -- higher for videos closer to the top of the
            # newest-first listing.
            recency_raw = -days_since_upload
        else:
            days_since_upload = 3.0  # unknown age -- treat as "a few days old," neutral rather than extreme
            recency_raw = -(rank + 1) * 2  # still ordered by listing position, just less precise

        performance_ratio = (views / channel_avg_views) if channel_avg_views > 0 else 1.0
        velocity_raw = performance_ratio / days_since_upload

        topic_raw = _topic_heat_score(title, log)

        raw.append({
            "video_url": entry.get("url") or (f"https://www.youtube.com/watch?v={video_id}" if video_id else None),
            "title": title,
            "views": views,
            "uploaded_at": uploaded_at,
            "recency_raw": recency_raw,
            "velocity_raw": velocity_raw,
            "topic_raw": topic_raw,
        })

    raw = [r for r in raw if r["video_url"]]
    if not raw:
        return []

    norm_recency = _normalize([r["recency_raw"] for r in raw])
    norm_velocity = _normalize([r["velocity_raw"] for r in raw])
    norm_topic = _normalize([r["topic_raw"] for r in raw])

    results = []
    for r, nr, nv, nt in zip(raw, norm_recency, norm_velocity, norm_topic):
        combined = (
            PODCAST_SCOUT_RECENCY_WEIGHT * nr
            + PODCAST_SCOUT_VELOCITY_WEIGHT * nv
            + PODCAST_SCOUT_TOPIC_WEIGHT * nt
        )
        results.append({
            "video_url": r["video_url"], "title": r["title"], "views": r["views"],
            "uploaded_at": r["uploaded_at"],
            "recency_score": nr, "velocity_score": nv, "topic_score": nt,
            "combined_score": combined,
        })

    results.sort(key=lambda r: r["combined_score"], reverse=True)
    log(f"[podcast_scout] {channel_url}: {len(results)} candidate(s) scored "
        f"(channel baseline avg {channel_avg_views:.0f} views across {len(entries)} recent uploads)")
    for r in results:
        log(f"[podcast_scout]   \"{r['title'][:60]}\" -- combined={r['combined_score']:.2f} "
            f"(recency={r['recency_score']:.2f}, velocity={r['velocity_score']:.2f}, topic={r['topic_score']:.2f})")
    return results


def _resolve_source_channel(cache_key: str, video_url: str, log) -> dict | None:
    """Which real YouTube channel `video_url` was uploaded to -- cached
    by `cache_key` (a clip job's job_id for the history-inference path,
    or a synthetic "bootstrap:<video_id>" key for the bootstrap-niche
    path -- either way it's just a cache key, reusing the same table
    for both callers) so this yt-dlp resolve only ever happens once per
    video, not every poll cycle."""
    cached = database.get_cached_job_source_channel(cache_key)
    if cached:
        return {"channel_url": cached["source_channel_url"], "label": cached["source_channel_label"]}

    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
        channel_url = info.get("channel_url") or info.get("uploader_url")
        label = info.get("channel") or info.get("uploader") or channel_url
        if not channel_url:
            return None
        database.cache_job_source_channel(cache_key, channel_url, label)
        return {"channel_url": channel_url, "label": label}
    except Exception as e:
        log(f"[podcast_scout] WARNING: couldn't resolve source channel for {video_url} ({e})")
        return None


def _infer_source_channels_from_history(destination_channel_id: str, log) -> list[dict]:
    """Traces this destination channel's most recently PUBLISHED clips
    back to their source channels and returns the
    PODCAST_SCOUT_INFERRED_SOURCE_COUNT most-recurring ones -- "this
    destination's niche," deduced from what's actually already worked
    for it, no typing required."""
    sources = database.list_recent_published_clip_sources(destination_channel_id, PODCAST_SCOUT_HISTORY_LOOKBACK)
    if not sources:
        return []

    tally: dict[str, dict] = {}
    for row in sources:
        resolved = _resolve_source_channel(row["job_id"], row["url"], log)
        if not resolved:
            continue
        key = resolved["channel_url"]
        if key not in tally:
            tally[key] = {"channel_url": key, "label": resolved["label"], "count": 0}
        tally[key]["count"] += 1

    ranked = sorted(tally.values(), key=lambda t: t["count"], reverse=True)
    top = ranked[:PODCAST_SCOUT_INFERRED_SOURCE_COUNT]
    if top:
        log(f"[podcast_scout] inferred niche from {len(sources)} published clip(s): " +
            ", ".join(f"{t['label']} ({t['count']}x)" for t in top))
    return top


def _discover_channels_from_bootstrap_niche(niche_prompt: str, log) -> list[dict]:
    """For a destination channel with no publish history yet: search
    YouTube broadly for the one-time niche you typed, and use the
    UPLOADERS of the results as a starting set of source channels --
    same free, keyless yt-dlp search workers/youtube_search.py's Top 5
    topic search already uses."""
    ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{PODCAST_SCOUT_BOOTSTRAP_SEARCH_COUNT}:{niche_prompt}", download=False)
    except Exception as e:
        log(f"[podcast_scout] WARNING: bootstrap niche search failed for \"{niche_prompt}\" ({e})")
        return []

    entries = [e for e in ((info or {}).get("entries") or []) if e]
    seen: dict[str, dict] = {}
    for entry in entries:
        video_id = entry.get("id")
        if not video_id:
            continue
        resolved = _resolve_source_channel(
            f"bootstrap:{video_id}", f"https://www.youtube.com/watch?v={video_id}", log
        )
        if resolved and resolved["channel_url"] not in seen:
            seen[resolved["channel_url"]] = resolved

    log(f"[podcast_scout] bootstrap niche \"{niche_prompt}\" -> {len(seen)} channel(s) found")
    return list(seen.values())


async def _ensure_watch_channels(destination_channel: dict, log) -> list[dict]:
    """Returns this destination's tracked source channels, inferring
    them from publish history (or, failing that, from a bootstrap
    niche) the first time there are none on record. Once any source
    channels are on record for this destination, they're reused as-is
    -- delete one (excluding a bad inference) to make room for
    re-inference on the next cycle."""
    existing = database.list_podcast_watch_channels(destination_channel["id"])
    if existing:
        return existing

    inferred = await asyncio.to_thread(_infer_source_channels_from_history, destination_channel["id"], log)
    source_kind = "inferred"
    if not inferred:
        niche = database.get_podcast_scout_channel_niche(destination_channel["id"])
        if not niche:
            log(f"[podcast_scout:{destination_channel['label']}] no publish history and no bootstrap niche set "
                "-- nothing to check yet (publish a few clips here, or set a starting niche)")
            return []
        inferred = await asyncio.to_thread(
            _discover_channels_from_bootstrap_niche, niche["niche_prompt"], log
        )
        source_kind = "bootstrap"

    for src in inferred:
        database.upsert_podcast_watch_channel(
            src["channel_url"], src["label"], destination_channel["id"], source_kind
        )

    return database.list_podcast_watch_channels(destination_channel["id"])


async def check_one_destination_channel(destination_channel: dict):
    """Public -- also called directly by main.py's POST .../check-now
    route for an on-demand check outside the background loop's own
    schedule (e.g. right after setting a bootstrap niche)."""
    global current_activity
    current_activity = f"Checking sources for \"{destination_channel['label']}\"..."
    try:
        watch_channels = await _ensure_watch_channels(destination_channel, _log)
        if not watch_channels:
            return

        for wc in watch_channels:
            candidates = await asyncio.to_thread(discover_channel_candidates, wc["channel_url"], _log)
            new_count = 0
            for c in candidates:
                inserted = database.upsert_podcast_suggestion(
                    str(uuid.uuid4()), wc["id"], destination_channel["id"], c["video_url"], c["title"],
                    c["views"], c["uploaded_at"],
                    c["recency_score"], c["velocity_score"], c["topic_score"], c["combined_score"],
                )
                if inserted:
                    new_count += 1
            _log(f"[podcast_scout:{destination_channel['label']}] {new_count} new suggestion(s) from "
                 f"{wc['label']} ({len(candidates)} checked)")
    except Exception as e:
        _log(f"[podcast_scout:{destination_channel['label']}] ERROR: {e}")
        _log(traceback.format_exc())
    finally:
        current_activity = None


async def podcast_scout_background_loop():
    """Runs forever. Checks EVERY one of the user's own authorized
    publish channels (database.list_youtube_channels() -- the exact
    same list the Publishing panel's channel switcher uses), not a
    separate user-maintained watchlist. Re-reads the poll interval
    every cycle so a change takes effect without a backend restart,
    same as trends.py."""
    while True:
        settings = database.get_podcast_scout_settings()
        destination_channels = database.list_youtube_channels()

        for dc in destination_channels:
            await check_one_destination_channel(dc)

        await asyncio.sleep(settings["poll_interval_seconds"])
