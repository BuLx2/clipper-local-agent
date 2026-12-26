"""
workers/script_agent.py
--------------------------
Stage 2: turn a list of candidate topics into ONE chosen topic plus a
full script, title, description, and hashtags -- via a locally-running
LLM (Ollama), so this stage costs nothing per run.

WHY OLLAMA SPECIFICALLY: it runs models entirely on your own machine
and exposes a simple local HTTP API (http://localhost:11434) -- no API
key, no per-token cost, no data leaving your computer.

WHY TWO SEPARATE LLM CALLS (rank, then write) INSTEAD OF ONE: asking a
model to both judge 8 candidates AND write a full script in a single
prompt tends to produce worse results on both tasks.

JSON EXTRACTION (this revision): the previous parser stripped a
````json fence only from the very START of the response. That fails the
moment the model adds any preamble ("Here is the JSON:"), which local
models do regularly no matter how firmly the prompt forbids it -- and
the failure was SILENT, falling back to raw-text-as-script and empty
hashtags while looking like the model had simply produced bad output.
This exact bug was caught in broll_agent.py, where it was discarding
perfectly good search queries and substituting generic fallbacks;
_extract_json_object() applies the same fix here. The parser now
tolerates preamble rather than the prompt having to prevent it.

METADATA SAFETY: title/hashtags go through workers/hashtag_safety.py
before being returned -- see that module's docstring for the real
incident that motivated this (a video tagged #hatecrime
#discrimination got 6 views against 900-1,600+ on every other same-day
video from this pipeline).
"""

import json
import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL, SCRIPT_TARGET_WORDS
from workers.hashtag_safety import filter_hashtags, clean_title


def _call_ollama(prompt: str, log) -> str:
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=300,
        )
        response.raise_for_status()
    except requests.exceptions.ConnectionError as e:
        raise RuntimeError(
            "Could not reach Ollama at http://localhost:11434 -- is `ollama serve` "
            "running? (See README setup steps.)"
        ) from e

    return response.json()["response"]


def _extract_json_object(raw: str) -> str | None:
    """
    Pulls a JSON object out of a response that may have preamble,
    trailing commentary, and/or ``` fences around it. Finding the
    first '{' and last '}' is deliberately crude but robust -- it
    doesn't care what surrounds the object or how fences are placed.
    Returns None if there's no plausible object at all.
    """
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def pick_best_topic(candidates: list[dict], niche_prompt: str, log) -> dict:
    listing = "\n".join(f"{i+1}. {c['title']} ({c['source']})" for i, c in enumerate(candidates))
    prompt = f"""You are choosing the single best topic for a short-form video about "{niche_prompt}".

Candidates:
{listing}

Reply with ONLY the number of the best candidate (e.g. "3"). Pick whichever
is most interesting, surprising, or timely for a general audience. No
explanation, just the number."""

    log("[script] asking local LLM to pick the best topic...")
    raw = _call_ollama(prompt, log).strip()

    match = re.search(r"\d+", raw)
    idx = int(match.group()) - 1 if match else 0
    idx = max(0, min(idx, len(candidates) - 1))

    chosen = candidates[idx]
    log(f"[script] chosen topic: {chosen['title']}")
    return chosen


def generate_script(topic: dict, niche_prompt: str, log) -> dict:
    prompt = f"""Write a short-form vertical video script about this topic:

Title: {topic['title']}
Context: {topic['summary']}

Requirements:
- Script: a spoken voiceover script, approximately {SCRIPT_TARGET_WORDS} words,
  punchy and attention-grabbing from the first sentence, plain spoken
  language (this will be read aloud by text-to-speech).
- Title: a short, catchy video title (under 60 characters). Do not
  include quotation marks. Describe the story/hook, not a clinical
  label of the topic category.
- Description: 1-2 sentences for the video's description field.
- Hashtags: 5 hashtags, no '#' symbol, just the words. Prefer broad,
  high-traffic, general-audience tags (e.g. storytime, shorts,
  truestory) over hyper-specific or clinical labels that name a
  sensitive category directly (avoid words like hate, racism,
  discrimination, violence, suicide, debtcrisis -- describe the STORY,
  not the category it falls under).

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"title": "...", "script": "...", "description": "...", "hashtags": ["...", "..."]}}"""

    log("[script] generating script, title, description, hashtags...")
    raw = _call_ollama(prompt, log)

    candidate = _extract_json_object(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[script] WARNING: model didn't return valid JSON ({e}), using raw text as script")
        parsed = {
            "title": topic["title"][:60],
            "script": raw.strip(),
            "description": topic["summary"][:200],
            "hashtags": [],
        }

    word_count = len(parsed.get("script", "").split())
    log(f"[script] script generated: {word_count} words")

    # --- Safety backstop: filter/clean regardless of what the LLM
    # actually followed from the prompt above ---
    original_hashtags = parsed.get("hashtags", [])
    safe_hashtags = filter_hashtags(original_hashtags)
    if safe_hashtags != original_hashtags:
        log(f"[script] hashtags filtered: {original_hashtags} -> {safe_hashtags}")
    parsed["hashtags"] = safe_hashtags

    original_title = parsed.get("title", "")
    safe_title = clean_title(original_title)
    if safe_title is None:
        # Title itself contained a risky word -- fall back to a
        # generic, safe title rather than a grammatically mangled one
        # (see hashtag_safety.clean_title()'s docstring for why we
        # don't try to splice risky words out mid-title).
        safe_title = (topic.get("title") or "Untitled")[:60]
        safe_title = clean_title(safe_title) or "Untitled"
        log(f"[script] title flagged as risky, using fallback: \"{original_title}\" -> \"{safe_title}\"")
    parsed["title"] = safe_title

    return parsed
