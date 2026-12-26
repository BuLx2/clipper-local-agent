"""
tests/test_topfive_budget.py
--------------------------------
Guards the two properties the 21s budget depends on.

1. _fit_total_budget must keep each moment's PAYOFF. Before this, the
   function trimmed purely from the end, which is harmless at the old
   42s budget and destructive at 21s -- gag footage puts the payoff
   late, so cutting the tail cuts the punchline. test_late_payoff_
   survives_trimming is the regression guard, and it asserts explicitly
   that the OLD behaviour would have failed the same input.

2. find_transient_peak must locate an ONSET, not a loud stretch. A
   level-based scorer picks whichever passage is loudest on average --
   usually background music or a crowd. test_picks_onset_over_loud_
   plateau is the guard.

Everything here degrades to None/no-op rather than raising: a clip whose
peak can't be found is still a usable clip.
"""

import shutil
import subprocess
import wave

import numpy as np
import pytest

import topfive_pipeline
from workers import audio_energy
from config import (
    TOPFIVE_MAX_TOTAL_SECONDS,
    TOPFIVE_CLIP_TRIM_FLOOR_SECONDS,
    TOPFIVE_PEAK_POSITION_RATIO,
)

SAMPLE_RATE = 16000


def _segments():
    """Three 12s moments -- 36s total, comfortably over the budget."""
    return [
        {"start": 0.0, "end": 12.0, "source_path": "a.mp4", "words": []},
        {"start": 20.0, "end": 32.0, "source_path": "b.mp4", "words": []},
        {"start": 50.0, "end": 62.0, "source_path": "c.mp4", "words": []},
    ]


def _fixed_peaks(peaks, monkeypatch):
    """Stub peak detection with a start-keyed lookup."""
    monkeypatch.setattr(
        audio_energy, "find_transient_peak",
        lambda src, start, end, log: peaks.get(round(float(start), 3)),
    )


def _write_wav(path, samples):
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes((np.clip(samples, -1, 1) * 32767).astype(np.int16).tobytes())
    return path


# --------------------------------------------------------------------
# 1. Budget fitting
# --------------------------------------------------------------------

def test_late_payoff_survives_trimming(monkeypatch):
    segments = _segments()
    peaks = {0.0: 11.0, 20.0: 31.0, 50.0: 61.0}  # payoff at ~92% through
    _fixed_peaks(peaks, monkeypatch)

    result = topfive_pipeline._fit_total_budget(segments, print)

    for segment, peak in zip(result, peaks.values()):
        assert segment["start"] <= peak <= segment["end"], (
            f"payoff at {peak} was trimmed out of "
            f"[{segment['start']:.2f}, {segment['end']:.2f}]"
        )

    # The old implementation (end-trim only) would have lost every one of
    # these. If this stops holding, the fixture no longer exercises the
    # regression it exists for.
    ratio = TOPFIVE_MAX_TOTAL_SECONDS / 36.0
    old_end = 0.0 + max(TOPFIVE_CLIP_TRIM_FLOOR_SECONDS, 12.0 * ratio)
    assert old_end < 11.0


def test_total_fits_budget(monkeypatch):
    _fixed_peaks({0.0: 11.0, 20.0: 31.0, 50.0: 61.0}, monkeypatch)
    result = topfive_pipeline._fit_total_budget(_segments(), print)
    total = sum(s["end"] - s["start"] for s in result)
    assert total <= TOPFIVE_MAX_TOTAL_SECONDS + 1e-6


def test_window_never_escapes_original_segment(monkeypatch):
    # Peaks pinned hard against both edges of their windows.
    _fixed_peaks({0.0: 11.99, 20.0: 20.01, 50.0: 56.0}, monkeypatch)
    original = _segments()
    result = topfive_pipeline._fit_total_budget([dict(s) for s in original], print)
    for new, old in zip(result, original):
        assert new["start"] >= old["start"] - 1e-9
        assert new["end"] <= old["end"] + 1e-9


def test_no_peak_falls_back_to_end_trim(monkeypatch):
    _fixed_peaks({}, monkeypatch)  # detection always returns None
    original = _segments()
    result = topfive_pipeline._fit_total_budget([dict(s) for s in original], print)
    for new, old in zip(result, original):
        assert new["start"] == old["start"]   # start untouched
        assert new["end"] < old["end"]        # trimmed from the end only


def test_under_budget_is_a_noop(monkeypatch):
    calls = []
    monkeypatch.setattr(
        audio_energy, "find_transient_peak",
        lambda *a, **k: calls.append(1),
    )
    short = [
        {"start": 0.0, "end": 6.0, "source_path": "a.mp4", "words": []},
        {"start": 20.0, "end": 6.0 + 20.0, "source_path": "b.mp4", "words": []},
    ]
    original = [dict(s) for s in short]
    result = topfive_pipeline._fit_total_budget(short, print)
    assert result == original
    assert not calls, "peak detection must not run when nothing needs trimming"


def test_words_refiltered_to_surviving_window(monkeypatch):
    words = [
        {"word": f"w{i}", "start": float(i), "end": float(i) + 0.4}
        for i in range(12)
    ]
    segments = _segments()
    segments[0]["words"] = words
    _fixed_peaks({0.0: 11.0, 20.0: 31.0, 50.0: 61.0}, monkeypatch)

    result = topfive_pipeline._fit_total_budget(segments, print)

    kept = result[0]["words"]
    assert 0 < len(kept) < len(words)
    for word in kept:
        assert word["start"] >= result[0]["start"]
        assert word["end"] <= result[0]["end"]


# --------------------------------------------------------------------
# 1b. Whole-clip ingestion window
# --------------------------------------------------------------------

def test_a_long_clip_keeps_its_payoff_not_its_head(monkeypatch):
    """THE nine-seconds-of-nothing regression.

    A 33s Reddit post was ingested as (0.0, 9.0) -- the first nine
    seconds, all setup. _fit_total_budget's peak logic never ran because
    9s is already under the 21s budget, so the ingestion path chopped
    from the head unopposed.
    """
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda path, start, end, log: 28.0)

    start, end = topfive_pipeline._window_for_clip("clip.mp4", 33.0, print)

    assert start <= 28.0 <= end, f"payoff at 28s fell outside ({start}, {end})"
    assert end - start == pytest.approx(float(
        topfive_pipeline.TOPFIVE_CLIP_MAX_SECONDS))
    assert start > 0.0, "still trimming from the head"


def test_a_short_clip_is_kept_whole(monkeypatch):
    called = []
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda *a, **k: called.append(1))
    # Derived from config, not hardcoded -- TOPFIVE_CLIP_MAX_SECONDS moves
    # when the format is retuned, and a literal here silently stops
    # testing "short" the moment it does.
    short = float(topfive_pipeline.TOPFIVE_CLIP_MAX_SECONDS) - 0.5
    assert topfive_pipeline._window_for_clip("clip.mp4", short, print) == (0.0, short)
    assert not called, "paid for peak detection on a clip that needed no trim"


def test_window_stays_inside_the_clip(monkeypatch):
    limit = float(topfive_pipeline.TOPFIVE_CLIP_MAX_SECONDS)
    for peak in (0.1, 16.0, 32.9):
        monkeypatch.setattr(audio_energy, "find_transient_peak",
                            lambda path, s, e, log, p=peak: p)
        start, end = topfive_pipeline._window_for_clip("clip.mp4", 33.0, print)
        assert start >= 0.0
        assert end <= 33.0
        assert end - start == pytest.approx(limit)


def test_no_peak_falls_back_to_the_head(monkeypatch):
    monkeypatch.setattr(audio_energy, "find_transient_peak",
                        lambda *a, **k: None)
    start, end = topfive_pipeline._window_for_clip("clip.mp4", 33.0, print)
    assert (start, end) == (0.0, float(topfive_pipeline.TOPFIVE_CLIP_MAX_SECONDS))


# --------------------------------------------------------------------
# 2. Onset detection
# --------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not on PATH"
)


@needs_ffmpeg
def test_picks_onset_over_loud_plateau(tmp_path):
    """A long loud-but-flat passage plus one sharp late hit.

    Scoring the LEVEL picks the plateau; scoring the RISE picks the hit.
    This is the entire reason find_transient_peak exists separately from
    compute_energy_profile.
    """
    rng = np.random.default_rng(3)
    total = int(SAMPLE_RATE * 12)
    signal = rng.normal(0, 0.02, total)
    signal[int(2 * SAMPLE_RATE):int(6 * SAMPLE_RATE)] += 0.45 * rng.normal(
        0, 1, int(4 * SAMPLE_RATE)
    )
    hit = int(10.0 * SAMPLE_RATE)
    burst = int(0.25 * SAMPLE_RATE)
    signal[hit:hit + burst] += 0.95 * np.exp(-np.linspace(0, 6, burst)) * rng.normal(
        0, 1, burst
    )

    path = _write_wav(tmp_path / "plateau.wav", signal)
    peak = audio_energy.find_transient_peak(path, 0, 12, print)

    assert peak is not None
    assert abs(peak - 10.0) < 0.4, f"picked {peak}, expected the 10s hit"


@needs_ffmpeg
def test_peak_timestamp_is_absolute_not_window_relative(tmp_path):
    rng = np.random.default_rng(7)
    total = int(SAMPLE_RATE * 12)
    signal = rng.normal(0, 0.02, total)
    hit = int(9.0 * SAMPLE_RATE)
    burst = int(0.25 * SAMPLE_RATE)
    signal[hit:hit + burst] += 0.9 * np.exp(-np.linspace(0, 6, burst)) * rng.normal(
        0, 1, burst
    )
    path = _write_wav(tmp_path / "late.wav", signal)

    # Asking about a sub-window must still report the peak on the
    # source's own timeline -- callers slice against absolute times.
    assert abs(audio_energy.find_transient_peak(path, 0, 12, print) - 9.0) < 0.3
    assert abs(audio_energy.find_transient_peak(path, 8, 12, print) - 9.0) < 0.3


@needs_ffmpeg
def test_silence_returns_none(tmp_path):
    path = _write_wav(tmp_path / "silent.wav", np.zeros(SAMPLE_RATE * 8))
    assert audio_energy.find_transient_peak(path, 0, 8, print) is None


@pytest.mark.parametrize("start,end", [(5, 5), (9, 3), (0, -1)])
def test_degenerate_windows_return_none(tmp_path, start, end):
    assert audio_energy.find_transient_peak(tmp_path / "missing.mp4", start, end, print) is None


def test_missing_file_returns_none_rather_than_raising(tmp_path):
    assert audio_energy.find_transient_peak(tmp_path / "nope.mp4", 0, 5, print) is None
