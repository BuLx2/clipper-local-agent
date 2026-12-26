"""
workers/countdown_agent.py
------------------------------
Topfive-pipeline-only stage: turn the topic + the selected moments' own
transcripts into short, TTS-ready narration lines, one per moment, in
countdown order (weakest of the five first, best last).

Only called when a job actually wants narration (voice_engine != "none")
-- topfive_pipeline.py skips this entirely otherwise, since there's
nothing here worth spending an LLM call on for a silent video.

NO SEPARATE INTRO LINE (this revision): the on-screen title is now a
persistent HUD burned onto every segment throughout the whole video
(see workers/countdown_renderer.py), not a distinct intro screen -- so
there's no separate "intro" moment left to narrate.

SHORT ON PURPOSE: each moment's own clip length now varies per-moment
(TOPFIVE_CLIP_MIN_SECONDS-TOPFIVE_CLIP_MAX_SECONDS, config.py -- picked
per moment by segment_picker, not a fixed length anymore), so the
prompt is given each moment's own actual duration and asked for one
brief sentence sayable well within THAT, not a paragraph.

WHY A LOCAL LLM (Ollama), NOT A TEMPLATE: script_agent.py already
established this project's pattern for "turn real content into short
spoken copy" -- a local Ollama call, $0, no API key. This module
follows the exact same shape (one prompt, ask for JSON, tolerate
preamble/fences) rather than importing script_agent.py's private
helpers, so this stays a self-contained worker like every other one
in workers/.

FALLBACK: if Ollama is unreachable or returns something that isn't
parseable as N lines, this falls back to a plain "Number {rank}."
template rather than failing the whole job -- the video is still
watchable without witty narration, same philosophy as script_agent.py
falling back to raw text on bad JSON.
"""

import json
import requests

from config import OLLAMA_URL, OLLAMA_MODEL


def _call_ollama(prompt: str, log) -> str:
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


def _fallback_lines(ranked_transcripts: list[dict]) -> list[str]:
    return [f"Number {item['rank']}." for item in ranked_transcripts]


def _extract_json_array(raw: str) -> str | None:
    start = raw.find("[")
    end = raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def generate_nicknames(topic: str, ranked_transcripts: list[dict], log) -> list[str]:
    """
    One SHORT label per moment for the on-screen ranking ladder (the
    "4. Braincell" / "1. Menace" text) -- the ranking-channel convention
    of naming each entry rather than just numbering it.

    Deliberately separate from generate_narration_lines(): those are
    full spoken sentences for TTS, these are 1-2 word on-screen labels
    with a hard length cap, and a job can want one without the other
    (voice_engine="none" jobs still need ladder labels).

    Returns [{"label": str, "emoji": str}, ...], same length/order as
    `ranked_transcripts`. Falls back to plain "#N" labels (no emoji) if
    Ollama's unreachable or returns something unusable -- an unlabeled ladder still renders fine, so
    this must never block a job.
    """
    fallback = [f"#{item['rank']}" for item in ranked_transcripts]
    fallback_pairs = [{"label": f, "emoji": ""} for f in fallback]

    listing = "\n".join(
        f"#{item['rank']}: \"{item['transcript'][:300]}\""
        for item in ranked_transcripts
    )
    prompt = f"""For a "Top {len(ranked_transcripts)} {topic}" ranking video, write a
very short on-screen label for each moment below.

Rules:
- Format each entry as: Label|emoji
- Label: ONE or TWO words maximum. Hard limit, no exceptions.
- Punchy and specific to what actually happens in that moment.
- Title Case. No quotes, no numbering, no trailing punctuation.
- emoji: exactly ONE emoji that fits that moment.

Moments:
{listing}

Respond with ONLY a valid JSON array of {len(ranked_transcripts)} strings,
in the same order as the moments above, no other text:
["Label|emoji", "Label|emoji", ...]"""

    try:
        log(f"[countdown] asking local LLM for {len(ranked_transcripts)} ladder label(s)...")
        raw = _call_ollama(prompt, log)
    except requests.exceptions.ConnectionError:
        log("[countdown] WARNING: couldn't reach Ollama -- using plain #N ladder labels")
        return fallback_pairs
    except Exception as e:
        log(f"[countdown] WARNING: Ollama call failed ({e}) -- using plain #N ladder labels")
        return fallback_pairs

    candidate = _extract_json_array(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON array found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, list) or len(parsed) != len(ranked_transcripts):
            raise ValueError(f"expected {len(ranked_transcripts)} labels, got {len(parsed) if isinstance(parsed, list) else type(parsed)}")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[countdown] WARNING: unusable label JSON ({e}) -- using plain #N ladder labels")
        return fallback_pairs

    # Trim defensively -- a model that ignores "two words max" shouldn't
    # be able to push a paragraph into the ladder and break the layout.
    labels = []
    for i, value in enumerate(parsed):
        raw_value = str(value).strip().strip('"')
        label_part, _, emoji_part = raw_value.partition("|")
        text = " ".join(label_part.strip().split()[:2])
        emoji = emoji_part.strip().split(" ")[0][:4] if emoji_part.strip() else ""
        labels.append({"label": text or fallback[i], "emoji": emoji})
    log(f"[countdown] ladder labels: {', '.join(l['label'] for l in labels)}")
    return labels


def generate_narration_lines(topic: str, ranked_transcripts: list[dict], log) -> list[str]:
    """
    `ranked_transcripts`: [{"rank": 5, "transcript": "...", "duration": 9}, ...,
    {"rank": 1, "transcript": "...", "duration": 14}], already in countdown
    playback order (weakest of the five first). `duration` is that
    moment's own clip length in seconds (varies per moment -- see
    topfive_pipeline.py), used to keep each line sayable within ITS OWN
    clip rather than assuming every clip is the same length.

    Returns a list of strings, same length and order as `ranked_transcripts`.
    """
    fallback = _fallback_lines(ranked_transcripts)

    moments_listing = "\n".join(
        f"#{item['rank']} (clip is ~{item['duration']}s long) transcript: \"{item['transcript'][:400]}\""
        for item in ranked_transcripts
    )
    prompt = f"""You are writing narration for a "Top {len(ranked_transcripts)} {topic}" countdown video.
Below are the moments, transcribed from the source footage, listed in
countdown order (the weakest first, the single best moment last), each
with its own clip's actual length in seconds.

{moments_listing}

Write exactly {len(ranked_transcripts)} short spoken sentences, one per moment
listed above, IN THE SAME ORDER. Each line must be ONE brief sentence
that's comfortably sayable within THAT moment's own clip length noted
above (roughly 2-3 spoken words per second) -- announce the rank and
tease what's about to happen. Plain spoken language, no emojis, no hashtags.

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"lines": ["...", ...]}}"""

    try:
        log("[countdown] asking local LLM to write narration lines...")
        raw = _call_ollama(prompt, log)
    except requests.exceptions.ConnectionError:
        log("[countdown] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- using plain fallback narration")
        return fallback_pairs
    except Exception as e:
        log(f"[countdown] WARNING: Ollama call failed ({e}) -- using plain fallback narration")
        return fallback_pairs

    candidate = _extract_json_object(raw)
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
        lines = parsed.get("lines")
        if not isinstance(lines, list) or len(lines) != len(ranked_transcripts):
            raise ValueError(f"expected exactly {len(ranked_transcripts)} lines")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[countdown] WARNING: model didn't return usable JSON ({e}) -- using plain fallback narration")
        return fallback_pairs

    log(f"[countdown] narration written: {len(lines)} lines")
    return [str(line) for line in lines]
