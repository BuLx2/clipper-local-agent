"""
workers/channel_niche_agent.py
----------------------------------
Channel Replicator's judgment step: given a representative sample of a
channel's videos (title/views/duration, plus upload dates and
descriptions for the handful that got a targeted resolve -- see
workers/channel_scraper.py), asks a local Ollama model to reverse-
engineer what the channel is actually doing and how you could apply it
to your own content.

SAME "ask for one structured JSON object, tolerate preamble/fences"
SHAPE as workers/countdown_agent.py -- one prompt, one call, no
conversation. FAIL-SOFT the same way every other *_agent.py in this
codebase does: Ollama unreachable or a bad response degrades to a
plain "analysis unavailable" result rather than failing the whole
channel_replicator.py run.
"""

import json
import requests

from config import OLLAMA_URL, OLLAMA_MODEL

_UNAVAILABLE_RESULT = {
    "niche_summary": "Analysis unavailable -- couldn't reach the local LLM (is `ollama serve` running?).",
    "content_pillars": [],
    "title_patterns": None,
    "cadence_notes": None,
    "replication_playbook": [],
}


def _call_ollama(prompt: str) -> str:
    response = requests.post(
        OLLAMA_URL,
        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
        timeout=120,
    )
    response.raise_for_status()
    return response.json()["response"]


def _extract_json_object(raw: str) -> str | None:
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def _format_duration(seconds) -> str:
    if not seconds:
        return "unknown length"
    seconds = int(seconds)
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}:{secs:02d}"


def _video_listing(videos: list[dict]) -> str:
    lines = []
    for v in videos:
        views = v.get("views")
        views_text = f"{views:,} views" if isinstance(views, (int, float)) else "views unknown"
        lines.append(f'- "{v.get("title", "Untitled")}" -- {views_text}, {_format_duration(v.get("duration"))}')
    return "\n".join(lines)


def analyze_channel_niche(channel_label: str, videos: list[dict], log) -> dict:
    """
    `videos`: [{"title", "views", "duration" (seconds, may be None),
    "uploaded_at" (unix ts, may be None), "description" (may be None)},
    ...] -- a representative sample (top-viewed + most-recent, deduped),
    newest/highest-viewed first is fine either way, the prompt doesn't
    depend on ordering.

    Returns a dict with keys niche_summary (str), content_pillars
    (list[str]), title_patterns (str), cadence_notes (str),
    replication_playbook (list[str]). Falls back to a fixed
    "unavailable" result (same shape, empty/placeholder values) on any
    failure -- channel_replicator.py stores whatever comes back either
    way, it never treats this as a hard error.
    """
    if not videos:
        log("[channel-niche] no videos to analyze")
        return dict(_UNAVAILABLE_RESULT, niche_summary="No videos were found for this channel.")

    listing = _video_listing(videos)
    prompt = f"""You're analyzing the YouTube channel "{channel_label}" to help someone
understand its niche and replicate its success formula on their OWN
channel. Here are {len(videos)} of its videos:

{listing}

Based on this, write:
1. "niche_summary": 2-3 sentences on what this channel is actually about
   and the core reason it works (not just "they make videos about X" --
   what's the specific angle or hook that makes THIS channel work).
2. "content_pillars": 3-5 recurring content themes or formats you can see
   repeated across these titles (short phrases, not full sentences).
3. "title_patterns": 1-2 sentences describing the actual PATTERN in how
   they title videos -- structure, specific words/phrases that recur,
   capitalization style, whether they use numbers/questions/superlatives.
4. "cadence_notes": 1 sentence on upload frequency/rhythm if you can tell
   from the data, otherwise say what content mix you observe instead.
5. "replication_playbook": 5-6 CONCRETE, SPECIFIC things someone could
   copy for their own channel -- not generic advice like "post
   consistently," actual specifics like "use their exact title structure
   of [X]: [Y]" or "their videos are consistently 8-12 minutes, not
   longer." Reference the actual titles/patterns above.

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"niche_summary": "...", "content_pillars": ["...", ...],
"title_patterns": "...", "cadence_notes": "...",
"replication_playbook": ["...", ...]}}"""

    try:
        log(f"[channel-niche] asking local LLM to analyze \"{channel_label}\"...")
        raw = _call_ollama(prompt)
    except requests.exceptions.ConnectionError:
        log("[channel-niche] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- analysis unavailable")
        return dict(_UNAVAILABLE_RESULT)
    except Exception as e:
        log(f"[channel-niche] WARNING: Ollama call failed ({e}) -- analysis unavailable")
        return dict(_UNAVAILABLE_RESULT)

    candidate = _extract_json_object(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[channel-niche] WARNING: model didn't return usable JSON ({e}) -- analysis unavailable")
        return dict(_UNAVAILABLE_RESULT)

    result = {
        "niche_summary": str(parsed.get("niche_summary") or _UNAVAILABLE_RESULT["niche_summary"]),
        "content_pillars": [str(p) for p in parsed.get("content_pillars", []) if p],
        "title_patterns": str(parsed.get("title_patterns")) if parsed.get("title_patterns") else None,
        "cadence_notes": str(parsed.get("cadence_notes")) if parsed.get("cadence_notes") else None,
        "replication_playbook": [str(p) for p in parsed.get("replication_playbook", []) if p],
    }
    log(f"[channel-niche] analysis complete: {len(result['content_pillars'])} pillar(s), "
        f"{len(result['replication_playbook'])} playbook item(s)")
    return result
