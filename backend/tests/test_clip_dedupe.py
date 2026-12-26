"""
tests/test_clip_dedupe.py
-----------------------------
Guards the gate that stops a re-run shipping footage a previous run
already used.

The property that matters is asymmetric, and both halves are load
bearing:

  * The SAME clip, recompressed at a different bitrate/scale/brightness
    -- which is what a repost is -- must match. If it doesn't, the gate
    does nothing and re-runs duplicate footage.
  * DIFFERENT clips must not match. If they do, the gate silently eats
    usable footage and every job comes back short.

Also covers _order_for_countdown, which exists to keep the countdown's
ORDER separate from the SELECTION score -- see its docstring for why
audio transient magnitude is deliberately not used there.
"""

import shutil
import subprocess

import pytest

import topfive_pipeline
from workers import clip_dedupe
from config import DEDUPE_MAX_HAMMING_RATIO

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not on PATH"
)

THRESHOLD = int(clip_dedupe.SIGNATURE_BITS * DEDUPE_MAX_HAMMING_RATIO)


def _synthesize(path, seed, seconds=6, size="320x568", extra_filters=""):
    """A deterministic but non-uniform test clip.

    `mandelbrot` gives real structure that survives downscaling to 16x16
    -- a flat colour or plain noise source would make every signature
    either identical or random, and neither would test anything.
    """
    vf = f"format=gray{',' + extra_filters if extra_filters else ''}"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i",
        f"mandelbrot=size={size}:rate=15:start_scale={1.0 + seed * 0.7}",
        "-t", str(seconds), "-vf", vf, "-pix_fmt", "yuv420p", str(path),
    ], check=True, capture_output=True)
    return path


# --------------------------------------------------------------------
# Signature behaviour
# --------------------------------------------------------------------

@needs_ffmpeg
def test_same_clip_recompressed_still_matches(tmp_path):
    """The case the gate exists for: a repost is a re-encode."""
    original = _synthesize(tmp_path / "a.mp4", seed=0)

    # Re-encode hard: different scale, different bitrate, brighter.
    reposted = tmp_path / "a_repost.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-i", str(original),
        "-vf", "scale=180:320,eq=brightness=0.06:contrast=1.15",
        "-b:v", "180k", "-pix_fmt", "yuv420p", str(reposted),
    ], check=True, capture_output=True)

    left = clip_dedupe.compute_signature(original, print)
    right = clip_dedupe.compute_signature(reposted, print)
    assert left and right

    distance = clip_dedupe.hamming_distance(left, right)
    assert distance <= THRESHOLD, (
        f"a re-encode of the same clip scored {distance} bits apart, "
        f"over the {THRESHOLD}-bit threshold -- the gate would miss reposts"
    )


@needs_ffmpeg
def test_different_clips_do_not_match(tmp_path):
    """The other half: over-matching starves the countdown."""
    signatures = [
        clip_dedupe.compute_signature(
            _synthesize(tmp_path / f"c{i}.mp4", seed=i), print)
        for i in range(4)
    ]
    assert all(signatures)

    for i in range(len(signatures)):
        for j in range(i + 1, len(signatures)):
            distance = clip_dedupe.hamming_distance(signatures[i], signatures[j])
            assert distance > THRESHOLD, (
                f"clips {i} and {j} are different footage but scored "
                f"{distance} bits apart, inside the {THRESHOLD}-bit threshold"
            )


@needs_ffmpeg
def test_signature_is_stable_across_runs(tmp_path):
    clip = _synthesize(tmp_path / "stable.mp4", seed=2)
    assert (clip_dedupe.compute_signature(clip, print)
            == clip_dedupe.compute_signature(clip, print))


@needs_ffmpeg
def test_signature_width_is_fixed(tmp_path):
    """Short and long clips must produce comparable signatures -- a
    variable width would make hamming_distance bail out."""
    short = clip_dedupe.compute_signature(
        _synthesize(tmp_path / "short.mp4", seed=1, seconds=1), print)
    long_ = clip_dedupe.compute_signature(
        _synthesize(tmp_path / "long.mp4", seed=1, seconds=12), print)
    assert short and long_
    assert len(short) == len(long_)


def test_unreadable_file_returns_none_not_a_false_negative(tmp_path):
    """None means "the gate didn't run", never "not a duplicate"."""
    assert clip_dedupe.compute_signature(tmp_path / "nope.mp4", print) is None


# --------------------------------------------------------------------
# Distance + matching
# --------------------------------------------------------------------

def test_hamming_counts_bits():
    assert clip_dedupe.hamming_distance("00", "00") == 0
    assert clip_dedupe.hamming_distance("00", "ff") == 8
    assert clip_dedupe.hamming_distance("0f", "f0") == 8


@pytest.mark.parametrize("left,right", [
    ("", "ff"), ("ff", ""), ("ff", "ffff"), ("zz", "ff"),
])
def test_hamming_degenerate_inputs_are_maximally_distant(left, right):
    """A row written under a different DEDUPE_FRAME_COUNT must simply
    never match, not crash the job that read it."""
    assert clip_dedupe.hamming_distance(left, right) == clip_dedupe.SIGNATURE_BITS


def test_is_duplicate_finds_the_closest_match():
    signature = "f" * (clip_dedupe.SIGNATURE_BITS // 4)
    known = [
        {"signature": "0" * (clip_dedupe.SIGNATURE_BITS // 4), "title": "far"},
        {"signature": signature, "title": "exact"},
    ]
    assert clip_dedupe.is_duplicate(signature, known, print)["title"] == "exact"


def test_is_duplicate_returns_none_when_nothing_is_close():
    signature = "f" * (clip_dedupe.SIGNATURE_BITS // 4)
    known = [{"signature": "0" * (clip_dedupe.SIGNATURE_BITS // 4), "title": "far"}]
    assert clip_dedupe.is_duplicate(signature, known, print) is None


def test_is_duplicate_with_no_history_returns_none():
    assert clip_dedupe.is_duplicate("ff", [], print) is None


# --------------------------------------------------------------------
# Countdown ordering
# --------------------------------------------------------------------

def _moment(score, popularity_rank=None):
    return {"score": float(score), "popularity_rank": popularity_rank,
            "start": 0.0, "end": 7.0, "source_path": "x.mp4", "words": []}


def test_ordering_uses_popularity_not_relevance():
    """The most on-topic clip is routinely not the strongest one."""
    moments = [
        _moment(score=10, popularity_rank=5),   # perfectly on-topic, mediocre clip
        _moment(score=6, popularity_rank=0),    # less on-topic, Reddit's top post
        _moment(score=8, popularity_rank=2),
    ]
    ordered = topfive_pipeline._order_for_countdown(moments, print)
    assert [m["popularity_rank"] for m in ordered] == [0, 2, 5]
    # Selection scores are left alone -- ordering must not rewrite them.
    assert sorted(m["score"] for m in ordered) == [6.0, 8.0, 10.0]


def test_ordering_falls_back_to_score_without_popularity():
    """The YouTube compilation path has no per-segment popularity -- a
    segment cut out of a compilation has no popularity of its own."""
    moments = [_moment(score=3), _moment(score=9), _moment(score=6)]
    ordered = topfive_pipeline._order_for_countdown(moments, print)
    assert [m["score"] for m in ordered] == [9.0, 6.0, 3.0]


def test_ordering_falls_back_when_only_some_carry_popularity():
    """Mixed sources must not be ranked on a key half of them lack."""
    moments = [_moment(score=3, popularity_rank=0), _moment(score=9), _moment(score=6)]
    ordered = topfive_pipeline._order_for_countdown(moments, print)
    assert [m["score"] for m in ordered] == [9.0, 6.0, 3.0]


def test_ordering_is_reversed_into_a_countdown():
    """Playback order is weakest-first; the strongest moment lands last,
    which is the beat the rewatch loop depends on."""
    moments = [_moment(score=1, popularity_rank=9),
               _moment(score=1, popularity_rank=0),
               _moment(score=1, popularity_rank=4)]
    best_first = topfive_pipeline._order_for_countdown(moments, print)
    countdown = list(reversed(best_first))
    assert countdown[-1]["popularity_rank"] == 0
    assert countdown[0]["popularity_rank"] == 9


# --------------------------------------------------------------------
# Relevance scoring: unscored titles must not outrank scored ones
# --------------------------------------------------------------------

def test_unscored_titles_do_not_outrank_scored_ones(monkeypatch):
    """A live "skateboard fails" job opened on a burning building and a
    volcano, both at 10/10, because the model returned no line for them
    and the default was the maximum score. Callers SORT by this value,
    so an unscored title went to the front of the queue."""
    from workers import topic_meaning_agent
    from config import UNSCORED_SCORE, REDDIT_MIN_RELEVANCE_SCORE

    titles = ["a skateboard grind fail", "Haleakala in Maui Hawaii", "dudes save people from a fire"]
    # The model scores only the first, and drops the other two.
    monkeypatch.setattr(topic_meaning_agent, "_call_ollama", lambda prompt: "1: 9")

    scores = topic_meaning_agent._score_chunk(
        "skateboard fails", {"meaning": "skaters falling", "shows": [], "reject": []},
        titles, print)

    assert scores[0] == 9
    assert scores[1] == scores[2] == UNSCORED_SCORE
    assert max(scores) == 9, "an unscored title tied or beat the scored one"
    # Still fail-open: unscored survives the caller's threshold.
    assert UNSCORED_SCORE >= REDDIT_MIN_RELEVANCE_SCORE


def test_total_scoring_failure_still_keeps_everything(monkeypatch):
    from workers import topic_meaning_agent
    from config import UNSCORED_SCORE, REDDIT_MIN_RELEVANCE_SCORE

    monkeypatch.setattr(topic_meaning_agent, "_call_ollama",
                        lambda prompt: (_ for _ in ()).throw(RuntimeError("ollama down")))
    scores = topic_meaning_agent._score_chunk(
        "anything", {"meaning": "stuff", "shows": [], "reject": []},
        ["a", "b", "c"], print)

    assert scores == [UNSCORED_SCORE] * 3
    assert all(s >= REDDIT_MIN_RELEVANCE_SCORE for s in scores), "failure rejected everything"
