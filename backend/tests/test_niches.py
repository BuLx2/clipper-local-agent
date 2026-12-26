"""
tests/test_niches.py
-----------------------
Registry loading + validation for niches/__init__.py. Run with:
    python -m pytest backend/tests/  (from the repo's video-clipper/ dir)
"""

import pytest

import niches


def test_default_niche_reproduces_todays_behavior():
    config = niches.get_niche_config("default")
    assert config["scoring_mode"] == "heuristic"
    assert config["scoring_prompt_template"] is None
    assert config["diarization_enabled"] is False
    assert config["whisper_hotwords"] == []


def test_anime_debate_niche_is_llm_scored_with_diarization_on():
    config = niches.get_niche_config("anime_debate")
    assert config["scoring_mode"] == "llm"
    assert config["scoring_prompt_template"]  # non-empty
    assert config["diarization_enabled"] is True


def test_unknown_niche_raises_value_error():
    with pytest.raises(ValueError, match="unknown niche"):
        niches.get_niche_config("does_not_exist")


def test_llm_niche_missing_prompt_template_raises_value_error(monkeypatch):
    monkeypatch.setitem(niches.NICHE_REGISTRY, "broken_niche", {
        "id": "broken_niche",
        "scoring_mode": "llm",
        "scoring_prompt_template": "",  # missing/empty on purpose
        "whisper_hotwords": [],
        "output_naming_template": "{source_title}_{topic_slug}_{start_ts}",
        "diarization_enabled": False,
        "clip_min_seconds": None,
        "clip_max_seconds": None,
        "max_clips_per_job": None,
    })
    with pytest.raises(ValueError, match="scoring_prompt_template"):
        niches.get_niche_config("broken_niche")


def test_get_niche_config_returns_a_copy_not_the_registry_dict():
    config = niches.get_niche_config("default")
    config["scoring_mode"] = "mutated"
    assert niches.NICHE_REGISTRY["default"]["scoring_mode"] == "heuristic"
