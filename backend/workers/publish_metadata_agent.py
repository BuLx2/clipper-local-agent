"""
workers/publish_metadata_agent.py
------------------------------------
On-demand "autofill" for the publish form: turns a content job's own
topic/niche_prompt (+ whatever title/description it already has) into
an optimized YouTube Shorts title -- WITH a couple of relevant
hashtags baked directly into the title text itself (common Shorts SEO
practice: "... #cats #shorts" at the end of the title, not just tucked
into the description/tags) -- plus a description and a separate
hashtags list for the video's tags field.

WHY A SEPARATE MODULE, NOT REUSING script_agent.generate_script():
that function is topic-research-pipeline-specific (expects a `topic`
dict with summary/source, and always writes a spoken SCRIPT alongside
the metadata) -- a job asking for this is publish-ready already and
doesn't need a script rewritten, just better publish metadata. This
mirrors that module's JSON-prompt/fallback shape instead of its API.

SAFETY: reuses hashtag_safety.py's filter_hashtags()/clean_title() --
the same risky-hashtag-word and title-cleaning logic script_agent.py
already relies on, following the real incident documented in that
module's docstring (a video's reach cratering after a hyper-specific
sensitive-topic hashtag got embedded in its metadata). Applies equally
here since this title also gets published unattended-ish (a human
clicks Publish, but doesn't necessarily scrutinize every hashtag).

FALLBACK: any failure (Ollama unreachable, bad JSON, flagged title)
falls back to the job's EXISTING title/description untouched -- an
autofill that does nothing is a non-event; the user just edits the
fields manually, same as before this button existed.
"""

import json
import requests

from config import OLLAMA_URL, OLLAMA_MODEL
from workers.hashtag_safety import filter_hashtags, clean_title

_TITLE_MAX_CHARS = 70


def _call_ollama(prompt: str, log) -> str:
    response = requests.post(
        OLLAMA_URL,
        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()["response"]


def _extract_json_object(raw: str) -> str | None:
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def generate_publish_metadata(topic: str, existing_title: str, existing_description: str, log) -> dict:
    """
    Returns {"title": str, "description": str, "hashtags": list[str]}.
    `title` is capped at _TITLE_MAX_CHARS (70) total -- a short hook
    phrase using MOST of that budget, then whatever room is left
    filled with hashtags baked directly into the title text itself
    (e.g. "Cats Being Absolute Menaces #cats #shorts"). `hashtags` is a
    SEPARATE list of up to 5 for the video's tags field -- kept
    alongside the in-title ones, not replaced by them, since tags and
    in-title hashtags serve different YouTube surfaces.
    """
    fallback = {
        "title": existing_title or "Untitled",
        "description": existing_description or "",
        "hashtags": [],
    }

    prompt = f"""You are writing YouTube Shorts publish metadata for a video about "{topic}".
Existing working title: "{existing_title}"
Existing description: "{existing_description}"

Write:
- Title: MUST be {_TITLE_MAX_CHARS} characters or less, TOTAL, including
  hashtags -- this is a hard limit, not a suggestion. Spend most of that
  budget on a punchy, clickbait-y hook that makes people stop scrolling,
  then use whatever characters are left (after the hook) for 1-2 relevant
  hashtags baked directly into the end of the title text itself (e.g.
  "Cats Being Absolute Menaces #cats #shorts"). If there's no room left for
  a hashtag after a good hook, that's fine -- the {_TITLE_MAX_CHARS}-char
  cap wins over fitting a hashtag in. No quotation marks.
- Description: 1-2 sentences for the video's description field, no hashtags.
- Hashtags: 5 hashtags for the video's tags field (separate from the ones
  in the title -- both are used), no '#' symbol, just the words. Prefer
  broad, high-traffic, general-audience tags (shorts, viral, fyp, trending,
  and 1-2 specific to the topic) over hyper-specific or clinical labels.

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"title": "...", "description": "...", "hashtags": ["...", "..."]}}"""

    try:
        log("[publish-metadata] asking local LLM for an optimized title + hashtags...")
        raw = _call_ollama(prompt, log)
    except requests.exceptions.ConnectionError:
        log("[publish-metadata] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- keeping existing metadata")
        return fallback
    except Exception as e:
        log(f"[publish-metadata] WARNING: Ollama call failed ({e}) -- keeping existing metadata")
        return fallback

    candidate = _extract_json_object(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[publish-metadata] WARNING: model didn't return usable JSON ({e}) -- keeping existing metadata")
        return fallback

    safe_title = clean_title(str(parsed.get("title") or ""))
    if safe_title is None:
        log("[publish-metadata] generated title flagged as risky or empty -- keeping existing title")
        safe_title = fallback["title"]

    safe_hashtags = filter_hashtags([str(h) for h in (parsed.get("hashtags") or [])])
    description = str(parsed.get("description") or fallback["description"]).strip()

    log(f"[publish-metadata] generated title: \"{safe_title}\"")
    return {"title": safe_title[:_TITLE_MAX_CHARS], "description": description, "hashtags": safe_hashtags}
