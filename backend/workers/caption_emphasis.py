"""
workers/caption_emphasis.py
------------------------------
Picks which words in a clip's transcript deserve visual emphasis in
the burned-in captions -- one word highlighted per caption chunk,
similar to popular short-form caption styles, but NOT animated (no
per-word timing/pop-in -- see subtitles.py, chunks still render as
static multi-word blocks, just with one word colored differently).

WHY ONE LLM CALL PER CLIP, NOT ONE PER CAPTION CHUNK: a clip has
roughly 10-20 caption chunks. Calling Ollama once per chunk would mean
10-20 requests per clip, multiplying both latency and the chance of
hitting the same kind of Ollama failures already seen elsewhere in
this project. One call over the WHOLE clip's transcript, asking for an
ordered list of emphasis-worthy words, is far more efficient and has
one failure point instead of many.

ALIGNMENT, NOT TEXT REWRITING: unlike title_agent.py (which asks the
LLM to return marked-up text and re-tokenizes it), this asks for a
plain ordered JSON list of words, then ALIGNS that list back to the
real whisper word objects via forward-searching exact matching (see
_align_emphasis). This avoids trusting the LLM to preserve exact
transcript wording/punctuation/capitalization -- something title_agent
had real problems with earlier in this project. If the LLM skips a
word or rewords something, alignment just fails to match THAT one
word and moves on -- it doesn't stall or corrupt matching for
everything after it, since the search position only ever advances
forward, never resets.

GRACEFUL DEGRADATION: any failure (Ollama unreachable, bad JSON, empty
response) returns an all-False emphasis list -- captions still render
normally, just without emphasis coloring. This is a nice-to-have
visual feature, not something that should ever block a render.
"""

import json
import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL, CAPTION_EMPHASIS_RATIO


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
        log(f"[captions] WARNING: emphasis-word generation failed ({e}), captions will render with no emphasis")
        error_response = getattr(e, "response", None)
        if error_response is not None:
            log(f"[captions] Ollama response body: {error_response.text[:500]}")
        return None


def _normalize(word: str) -> str:
    return re.sub(r"[^a-zA-Z0-9']", "", word).lower()


def _align_emphasis(words: list[dict], emphasis_words: list[str]) -> list[bool]:
    """
    For each target word in `emphasis_words` (in order), searches
    forward through `words` starting from wherever the last match left
    off, and flags the first exact (normalized) match found. A target
    with no match anywhere ahead is simply skipped -- it does NOT
    reset or stall the search position, so one bad/unmatched LLM
    suggestion can't break emphasis for the rest of the clip.
    """
    flags = [False] * len(words)
    search_start = 0
    for target in emphasis_words:
        target_norm = _normalize(target)
        if not target_norm:
            continue
        for i in range(search_start, len(words)):
            if _normalize(words[i]["word"]) == target_norm:
                flags[i] = True
                search_start = i + 1
                break
    return flags


def choose_emphasis_words(words: list[dict], log) -> list[bool]:
    """
    Returns a list of booleans, same length and order as `words` --
    True where that word should render highlighted in the burned-in
    captions. Returns all-False on any failure (see module docstring).
    """
    transcript_text = " ".join(w["word"] for w in words).strip()
    if not transcript_text:
        return [False] * len(words)

    approx_target_count = max(1, len(words) // CAPTION_EMPHASIS_RATIO)

    prompt = f"""Transcript of a short video clip:

"{transcript_text}"

Pick roughly {approx_target_count} of the SINGLE MOST IMPORTANT words
in this transcript -- words that deserve visual emphasis if this were
shown as captions (strong nouns, numbers, surprising words, emotional
words -- not filler words like "the", "and", "just").

Reply with ONLY a JSON array of the exact words, in the SAME ORDER
they appear in the transcript, spelled EXACTLY as they appear (same
capitalization, no punctuation added). Example format:
["word1", "word2", "word3"]

No other text, no explanation, just the JSON array."""

    log("[captions] asking local LLM to pick emphasis words for captions...")
    raw = _call_ollama(prompt, log)
    if raw is None:
        return [False] * len(words)

    try:
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        emphasis_words = json.loads(cleaned)
        if not isinstance(emphasis_words, list):
            raise ValueError("response was not a JSON array")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[captions] WARNING: couldn't parse emphasis words ({e}), captions will render with no emphasis")
        return [False] * len(words)

    flags = _align_emphasis(words, [str(w) for w in emphasis_words])
    matched_count = sum(flags)
    log(f"[captions] emphasis: {matched_count}/{len(emphasis_words)} suggested words matched and will be highlighted")
    return flags