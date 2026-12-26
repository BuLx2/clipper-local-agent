"""
workers/broll_agent.py
-------------------------
Decides WHAT stock footage to show during B-roll coverage zones, and
exactly WHEN each piece starts and ends.

GAP-FREE COVERAGE (this revision): a B-roll segment previously covered
only its OWN sentence's [start, end] -- but consecutive sentences
almost never touch exactly, so a tiny pause between them let the real
face flash back in for a fraction of a second, reading as a stray,
unintended cut ("off beat"). compute_coverage_spans() fixes this by
extending each B-roll segment's END to the START of the very next
sentence in the full sequence (broll or not) -- so within a coverage
zone, one segment's end is always exactly the next one's start, with
zero gap. The only time a segment's end is its own sentence's actual
end is when the NEXT sentence is a "face" sentence (i.e. the turn is
ending and real footage is about to show) or when it's the last
sentence in the clip -- in both cases there's nothing after it to
bridge into.

NO MORE LENGTH CAP: previously a long sentence's cutaway was capped at
BROLL_MAX_SEGMENT_SECONDS and the remainder reverted to real footage.
That directly contradicted the actual design goal (show the face
EXACTLY ONCE per turn, nothing else until the next speaker change) --
so there is no cap anymore. If a span is longer than the fetched stock
clip, broll_compositor.py loops that clip to fill it instead of
cutting back to the speaker.
"""

import json
import random
import requests

from config import OLLAMA_URL, OLLAMA_MODEL, BROLL_FALLBACK_QUERIES

_FALLBACK_POOL = BROLL_FALLBACK_QUERIES


def _call_ollama(prompt: str, log) -> str | None:
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=120,
        )
        response.raise_for_status()
        return response.json()["response"]
    except Exception as e:
        log(f"[broll] WARNING: query generation failed ({e})")
        error_response = getattr(e, "response", None)
        if error_response is not None:
            log(f"[broll] Ollama response body: {error_response.text[:500]}")
        return None


def _build_prompt(broll_sentences: list[dict]) -> str:
    listing = "\n".join(f"{i + 1}. {s['text']}" for i, s in enumerate(broll_sentences))
    return f"""Here are numbered sentences from a podcast clip. EVERY one of
these needs a stock footage search query -- this is continuous B-roll
coverage, not optional illustration.

{listing}

For EACH sentence, write a search query of 1-3 plain words naming ONE
concrete, physical, literally photographable thing that connects to
what's being said -- a specific object, place, or simple action. Think
of what a stock footage library tags its clips with: "man walking,"
"laptop screen," "city traffic," "coffee cup."

Never match idioms or figures of speech literally ("raining cats and
dogs" is about heavy rain, not animals).

If a sentence is too abstract, personal, or vague for a real concrete
match, still provide your BEST reasonable attempt at a generic but
plausible query rather than leaving it blank. Do not skip any sentence.

Reply with ONLY a JSON array, one entry per sentence IN ORDER,
covering every single sentence number:
[{{"sentence": 1, "query": "city street"}}, {{"sentence": 2, "query": "laptop typing"}}]"""


def _extract_json_array(raw: str) -> str | None:
    """
    Pulls the JSON array out of a response that may have preamble,
    trailing commentary, and/or ``` fences around it.

    WHY THIS IS NEEDED: the earlier approach only stripped a ```json
    fence from the very START of the string, so any preamble at all
    ("Here is the JSON array with stock footage search queries: [...")
    meant nothing got stripped and json.loads() failed on the first
    character -- silently discarding a full set of perfectly good
    queries and falling back to the generic pool. Local models add
    preamble regularly no matter how firmly the prompt forbids it, so
    the parser has to tolerate it rather than the prompt having to
    prevent it.

    Finding the first '[' and last ']' is deliberately crude but
    robust: it doesn't care what surrounds the array, how the fences
    are placed, or whether there's trailing commentary after it.
    """
    start = raw.find("[")
    end = raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def _parse_response(raw: str, sentence_count: int, log) -> dict[int, str]:
    """Returns {sentence_index (0-based): query}. Missing/unparseable
    entries are simply absent from the dict -- the caller fills gaps
    with the fallback pool."""
    log(f"[broll] raw LLM response: \"{raw[:300]}\"")

    candidate = _extract_json_array(raw)
    if candidate is None:
        log("[broll] WARNING: no JSON array found anywhere in the response")
        return {}

    try:
        parsed = json.loads(candidate)
        if not isinstance(parsed, list):
            raise ValueError("extracted value was not a JSON array")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[broll] WARNING: couldn't parse query response ({e})")
        return {}

    queries = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry["sentence"]) - 1
            query = str(entry["query"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if query and 0 <= idx < sentence_count:
            queries[idx] = " ".join(query.split()[:4])

    log(f"[broll] parsed {len(queries)}/{sentence_count} queries successfully")
    return queries


def compute_coverage_spans(annotated_sentences: list[dict], clip_end: float, log) -> list[dict]:
    """
    `annotated_sentences` is the FULL sentence sequence (face AND
    broll zones together, in order) from speaker_turns.py. Returns one
    entry per "broll"-zone sentence: {"text", "start", "coverage_end",
    "sentence_end"} -- "coverage_end" is what the B-roll segment
    should actually run until (bridged to the next sentence's start
    when possible), "sentence_end" is kept for logging/debugging only.
    """
    spans = []
    for i, sentence in enumerate(annotated_sentences):
        if sentence["zone"] != "broll":
            continue

        next_sentence = annotated_sentences[i + 1] if i + 1 < len(annotated_sentences) else None
        if next_sentence is not None:
            # Bridge all the way to the next sentence's start, whether
            # it's another broll sentence (closes the gap between two
            # cutaways) or a face sentence (closes the gap right up to
            # the moment the real footage returns) -- either way, zero
            # dead air showing the old frame.
            coverage_end = next_sentence["start"]
        else:
            coverage_end = min(sentence["end"], clip_end)

        spans.append({
            "text": sentence["text"],
            "start": sentence["start"],
            "coverage_end": coverage_end,
            "sentence_end": sentence["end"],
        })

    return spans


def assign_broll_queries(annotated_sentences: list[dict], clip_end: float, log) -> list[dict]:
    """
    Full pipeline: compute gap-free coverage spans for every
    "broll"-zone sentence, then ask the LLM for a search query per
    span (falling back to BROLL_FALLBACK_QUERIES when needed, same as
    before). Returns one dict per span with "query" added.
    """
    spans = compute_coverage_spans(annotated_sentences, clip_end, log)
    if not spans:
        return []

    log(f"[broll] asking local LLM for search queries covering {len(spans)} B-roll sentence(s)...")
    raw = _call_ollama(_build_prompt(spans), log)
    queries = _parse_response(raw, len(spans), log) if raw else {}

    result = []
    fallback_used = 0
    for i, span in enumerate(spans):
        query = queries.get(i)
        if not query:
            query = random.choice(_FALLBACK_POOL)
            fallback_used += 1
        result.append({**span, "query": query})

    if fallback_used:
        log(f"[broll] used a generic fallback query for {fallback_used}/{len(spans)} sentence(s)")

    return result