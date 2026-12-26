"""
tests/test_segment_picker_contract.py
-----------------------------------------
Regression guard: pick_segments(words, energy_profile, log) with no
scoring_config must keep returning exactly the shape every existing caller
(podcast, podcast_broll, pick_movie_segments, topfive) already depends on --
this is the "same contract" requirement the LLM-scoring addition is not
allowed to break. Also covers the new scoring_config path's happy case and
its ConnectionError fallback.
"""

import requests

from workers import segment_picker, llm_segment_scorer
import niches


def _synthetic_words(count: int, word_spacing: float = 0.4):
    return [
        {"word": f"word{i}", "start": i * word_spacing, "end": i * word_spacing + word_spacing * 0.8}
        for i in range(count)
    ]


def _flat_energy_profile(duration: float):
    return [(t, 5.0) for t in range(int(duration))]


def test_pick_segments_default_contract_unchanged(capsys):
    words = _synthetic_words(300)
    energy_profile = _flat_energy_profile(words[-1]["end"])

    result = segment_picker.pick_segments(words, energy_profile, print, min_seconds=10, max_seconds=20, max_clips=3)

    assert isinstance(result, list)
    for clip in result:
        assert set(clip.keys()) >= {"start", "end", "score", "density_score", "energy_score"}
        assert "topic_slug" not in clip  # only ever present on the LLM-scored path
        assert clip["end"] > clip["start"]

    # chronological, non-overlapping -- the actual selection guarantee
    # every downstream consumer (ffmpeg stage, DB, API) relies on
    for a, b in zip(result, result[1:]):
        assert a["end"] <= b["start"]


def test_pick_segments_llm_scoring_happy_path(monkeypatch):
    words = _synthetic_words(60)
    energy_profile = _flat_energy_profile(words[-1]["end"])
    niche_config = niches.get_niche_config("anime_debate")

    def fake_call_ollama(prompt):
        # However many windows this batch actually contains, score them
        # all -- keeps this test agnostic to segment_picker's exact
        # windowing math instead of hardcoding a candidate count.
        import re
        window_count = len(re.findall(r"--- WINDOW \d+ ---", prompt))
        entries = [{"window": i, "score": 9, "topic_slug": "hot take exchange"} for i in range(window_count)]
        import json
        return json.dumps(entries)

    monkeypatch.setattr(llm_segment_scorer, "_call_ollama", fake_call_ollama)

    result = segment_picker.pick_segments(
        words, energy_profile, print, min_seconds=5, max_seconds=10, max_clips=2,
        scoring_config=niche_config,
    )

    assert result  # at least one clip selected
    assert all(c["topic_slug"] == "hot take exchange" for c in result)


def test_pick_segments_llm_scoring_falls_back_on_connection_error(monkeypatch):
    words = _synthetic_words(60)
    energy_profile = _flat_energy_profile(words[-1]["end"])
    niche_config = niches.get_niche_config("anime_debate")

    def raise_connection_error(prompt):
        raise requests.exceptions.ConnectionError("Ollama not running")

    monkeypatch.setattr(llm_segment_scorer, "_call_ollama", raise_connection_error)

    # Must NOT raise -- degrades to heuristic scoring for every candidate,
    # same "unreachable -> safe default" contract as music_vibe_agent.py.
    result = segment_picker.pick_segments(
        words, energy_profile, print, min_seconds=5, max_seconds=10, max_clips=2,
        scoring_config=niche_config,
    )

    assert isinstance(result, list)
    assert all(c.get("topic_slug") is None for c in result)
