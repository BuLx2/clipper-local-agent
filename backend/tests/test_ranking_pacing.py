"""
Pacing curve + repeat-uploader guard.

The behaviours pinned here are the ones the YouTube retention data
actually paid for, plus the one bug the curve would otherwise have
introduced (shrinking a clip past its payoff).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ranking_pipeline
from config import (
    RANKING_TOTAL_SECONDS, RANKING_FIRST_CLIP_SECONDS,
    RANKING_CLIP_TRIM_FLOOR_SECONDS,
)
from workers import clip_uploader


def noop(_message):
    pass


def seg(start, end, peak=None, usable=None):
    return {
        "start": start,
        "end": end,
        "peak": peak,
        "usable_end": usable if usable is not None else end,
    }


# --------------------------------------------------------------- curve

def test_opener_is_capped_at_the_first_clip_budget():
    segments = [seg(0, 5.0, peak=3.5, usable=30), seg(0, 5.0, peak=3.5, usable=30)]
    ranking_pipeline._fit_budget_curve(segments, noop)
    assert segments[0]["end"] - segments[0]["start"] <= RANKING_FIRST_CLIP_SECONDS + 1e-6


def test_whole_edit_fits_the_budget():
    segments = [seg(0, 5.0, peak=3.5, usable=30) for _ in range(5)]
    ranking_pipeline._fit_budget_curve(segments, noop)
    total = sum(s["end"] - s["start"] for s in segments)
    assert total <= RANKING_TOTAL_SECONDS + 1e-6


def test_clip_two_is_shortened_even_when_every_clip_earned_the_same():
    """The regression this curve was rewritten to fix.

    Sharing the remaining budget in proportion to earned length alone
    gives five max-length clips five IDENTICAL targets -- which is the
    flop's shape (3.80 3.80 4.47 2.80), not the winner's. Clip 2 has to
    come out shortest of the tail regardless.
    """
    segments = [seg(0, 5.0, peak=3.5, usable=30) for _ in range(5)]
    ranking_pipeline._fit_budget_curve(segments, noop)
    lengths = [s["end"] - s["start"] for s in segments]
    assert lengths[1] < lengths[0], "clip 2 is not shorter than the opener"
    assert lengths[1] == min(lengths[1:]), f"clip 2 is not the shortest of the tail: {lengths}"
    assert lengths[1] < 3.0, f"clip 2 at {lengths[1]:.2f}s is still in flop territory"


def test_a_short_tail_is_left_alone_rather_than_padded():
    """The curve is a ceiling on a long edit, not a mandate to pad."""
    segments = [seg(0, 5.0, peak=3.5, usable=30), seg(0, 2.0, peak=1.4, usable=2.0)]
    ranking_pipeline._fit_budget_curve(segments, noop)
    assert abs((segments[1]["end"] - segments[1]["start"]) - 2.0) < 1e-6


def test_no_clip_is_cut_below_the_floor():
    segments = [seg(0, 5.0, peak=3.5, usable=30) for _ in range(8)]
    ranking_pipeline._fit_budget_curve(segments, noop)
    for s in segments[1:]:
        assert s["end"] - s["start"] >= RANKING_CLIP_TRIM_FLOOR_SECONDS - 1e-6


# ------------------------------------------------------------- reslice

def test_shrinking_keeps_the_payoff_in_frame():
    """The bug the naive version would have shipped.

    A 5s window centred with its payoff at 3.5s, cut to 1.8s by moving
    `end` alone, would end at 1.8s -- 1.7s BEFORE the moment. The
    resize has to follow the peak.
    """
    s = seg(0.0, 5.0, peak=3.5, usable=30.0)
    ranking_pipeline._reslice(s, 1.8)
    assert s["start"] <= 3.5 <= s["end"], f"payoff at 3.5 fell outside {s['start']}-{s['end']}"
    assert abs((s["end"] - s["start"]) - 1.8) < 1e-6


def test_reslice_never_runs_past_the_source():
    s = seg(0.0, 5.0, peak=4.8, usable=5.0)
    ranking_pipeline._reslice(s, 3.0)
    assert s["start"] >= 0.0
    assert s["end"] <= 5.0 + 1e-6


def test_reslice_without_a_peak_keeps_the_head():
    s = seg(0.0, 5.0, peak=None, usable=30.0)
    ranking_pipeline._reslice(s, 2.0)
    assert s["start"] == 0.0


# ------------------------------------------------------ uploader guard

def test_ssstik_handle_is_read_off_the_filename():
    assert clip_uploader.uploader_from_filename(
        "ssstik.io__elonemo4_1787620615441.mp4") == "elonemo4"


def test_handles_containing_underscores_survive():
    assert clip_uploader.uploader_from_filename(
        "ssstik.io__videos_graciosos_funfun_1787530530123.mp4"
    ) == "videos_graciosos_funfun"


def test_handles_containing_dots_survive():
    assert clip_uploader.uploader_from_filename(
        "ssstik.io__truda.minnie_1787530445262.mp4") == "truda.minnie"


def test_an_unrecognised_filename_is_unknown_not_blocked():
    assert clip_uploader.uploader_from_filename("my_clip.mp4") is None
    assert clip_uploader.duplicate_uploaders(["a.mp4", "b.mp4"]) == {}


def test_the_supermarket_upload_would_have_been_caught():
    """The real filenames from CapCut project 0824 (1), 1,407 views."""
    paths = [
        "ssstik.io__elonemo4_1787620615441.mp4",
        "ssstik.io__elonemo4_1787620615441.mp4",
        "ssstik.io__comedyloop09_1787620743325.mp4",
        "ssstik.io__comedyloop09_1787620743325.mp4",
        "ssstik.io__comedyloop09_1787620743325.mp4",
    ]
    dupes = clip_uploader.duplicate_uploaders(paths)
    assert set(dupes) == {"elonemo4", "comedyloop09"}
    assert "@comedyloop09 (3 clips)" in clip_uploader.describe_duplicates(paths)


def test_the_parkour_upload_would_have_passed_except_for_its_one_repeat():
    """Project 0824, 12,015 views -- truda.minnie really is used twice."""
    paths = [
        "ssstik.io__olivernordin1_1787528274406.mp4",
        "ssstik.io__truda.minnie_1787530445262.mp4",
        "ssstik.io__videos_graciosos_funfun_1787530530123.mp4",
        "ssstik.io__raudoron_1787530622462.mp4",
        "ssstik.io__truda.minnie_1787530445262.mp4",
        "ssstik.io__levinceman_1787530748571.mp4",
    ]
    assert set(clip_uploader.duplicate_uploaders(paths)) == {"truda.minnie"}
