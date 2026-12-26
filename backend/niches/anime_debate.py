"""
niches/anime_debate.py
-------------------------
Panel-style anime commentary/debate podcasts -- multiple speakers arguing
about shows/characters. Biases clip selection toward moments that actually
generate reactions (disagreement, a strong opinion, a name-drop, a
punchline) instead of generic "people are talking a lot" density.

WHISPER_HOTWORDS is intentionally left empty -- filling it with invented
anime titles/character names would just be guessing. Add the actual
recurring names for your show here; faster-whisper's initial_prompt uses
them to bias transcription toward the correct spelling instead of a
phonetic near-miss.
"""

# This is CRITERIA text only -- workers/llm_segment_scorer.py wraps it with
# the shared response-format instructions (JSON array, 0-10 score, topic
# slug) so every niche's prompt only has to describe WHAT to look for, not
# how to format the answer.
_SCORING_PROMPT = """\
You are scoring moments from a panel-style anime commentary/debate podcast,
where multiple hosts argue about anime, characters, and takes.

Score each window 0-10 on how much it deserves to be a standalone short
clip. Favor:
- Strong opinions or "hot takes" stated with conviction
- Disagreement or arguments BETWEEN speakers -- someone pushing back,
  interrupting, or calling out another host's take
- Anime character or show name-drops tied to an actual opinion about them
  (not just a passing mention)
- Punchlines, comedic timing, a joke that lands
- Quotable one-liners -- a single sentence that would work as a caption on
  its own

Score LOW: a single host explaining plot/lore with no opinion or reaction
from anyone else, throat-clearing/scheduling talk, or a long monologue with
no pushback.

{diarization_instruction}

Window text follows. Score based on what's actually said, not how loud or
fast it's spoken."""

# Appended to _SCORING_PROMPT only when diarization succeeded and
# speaker-labeled words are available for this window -- see
# llm_segment_scorer.py. When diarization is unavailable, this instruction
# is simply omitted rather than asking the LLM to reason about speakers it
# has no data for.
_DIARIZATION_INSTRUCTION = (
    "Each line below is tagged with WHO is speaking. Multi-speaker "
    "back-and-forth exchanges (a take followed by a real response, not "
    "just two people talking near each other) should score noticeably "
    "higher than a single speaker's uninterrupted monologue of the same "
    "length -- the back-and-forth IS the format this niche is optimizing for."
)

ANIME_DEBATE = {
    "id": "anime_debate",
    "scoring_mode": "llm",
    "scoring_prompt_template": _SCORING_PROMPT,
    "diarization_instruction": _DIARIZATION_INSTRUCTION,
    # Placeholder -- fill in the actual recurring anime/character/show
    # names for your content. Left empty on purpose; see module docstring.
    "whisper_hotwords": [],
    "output_naming_template": "{source_title}_{topic_slug}_{start_ts}",
    "diarization_enabled": True,
    "clip_min_seconds": None,
    "clip_max_seconds": None,
    "max_clips_per_job": None,
}
