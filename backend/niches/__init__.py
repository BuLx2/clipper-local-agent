"""
niches/
---------
Per-niche config profiles, layered ON TOP of a job's existing `mode`
(podcast/podcast_broll/movie) -- not a replacement for it. A niche selects
how Stage C scores clips, what Whisper vocabulary hints to use, how the
final clip filename is built, and whether diarization runs; `mode` still
decides the actual render path (crop-fill vs letterbox, B-roll or not).

"default" reproduces today's exact pipeline behavior (see default.py) --
every existing job that doesn't pass a niche gets it, so this system is
purely additive.

HOW TO ADD A THIRD NICHE:
1. Create niches/your_niche.py, following default.py/anime_debate.py's
   shape -- copy default.py as a starting point if the niche only needs to
   change a couple of fields.
2. Add it to NICHE_REGISTRY below.
3. Done -- POST /jobs with `"niche": "your_niche"` now uses it. No other
   file needs to change (pipeline.py, segment_picker.py etc. all read
   niche fields generically, not by name).
"""

from niches.default import DEFAULT
from niches.anime_debate import ANIME_DEBATE

NICHE_REGISTRY = {
    "default": DEFAULT,
    "anime_debate": ANIME_DEBATE,
}


def get_niche_config(niche_id: str) -> dict:
    """
    Returns a COPY of the named niche's config (never the registry's own
    dict -- callers are free to read/pass it around without risk of
    mutating the shared original). Raises ValueError with an actionable
    message if the niche doesn't exist, or if it's internally inconsistent
    (currently: scoring_mode == "llm" requires a real prompt template) --
    callers at the API layer turn this into a 400, not a 500 mid-pipeline.
    """
    if niche_id not in NICHE_REGISTRY:
        valid = ", ".join(sorted(NICHE_REGISTRY.keys()))
        raise ValueError(f"unknown niche '{niche_id}' -- must be one of: {valid}")

    config = dict(NICHE_REGISTRY[niche_id])

    if config["scoring_mode"] == "llm" and not (config.get("scoring_prompt_template") or "").strip():
        raise ValueError(
            f"niche '{niche_id}' has scoring_mode='llm' but no scoring_prompt_template -- "
            f"either set one in niches/{niche_id}.py or change scoring_mode to 'heuristic'"
        )

    return config
