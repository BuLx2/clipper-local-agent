"""
workers/youtube_search.py
----------------------------
Topfive-pipeline-only stage: turn a topic string (e.g. "fails") into
an actual source video URL, by searching YouTube instead of requiring
the user to paste one.

WHY yt-dlp'S SEARCH EXTRACTOR, NOT THE YOUTUBE DATA API: yt-dlp already
ships a "ytsearchN:query" pseudo-URL that resolves to real search
results without any API key or quota -- the same library downloader.py
already depends on for the actual download, just pointed at a search
query instead of a video URL. No new dependency, no new credential.

extract_flat=True deliberately skips resolving each result down to
actual playable formats (we only need the video's id/title/duration
here, picking a source is not the same step as downloading it) -- that
keeps the search fast even though ytsearch can return more than we ask
for on some extractor versions.

WHY WE DON'T JUST TAKE THE #1 RESULT: that used to be exactly what this
did, and it occasionally picked a YouTube Short or a vertical repost of
a compilation -- already edited to 9:16 with a blurred/zoomed
background filling the sides. workers/clipper.py's render_clip crops a
9:16 window out of whatever source it's given; when the source is
already close to 9:16, there's no room left to crop past that pre-baked
blur border, so it rides straight through into the final Top 5 clip
("blurred bars on the side"). Filtering out short-duration entries
(Shorts are capped at ~60s; real compilations never are) and then
confirming genuine landscape dimensions on the survivors -- via one
lightweight non-flat probe per candidate, the same info fetch
downloader.py would pay for anyway once a video is chosen -- fixes this
at the source instead of trying to detect/crop out the blur after the
fact.
"""

import yt_dlp

from config import (
    TOPFIVE_SEARCH_CANDIDATE_COUNT, TOPFIVE_SEARCH_MIN_DURATION_SECONDS,
    TOPFIVE_SEARCH_QUERY_VARIANTS, TOPFIVE_MIN_RELEVANCE_SCORE,
    TOPFIVE_MIN_SOURCE_HEIGHT, TOPFIVE_TITLE_BLOCKLIST,
)
from workers import topic_meaning_agent


def _probe_dimensions(video_id: str) -> tuple[int, int] | None:
    """This video's real (width, height), or None if it couldn't be
    resolved (private, region-locked, deleted). One non-flat probe --
    the same info fetch downloader.py pays for anyway once a source is
    chosen."""
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        width, height = info.get("width"), info.get("height")
        if not (width and height):
            return None
        return int(width), int(height)
    except Exception:
        return None


def _is_usable_source(video_id: str, title: str, log) -> bool:
    """Landscape AND high enough resolution to survive being cropped to
    9:16 and scaled to OUTPUT_HEIGHT.

    The resolution half exists because relevance filtering alone happily
    accepted decades-old broadcast footage: correct genre, but visibly
    soft once upscaled, and the whole point of this pipeline is output
    that doesn't look worse than the channels it competes with. Judging
    a source by its title says nothing about how it will actually look.
    """
    dims = _probe_dimensions(video_id)
    if dims is None:
        return False
    width, height = dims
    if width <= height:
        log(f"[search] skipping \"{title}\" -- not landscape")
        return False
    if height < TOPFIVE_MIN_SOURCE_HEIGHT:
        log(f"[search] skipping \"{title}\" -- only {width}x{height}, below {TOPFIVE_MIN_SOURCE_HEIGHT}p")
        return False
    return True


def _flat_search(query: str, log) -> list[dict]:
    ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch{TOPFIVE_SEARCH_CANDIDATE_COUNT}:{query}", download=False)
    except Exception as e:
        log(f"[search] query '{query}' failed ({e})")
        return []
    return [e for e in ((info or {}).get("entries") or []) if e and e.get("id")]


def search_multiple_sources(topic: str, count: int, log) -> list[tuple[str, str]]:
    """
    Up to `count` DISTINCT landscape source videos for `topic`.

    WHY THIS EXISTS: search_top_result() below returns exactly one
    video, and topfive_pipeline.py used to cut all five ranked moments
    out of it. That makes a "Top 5" which is really "5 moments from one
    compilation" -- observed concretely on a "cameraman never dies
    moments" job where every pick was off-road racing from a single
    source, because that source was an off-road compilation. Ranking
    channels source each entry from a different clip; this is what lets
    the pipeline do the same.

    Runs several query VARIANTS (config.TOPFIVE_SEARCH_QUERY_VARIANTS)
    rather than paging one query, because differently-phrased searches
    surface genuinely different videos while page 2 of one query tends
    to be more of the same. Results are deduped by video id and each is
    confirmed landscape (same reasoning as search_top_result).
    """
    # 1. Gather a wide pool of candidates across all query variants
    # first. Scoring and the (network-bound) landscape probe both run
    # AFTER this, so a candidate that loses on relevance never costs a
    # probe at all.
    # Work out what the phrase MEANS before searching, so the genre's
    # OTHER common names can be searched too -- footage in a genre is
    # routinely titled in vocabulary sharing nothing with the topic
    # string, and no amount of filtering can surface a video the
    # queries never returned.
    interpretation = topic_meaning_agent.interpret_topic(topic, log)
    queries = [t.format(topic=topic) for t in TOPFIVE_SEARCH_QUERY_VARIANTS]
    queries += topic_meaning_agent.suggest_search_queries(topic, interpretation, log)

    seen: set[str] = set()
    pool: list[dict] = []
    for query in queries:
        log(f"[search] searching YouTube for '{query}'")
        for entry in _flat_search(query, log):
            video_id = entry["id"]
            if video_id in seen:
                continue
            seen.add(video_id)
            if (entry.get("duration") or 0) < TOPFIVE_SEARCH_MIN_DURATION_SECONDS:
                continue
            pool.append(entry)

    # 2. Rank the pool by what the topic actually MEANS, not by word
    # overlap -- see workers/topic_meaning_agent.py for the concrete
    # case this exists to reject.
    if pool:
        titles = [e.get("title") or "Untitled" for e in pool]
        scores = topic_meaning_agent.score_candidates(topic, interpretation, titles, log)
        scored = sorted(zip(pool, scores, titles), key=lambda t: t[1], reverse=True)
    else:
        scored = []

    # 3. Take the best-scoring candidates that are genuinely landscape.
    found: list[tuple[str, str]] = []
    for entry, score, title in scored:
        if len(found) >= count:
            break
        # Deterministic reject FIRST -- recap/animation channels match
        # the subject well enough to score highly, so the LLM gate alone
        # let an animated retelling of a fatal cave accident through.
        title_l = title.lower()
        blocked = next((w for w in TOPFIVE_TITLE_BLOCKLIST if w in title_l), None)
        if blocked:
            log(f"[search] rejecting \"{title[:52]}\" -- title contains \"{blocked}\" (recap/animation/fatal)")
            continue
        if score < TOPFIVE_MIN_RELEVANCE_SCORE:
            log(f"[search] rejecting \"{title}\" -- relevance {score}/10, shares the words but not the meaning")
            continue
        video_id = entry["id"]
        if not _is_usable_source(video_id, title, log):
            continue
        url = entry.get("url") or f"https://www.youtube.com/watch?v={video_id}"
        found.append((url, title))
        log(f"[search] source {len(found)}/{count}: \"{title}\" (relevance {score}/10)")

    if not found:
        # Better a single-source video than a failed job -- the caller
        # degrades to the old one-source behavior rather than erroring.
        log("[search] no multi-source candidates passed -- falling back to a single source")
        url, title = search_top_result(f"{topic} compilation", log)
        return [(url, title)]

    return found


def search_top_result(query: str, log) -> tuple[str, str]:
    """
    Returns (video_url, video_title) for the best YouTube search result
    for `query` that looks like a genuine landscape source video (see
    module docstring for why that check exists). Falls back to the
    plain #1 result if nothing passes. Raises RuntimeError if nothing
    was found at all.
    """
    log(f"[search] searching YouTube for '{query}'")

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"ytsearch{TOPFIVE_SEARCH_CANDIDATE_COUNT}:{query}", download=False)

    entries = [e for e in ((info or {}).get("entries") or []) if e]
    if not entries:
        raise RuntimeError(f"No YouTube results found for '{query}'")

    long_enough = [e for e in entries if (e.get("duration") or 0) >= TOPFIVE_SEARCH_MIN_DURATION_SECONDS]
    candidates = long_enough or entries  # don't fail the job just because every result looked short

    for entry in candidates:
        video_id = entry.get("id")
        if not video_id:
            continue
        title = entry.get("title") or "Untitled"
        if _is_usable_source(video_id, title, log):
            url = entry.get("url") or f"https://www.youtube.com/watch?v={video_id}"
            log(f"[search] found: \"{title}\" -- {url}")
            return url, title

    top = entries[0]
    video_id = top.get("id")
    url = top.get("url") or (f"https://www.youtube.com/watch?v={video_id}" if video_id else None)
    title = top.get("title") or "Untitled"
    if not url:
        raise RuntimeError(f"Top YouTube result for '{query}' had no resolvable URL")
    log(f"[search] no confirmed-landscape candidates -- falling back to top result: \"{title}\" -- {url}")
    return url, title
