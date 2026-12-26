"""
workers/clip_sourcer.py
--------------------------
Decides WHICH source tiers a countdown job draws from, and how their
results combine. It does not fetch anything itself -- the tiers own
that (workers/reddit_source.py, workers/youtube_search.py), because
fetching is entangled with job status and stop/pause checkpoints that
belong to the pipeline. What lives here is the part that was previously
implicit in topfive_pipeline's control flow and had two real bugs in it.

BUG ONE -- ALL OR NOTHING. The old flow ran Reddit, and if it produced
fewer than two clips threw away everything it HAD found and let YouTube
supply the entire video instead. So a topic where Reddit had one perfect
native-vertical moment shipped three cuts from a landscape compilation
and used none of it. Tiers now TOP UP: Reddit contributes what it can
and lower tiers fill only the remaining slots.

BUG TWO -- INCOMPARABLE SCORES. Each tier's `score` means something
different. Reddit's is LLM title relevance on a 0-10 scale; the YouTube
path's is segment_picker's density/energy product, on no fixed scale at
all. Sorting a mixed pool by `score` compares numbers that were never in
the same units -- the same mistake as ranking clips by raw audio
transient across sources with different mastering. So merging is by TIER
PRIORITY, and `score` is only ever compared to other scores from the
SAME tier.

TIER PRIORITY, best first:

  reddit   -- native 9:16, one post is one moment, human-written title
              as the label, no transcription pass, no letterboxing.
  tiktok   -- NOT IMPLEMENTED. Retrieval is unsolved (yt-dlp's extractor
              is blocked; see reddit_source.py's docstring for what was
              actually tested). Named here so the ordering is explicit,
              and so adding it later is a registry entry rather than a
              pipeline edit. plan_tiers never returns it today.
  youtube  -- long landscape compilations, cut down by transcription and
              segment picking. Last resort: third-generation footage,
              needs letterboxing, and its moments are found by a speech
              heuristic that gag clips don't satisfy.
"""

from config import TOPFIVE_TIER_ORDER, ENABLE_REDDIT_SOURCING

TIER_REDDIT = "reddit"
TIER_TIKTOK = "tiktok"
TIER_YOUTUBE = "youtube"

# Tiers that actually have a working retrieval path today. TIER_TIKTOK is
# deliberately absent -- see the module docstring.
IMPLEMENTED_TIERS = (TIER_REDDIT, TIER_YOUTUBE)


def plan_tiers(source_mode: str, log) -> list[str]:
    """Ordered tiers to attempt for this job.

    `source_mode` comes straight from the API and stays authoritative:
    asking for "reddit" must never quietly fall through to YouTube,
    because a caller that pinned the tier wants to know it failed rather
    than get landscape compilation footage it didn't ask for.
    """
    if source_mode == TIER_REDDIT:
        return [TIER_REDDIT]
    if source_mode == TIER_YOUTUBE:
        return [TIER_YOUTUBE]

    tiers = [
        tier for tier in TOPFIVE_TIER_ORDER
        if tier in IMPLEMENTED_TIERS
        and not (tier == TIER_REDDIT and not ENABLE_REDDIT_SOURCING)
    ]
    if not tiers:
        log("[sourcer] every configured tier is disabled or unimplemented")
    return tiers


def shortfall(have: int, want: int) -> int:
    """How many more moments are still needed. Never negative."""
    return max(0, int(want) - int(have))


def sources_needed(missing: int, per_source: int, cap: int) -> int:
    """How many compilation videos to fetch to cover `missing` moments.

    The old flow always fetched TOPFIVE_SOURCE_VIDEO_COUNT compilations
    regardless of how many moments were actually still needed. When
    Reddit has already supplied two of three, downloading and
    transcribing five hour-long videos to find one moment is most of the
    job's runtime spent on nothing.
    """
    if missing <= 0:
        return 0
    per_source = max(1, int(per_source))
    return max(1, min(int(cap), -(-missing // per_source)))


def merge_by_tier(by_tier: dict, want: int, tiers: list[str], log) -> list[dict]:
    """Up to `want` moments, taken tier by tier in priority order.

    Within a tier, `score` sorts -- those values ARE comparable to each
    other. Across tiers nothing is compared; a lower tier is only ever
    reached because a higher one ran out. Each returned moment is tagged
    with `source_tier` so downstream can tell where it came from without
    re-deriving it (_order_for_countdown needs this: only some tiers
    carry a popularity signal).
    """
    merged: list[dict] = []
    for tier in tiers:
        if len(merged) >= want:
            break
        candidates = sorted(
            by_tier.get(tier) or [],
            key=lambda c: float(c.get("score") or 0.0),
            reverse=True,
        )
        taken = candidates[:want - len(merged)]
        for candidate in taken:
            candidate["source_tier"] = tier
        merged.extend(taken)
        if taken:
            log(f"[sourcer] {tier}: contributed {len(taken)} moment(s)"
                + (f", {len(candidates) - len(taken)} held in reserve"
                   if len(candidates) > len(taken) else ""))

    if len(merged) < want:
        log(f"[sourcer] {len(merged)}/{want} moment(s) across "
            f"{len({m['source_tier'] for m in merged})} tier(s) -- "
            f"proceeding short rather than padding")
    return merged
