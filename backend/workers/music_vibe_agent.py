"""
workers/music_vibe_agent.py
------------------------------
Classifies a clip's transcript into ONE vibe category, matching the
subfolder names actually present in the user's local music library
(workers/music_library.py). One Ollama call per clip -- same "small,
focused LLM call with a strict allowed-answer set" pattern as
scene_agent.py's boundary picker.

WHY A FIXED CATEGORY LIST INSTEAD OF LETTING THE MODEL INVENT ONE:
the categories must match real folder names on disk exactly, or
music_library.py has nothing to look up. Giving the model an open
question ("what mood is this?") risks answers like "melancholic" or
"upbeat" that don't correspond to any actual folder. Instead it's
given the literal list of folder names and told to pick one -- the
model's job is classification against a known set, not invention.
"""

import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL, MUSIC_VIBE_CATEGORIES, MUSIC_DEFAULT_VIBE


def _call_ollama(prompt: str, log) -> str | None:
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=60,
        )
        response.raise_for_status()
        return response.json()["response"]
    except Exception as e:
        log(f"[music] WARNING: vibe classification failed ({e}), using default vibe")
        error_response = getattr(e, "response", None)
        if error_response is not None:
            log(f"[music] Ollama response body: {error_response.text[:500]}")
        return None


def classify_vibe(transcript_text: str, log) -> str:
    """
    Returns ONE of MUSIC_VIBE_CATEGORIES, chosen to match the overall
    tone of `transcript_text`. Falls back to MUSIC_DEFAULT_VIBE on any
    failure (Ollama unreachable, empty transcript, unparseable/invalid
    answer) -- this never blocks a render, same graceful-degradation
    pattern as every other LLM-calling stage in this pipeline.
    """
    if not transcript_text.strip():
        return MUSIC_DEFAULT_VIBE

    options_list = "\n".join(f"- {v}" for v in MUSIC_VIBE_CATEGORIES)
    prompt = f"""Here is a transcript of a short clip:

"{transcript_text[:800]}"

Which ONE of these mood categories best fits the overall tone of this
clip? Pick exactly one, even if several could apply -- choose the
single best fit.

{options_list}

Reply with ONLY the category name, spelled EXACTLY as shown above.
No explanation, no punctuation, just the category name."""

    log("[music] asking local LLM to classify the clip's vibe...")
    raw = _call_ollama(prompt, log)
    if raw is None:
        return MUSIC_DEFAULT_VIBE

    cleaned = raw.strip()
    log(f"[music] raw vibe response: \"{cleaned}\"")

    # Defensive match: exact match first, then case-insensitive, then
    # "does the response CONTAIN one of the category names" as a last
    # resort for a model that adds stray words despite instructions.
    for category in MUSIC_VIBE_CATEGORIES:
        if cleaned == category:
            log(f"[music] vibe classified: {category}")
            return category

    cleaned_lower = cleaned.lower()
    for category in MUSIC_VIBE_CATEGORIES:
        if cleaned_lower == category.lower():
            log(f"[music] vibe classified: {category}")
            return category

    for category in MUSIC_VIBE_CATEGORIES:
        if category.lower() in cleaned_lower:
            log(f"[music] vibe classified (partial match): {category}")
            return category

    log(f"[music] couldn't match \"{cleaned}\" to any known vibe -- using default ({MUSIC_DEFAULT_VIBE})")
    return MUSIC_DEFAULT_VIBE