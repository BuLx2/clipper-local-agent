"""
tests/test_ranking_pipeline.py
----------------------------------
Guards the semi-automated countdown pipeline: you supply the clips, it
assembles them.

The properties that matter are the ones a manual editor would notice
immediately in the output:

  * A long clip keeps its PAYOFF, not its first few seconds.
  * The countdown counts DOWN -- first file supplied is the worst rank,
    last is #1.
  * Clip lengths stay uneven when the budget forces a trim; uniform
    lengths read as generated.
"""

import pytest

import ranking_pipeline
from workers import audio_energy
from config import (
    TOPFIVE_CLIP_MAX_SECONDS,
    RANKING_TOTAL_SECONDS,
    RANKING_CLIP_TRIM_FLOOR_SECONDS,
)


# --------------------------------------------------------------------
# Payoff window
# --------------------------------------------------------------------

def test_a_long_clip_keeps_its_payoff(monkeypatch):
    """Taking the first N seconds of a 30s clip ships pure setup. A
    supplied clip needs this more than a mined one -- nothing has looked
    at it to decide where its moment sits."""
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda path, start, end, log: 26.0)

    start, end, peak = ranking_pipeline._window_for_clip("clip.mp4", 30.0, print)

    assert start <= 26.0 <= end
    assert start > 0.0, "still trimming from the head"
    assert end - start == pytest.approx(float(TOPFIVE_CLIP_MAX_SECONDS))
    assert peak == 26.0


def test_a_short_clip_is_kept_whole(monkeypatch):
    """Kept whole -- but its peak is still located.

    Peak detection used to be skipped here as an optimisation. It can't
    be any more: _fit_budget_curve may shrink this window well below
    its original length, and a resize with no peak to aim at falls back
    to keeping the head, which is the exact failure the payoff search
    exists to prevent.
    """
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda path, s, e, log: 1.2)
    short = float(TOPFIVE_CLIP_MAX_SECONDS) - 0.5
    assert ranking_pipeline._window_for_clip("c.mp4", short, print) == (0.0, short, 1.2)


def test_silent_clip_falls_back_to_the_head(monkeypatch):
    monkeypatch.setattr(audio_energy, "find_transient_peak", lambda *a, **k: None)
    start, end, peak = ranking_pipeline._window_for_clip("c.mp4", 30.0, print)
    assert (start, end) == (0.0, float(TOPFIVE_CLIP_MAX_SECONDS))
    assert peak is None


@pytest.mark.parametrize("peak", [0.2, 15.0, 29.8])
def test_window_stays_inside_the_clip(monkeypatch, peak):
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda path, s, e, log: peak)
    start, end, _ = ranking_pipeline._window_for_clip("c.mp4", 30.0, print)
    assert start >= 0.0 and end <= 30.0


# --------------------------------------------------------------------
# Budget
# --------------------------------------------------------------------

def _segments(lengths):
    """Peak at 70% of each clip, matching what _window_for_clip produces."""
    return [
        {"start": 0.0, "end": float(n), "rank": i,
         "peak": float(n) * 0.7, "usable_end": float(n)}
        for i, n in enumerate(lengths, 1)
    ]


def test_budget_trim_keeps_lengths_uneven():
    """Five identical blocks read as generated. The reference runs a
    1.9x spread between its longest and shortest clip."""
    segments = ranking_pipeline._fit_budget_curve(_segments([5, 5, 5, 5, 5]), print)
    total = sum(s["end"] - s["start"] for s in segments)
    assert total <= RANKING_TOTAL_SECONDS + 1e-6

    uneven = ranking_pipeline._fit_budget_curve(_segments([5, 3, 4, 5, 4]), print)
    lengths = [round(s["end"] - s["start"], 3) for s in uneven]
    assert len(set(lengths)) > 1, f"trim flattened every clip to the same length: {lengths}"


def test_under_budget_is_untouched():
    """A short edit is left alone -- the curve caps, it does not pad."""
    original = _segments([3, 3, 3])
    result = ranking_pipeline._fit_budget_curve([dict(s) for s in original], print)
    assert [round(s["end"] - s["start"], 6) for s in result] == [3.0, 3.0, 3.0]


def test_no_clip_is_trimmed_below_the_floor():
    segments = ranking_pipeline._fit_budget_curve(_segments([5] * 12), print)
    for seg in segments:
        assert seg["end"] - seg["start"] >= RANKING_CLIP_TRIM_FLOOR_SECONDS - 1e-9


# --------------------------------------------------------------------
# Banner split
# --------------------------------------------------------------------

@pytest.mark.parametrize("banner,expected", [
    ("Parents Reflex Moments", ("Parents", "Reflex", "Moments")),
    ("Best Parkour Fail Moments", ("Best", "Parkour", "Fail Moments")),
    ("Fails", ("Fails", "", "")),
    ("Close Calls", ("Close", "Calls", "")),
    ("", ("Ranking", "Best", "Moments")),
])
def test_banner_splits_across_the_title_slots(banner, expected):
    assert ranking_pipeline._banner_parts(banner) == expected
