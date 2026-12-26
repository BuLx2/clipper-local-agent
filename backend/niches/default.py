"""
niches/default.py
--------------------
The niche every podcast/podcast_broll job already ran as before the niche
config system existed. Every field here reproduces TODAY'S actual behavior
exactly -- this file exists so "default" is an explicit, readable config
rather than a special-cased None scattered through pipeline.py.
"""

DEFAULT = {
    "id": "default",
    # Plain density+energy(+topic) heuristic -- see segment_picker.py.
    # Never touches Ollama, so this niche has zero external dependencies,
    # same as the pipeline always has.
    "scoring_mode": "heuristic",
    "scoring_prompt_template": None,
    "whisper_hotwords": [],
    # The descriptive-filename upgrade (workers/naming.py) applies to
    # every niche, including this one -- it's a universal improvement,
    # just expressed as a per-niche-overridable template.
    "output_naming_template": "{source_title}_{topic_slug}_{start_ts}",
    "diarization_enabled": False,
    "clip_min_seconds": None,
    "clip_max_seconds": None,
    "max_clips_per_job": None,
}
