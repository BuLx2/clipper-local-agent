"""
tests/test_clip_sourcer.py
------------------------------
Guards the two bugs clip_sourcer exists to fix.

ALL OR NOTHING -- the old flow discarded everything Reddit found unless
it found at least two clips, then let YouTube supply the whole video. A
topic with one perfect native-vertical moment shipped none of it.
Tiers must TOP UP.

INCOMPARABLE SCORES -- `score` is LLM title relevance (0-10) on the
Reddit path and segment_picker's density/energy product on the YouTube
path. Sorting a mixed pool by it compares numbers that were never in the
same units. Nothing may compare a score from one tier against a score
from another, in either merging or countdown ordering.
"""

import pytest

import topfive_pipeline
from workers import clip_sourcer
from config import TOPFIVE_CLIP_COUNT


REDDIT = clip_sourcer.TIER_REDDIT
YOUTUBE = clip_sourcer.TIER_YOUTUBE
BOTH = [REDDIT, YOUTUBE]


def _moment(score, tier=None, popularity_rank=None, index=1):
    return {"score": float(score), "popularity_rank": popularity_rank,
            "source_tier": tier, "source_index": index,
            "start": 0.0, "end": 7.0, "source_path": "x.mp4", "words": []}


# --------------------------------------------------------------------
# Tier planning
# --------------------------------------------------------------------

def test_auto_prefers_reddit_then_youtube():
    assert clip_sourcer.plan_tiers("auto", print) == BOTH


def test_tiktok_is_never_planned_because_retrieval_is_unsolved():
    """Listed in TOPFIVE_TIER_ORDER for intent, filtered out in practice.
    If this ever fails, retrieval landed and the docstrings need updating
    along with it."""
    assert clip_sourcer.TIER_TIKTOK not in clip_sourcer.plan_tiers("auto", print)
    assert clip_sourcer.TIER_TIKTOK not in clip_sourcer.IMPLEMENTED_TIERS


@pytest.mark.parametrize("mode,expected", [("reddit", [REDDIT]), ("youtube", [YOUTUBE])])
def test_pinned_mode_never_falls_through(mode, expected):
    """A caller that pinned a tier wants to know it failed, not to
    silently receive footage from somewhere else."""
    assert clip_sourcer.plan_tiers(mode, print) == expected


# --------------------------------------------------------------------
# Shortfall / source count
# --------------------------------------------------------------------

@pytest.mark.parametrize("have,want,expected", [
    (0, 3, 3), (2, 3, 1), (3, 3, 0), (5, 3, 0),
])
def test_shortfall(have, want, expected):
    assert clip_sourcer.shortfall(have, want) == expected


def test_sources_needed_scales_to_the_gap_not_the_whole_video():
    """Downloading and transcribing five hour-long compilations to find
    one remaining moment was most of a job's runtime."""
    assert clip_sourcer.sources_needed(missing=1, per_source=2, cap=5) == 1
    assert clip_sourcer.sources_needed(missing=3, per_source=2, cap=5) == 2
    assert clip_sourcer.sources_needed(missing=0, per_source=2, cap=5) == 0


def test_sources_needed_respects_the_cap():
    assert clip_sourcer.sources_needed(missing=100, per_source=1, cap=5) == 5


# --------------------------------------------------------------------
# Tier merge
# --------------------------------------------------------------------

def test_partial_reddit_result_is_kept_and_topped_up():
    """The regression this module exists for."""
    by_tier = {
        REDDIT: [_moment(4)],                       # one clip, low relevance score
        YOUTUBE: [_moment(900), _moment(880), _moment(870)],  # high on ITS scale
    }
    merged = clip_sourcer.merge_by_tier(by_tier, 3, BOTH, print)

    assert len(merged) == 3
    tiers = [m["source_tier"] for m in merged]
    assert tiers.count(REDDIT) == 1, "the single Reddit clip was discarded again"
    assert tiers.count(YOUTUBE) == 2


def test_reddit_wins_despite_a_numerically_smaller_score():
    """A naive sort by `score` would rank every YouTube segment above
    every Reddit clip purely because density/energy produces bigger
    numbers than a 0-10 relevance scale."""
    by_tier = {REDDIT: [_moment(1)], YOUTUBE: [_moment(10_000)]}
    merged = clip_sourcer.merge_by_tier(by_tier, 1, BOTH, print)
    assert merged[0]["source_tier"] == REDDIT


def test_lower_tier_untouched_when_the_top_tier_fills_the_video():
    by_tier = {
        REDDIT: [_moment(9), _moment(8), _moment(7), _moment(6)],
        YOUTUBE: [_moment(999)],
    }
    merged = clip_sourcer.merge_by_tier(by_tier, 3, BOTH, print)
    assert len(merged) == 3
    assert {m["source_tier"] for m in merged} == {REDDIT}


def test_within_a_tier_the_score_still_sorts():
    by_tier = {REDDIT: [_moment(3), _moment(9), _moment(6)]}
    merged = clip_sourcer.merge_by_tier(by_tier, 3, BOTH, print)
    assert [m["score"] for m in merged] == [9.0, 6.0, 3.0]


def test_merge_proceeds_short_rather_than_padding():
    by_tier = {REDDIT: [_moment(9)]}
    merged = clip_sourcer.merge_by_tier(by_tier, TOPFIVE_CLIP_COUNT, BOTH, print)
    assert len(merged) == 1


def test_merge_with_nothing_anywhere_returns_empty():
    assert clip_sourcer.merge_by_tier({}, 3, BOTH, print) == []


def test_merge_tags_every_moment_with_its_tier():
    by_tier = {REDDIT: [_moment(9)], YOUTUBE: [_moment(5)]}
    merged = clip_sourcer.merge_by_tier(by_tier, 2, BOTH, print)
    assert all(m.get("source_tier") in BOTH for m in merged)


# --------------------------------------------------------------------
# Ordering across mixed tiers
# --------------------------------------------------------------------

def test_mixed_tiers_never_compare_scores_across_tiers():
    """The YouTube segment's score dwarfs both Reddit scores. If ordering
    sorted the pool by score it would land first; tier priority must put
    it last."""
    moments = [
        _moment(50_000, tier=YOUTUBE),
        _moment(4, tier=REDDIT, popularity_rank=3),
        _moment(9, tier=REDDIT, popularity_rank=1),
    ]
    ordered = topfive_pipeline._order_for_countdown(moments, print, BOTH)

    assert [m["source_tier"] for m in ordered] == [REDDIT, REDDIT, YOUTUBE]
    # Within the Reddit block, its own comparable score decides.
    assert [m["score"] for m in ordered[:2]] == [9.0, 4.0]


def test_mixed_tier_countdown_puts_the_weakest_first():
    moments = [_moment(9, tier=REDDIT, popularity_rank=1),
               _moment(50_000, tier=YOUTUBE)]
    countdown = list(reversed(
        topfive_pipeline._order_for_countdown(moments, print, BOTH)))
    assert countdown[0]["source_tier"] == YOUTUBE
    assert countdown[-1]["source_tier"] == REDDIT


def test_all_reddit_still_orders_by_popularity():
    moments = [_moment(10, tier=REDDIT, popularity_rank=5),
               _moment(6, tier=REDDIT, popularity_rank=0),
               _moment(8, tier=REDDIT, popularity_rank=2)]
    ordered = topfive_pipeline._order_for_countdown(moments, print, BOTH)
    assert [m["popularity_rank"] for m in ordered] == [0, 2, 5]


def test_all_youtube_orders_by_score():
    """Single tier, no popularity signal -- these scores DO share units."""
    moments = [_moment(3, tier=YOUTUBE), _moment(9, tier=YOUTUBE), _moment(6, tier=YOUTUBE)]
    ordered = topfive_pipeline._order_for_countdown(moments, print, BOTH)
    assert [m["score"] for m in ordered] == [9.0, 6.0, 3.0]
