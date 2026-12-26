"""
workers/metadata_agent.py
----------------------------
Generates a title/description/hashtags for an ALREADY-RENDERED clip,
by transcribing that specific short clip file and asking the local
Ollama LLM to describe what's actually in it.

WHY RE-TRANSCRIBE THE CLIP RATHER THAN REUSE THE ORIGINAL FULL-VIDEO
TRANSCRIPT: the clips table only stores [start, end, score] for each
clip, not the actual words spoken in that window -- re-transcribing
here avoids a database schema change, and it's cheap: a rendered clip
is only 30-60 seconds long, so this runs in seconds, not the minutes a
full-video transcription takes.

WHY THIS IS SAFE IN A WAY THE EARLIER "SCRAPE THE ORIGINAL VIDEO'S
DESCRIPTION" IDEA WASN'T: this generates fresh, original text
describing what's actually said in YOUR rendered clip -- it's not
copying anyone else's metadata.

JSON EXTRACTION (this revision): the previous parser stripped a
```json fence only from the very START of the response, which fails
whenever the model adds preamble ("Here is the JSON:") -- a silent
failure that fell back to using a raw transcript snippet as the title
and empty hashtags. Same bug, same fix as script_agent.py and
broll_agent.py; _extract_json_object() tolerates preamble instead of
requiring the prompt to prevent it. Worth knowing this failure was
INVISIBLE before the added WARNING detail -- a generic-looking title
could mean either "the model wrote a weak title" or "the model wrote a
good title that got thrown away," and previously there was no way to
tell which.

METADATA SAFETY: same hashtag/title filtering as script_agent.py, via
the shared workers/hashtag_safety.py. This is the autopublish path for
Movie/Podcast clips (called from autopublish.py), so it's just as
exposed to the same risk as Content Engine output.
"""

import json
import requests
from pathlib import Path

from config import OLLAMA_URL, OLLAMA_MODEL
from workers import transcriber
from workers.hashtag_safety import filter_hashtags, clean_title


def _call_ollama(prompt: str, log) -> str:
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=120,
        )
        response.raise_for_status()
    except requests.exceptions.ConnectionError as e:
        raise RuntimeError(
            "Could not reach Ollama at http://localhost:11434 -- is it running?"
        ) from e
    return response.json()["response"]


def _extract_json_object(raw: str) -> str | None:
    """
    Pulls a JSON object out of a response that may have preamble,
    trailing commentary, and/or ``` fences around it -- see module
    docstring for why this is needed. Returns None if there's no
    plausible object at all.
    """
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def generate_clip_metadata(clip_path: Path, log) -> dict:
    """
    Returns {"title": ..., "description": ..., "hashtags": [...]}
    describing the actual content of `clip_path`.
    """
    log("[metadata] transcribing rendered clip for title/description generation...")
    words = transcriber.transcribe(clip_path, log)
    transcript_text = " ".join(w["word"] for w in words).strip()

    if not transcript_text:
        log("[metadata] no speech detected in clip -- using generic fallback metadata")
        return {"title": "Clip", "description": "A short clip.", "hashtags": ["shorts"]}

    prompt = f"""Here is a transcript of a short video clip:

"{transcript_text}"

Write metadata for uploading this as a YouTube Short:
- Title: catchy, under 60 characters, based on what's actually said.
  Do not include quotation marks. Describe the story/hook, not a
  clinical label of the topic category.
- Description: 1-2 sentences summarizing the clip
- Hashtags: 5 hashtags, no '#' symbol, just words. Prefer broad,
  high-traffic, general-audience tags over hyper-specific or clinical
  labels that name a sensitive category directly (avoid words like
  hate, racism, discrimination, violence, suicide, debtcrisis --
  describe the STORY, not the category it falls under).

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"title": "...", "description": "...", "hashtags": ["...", "..."]}}"""

    log("[metadata] asking local LLM to write title/description/hashtags...")
    raw = _call_ollama(prompt, log)

    candidate = _extract_json_object(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[metadata] WARNING: model didn't return valid JSON ({e}), using transcript snippet as fallback")
        parsed = {
            "title": transcript_text[:60],
            "description": transcript_text[:200],
            "hashtags": [],
        }

    # --- Safety backstop, same as script_agent.py ---
    original_hashtags = parsed.get("hashtags", [])
    safe_hashtags = filter_hashtags(original_hashtags)
    if safe_hashtags != original_hashtags:
        log(f"[metadata] hashtags filtered: {original_hashtags} -> {safe_hashtags}")
    parsed["hashtags"] = safe_hashtags

    original_title = parsed.get("title", "")
    safe_title = clean_title(original_title)
    if safe_title is None:
        safe_title = clean_title(transcript_text[:60]) or "Clip"
        log(f"[metadata] title flagged as risky, using fallback: \"{original_title}\" -> \"{safe_title}\"")
    parsed["title"] = safe_title

    log(f"[metadata] generated: {parsed.get('title', '')}")
    return parsed