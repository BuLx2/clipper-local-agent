"""
workers/llm_segment_scorer.py
--------------------------------
LLM-based alternative to segment_picker.py's density/energy heuristic --
scores each candidate window's actual CONTENT via a local Ollama call
instead of how fast/loud it's spoken. Opt-in per niche
(niches/*.py's scoring_mode == "llm"); the "default" niche never imports
or calls into this module.

BATCHED, NOT ONE CALL PER CANDIDATE: segment_picker's growing-window scan
can produce dozens to a couple hundred raw candidates for a long video --
one Ollama call each would be minutes of pure LLM latency on top of
everything else. Candidates are grouped into batches of _BATCH_SIZE and
scored with ONE call per batch, asking for a JSON array of results -- the
same "ask for N structured items in one call" shape already used by
workers/countdown_agent.py for narration lines.

FALLBACK: if the FIRST batch call can't even reach Ollama (ConnectionError),
the whole LLM path is abandoned immediately and every remaining candidate
falls back to a plain density+energy score -- same "unreachable -> safe
default, log a warning" contract as workers/music_vibe_agent.py's
classify_vibe(). If Ollama IS reachable but one batch's response doesn't
parse, only THAT batch's candidates fall back (cheap, since Ollama's
already up) rather than discarding the whole run over one bad response.
"""

import json
import requests

from config import OLLAMA_URL, OLLAMA_MODEL

_BATCH_SIZE = 8


def _call_ollama(prompt: str) -> str:
    response = requests.post(
        OLLAMA_URL,
        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
        timeout=120,
    )
    response.raise_for_status()
    return response.json()["response"]


def _extract_json_array(raw: str) -> str | None:
    start = raw.find("[")
    end = raw.rfind("]")
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def _window_text(words: list[dict], start: float, end: float,
                  diarized_words: list[dict] | None) -> str:
    """Plain window text, or speaker-tagged lines when diarized_words is
    given (each word dict there carries a "speaker" key -- see
    workers/speaker_turns.py's attach_speaker_labels_to_words())."""
    source = diarized_words if diarized_words is not None else words
    in_range = [w for w in source if w["start"] >= start and w["end"] <= end]
    if not in_range:
        return "(no speech in this window)"

    if diarized_words is None:
        return " ".join(w["word"] for w in in_range)

    # Merge consecutive same-speaker words into one tagged line -- same
    # "collapse adjacent same-speaker stretches" idea as
    # speaker_turns.merge_into_turns(), applied to words instead of raw
    # diarization segments, so the prompt reads as dialogue lines rather
    # than one [SPEAKER] tag per word.
    lines = []
    current_speaker = None
    current_words: list[str] = []
    for w in in_range:
        speaker = w.get("speaker") or "UNKNOWN"
        if speaker != current_speaker:
            if current_words:
                lines.append(f"[{current_speaker}] " + " ".join(current_words))
            current_speaker = speaker
            current_words = [w["word"]]
        else:
            current_words.append(w["word"])
    if current_words:
        lines.append(f"[{current_speaker}] " + " ".join(current_words))
    return "\n".join(lines)


def _build_prompt(batch: list[dict], words: list[dict], prompt_template: str,
                   diarization_instruction: str | None,
                   diarized_words: list[dict] | None) -> str:
    criteria = prompt_template.format(
        diarization_instruction=diarization_instruction if diarized_words else ""
    )

    windows_listing = "\n\n".join(
        f"--- WINDOW {i} ---\n{_window_text(words, c['start'], c['end'], diarized_words)}"
        for i, c in enumerate(batch)
    )

    return f"""{criteria}

{windows_listing}

Respond with ONLY a valid JSON array, no other text, exactly {len(batch)} entries,
one per window IN ORDER:
[{{"window": 0, "score": 7, "topic_slug": "3-5 word topic label"}}, ...]
"score" is 0-10. "topic_slug" is a short (3-5 word) label for what this
window is actually about, lowercase, no punctuation other than spaces."""


def _heuristic_fallback_score(candidate: dict) -> float:
    """Same two signals segment_picker.py's own heuristic scorer blends,
    kept local here so a partial/total LLM failure degrades to a real,
    still-meaningful score instead of a flat 0 -- the candidate stays in
    the running, it just loses its LLM-content bonus for this batch."""
    return candidate.get("density_score", 0.0) + candidate.get("energy_score", 0.0)


def score_candidates(candidates: list[dict], words: list[dict], niche_config: dict,
                      diarized_words: list[dict] | None, log) -> list[dict]:
    """
    Returns a NEW list of candidate dicts (same shape as segment_picker.py's
    raw_candidates), each with "score" (0-10 scale -- segment_picker.py
    normalizes this the same way it normalizes density/energy) and
    "topic_slug" (None if the LLM call failed for that candidate's batch).

    `diarized_words` is None when diarization wasn't run/available for this
    job -- windows are scored on plain text and the niche's
    diarization_instruction is omitted from the prompt rather than asking
    the LLM to reason about speakers it has no data for.
    """
    prompt_template = niche_config["scoring_prompt_template"]
    diarization_instruction = niche_config.get("diarization_instruction")

    scored: list[dict] = []
    batches = [candidates[i:i + _BATCH_SIZE] for i in range(0, len(candidates), _BATCH_SIZE)]
    log(f"[llm-score] scoring {len(candidates)} candidate window(s) in {len(batches)} batch(es)...")

    llm_available = True
    for batch_num, batch in enumerate(batches):
        if not llm_available:
            scored.extend({**c, "score": _heuristic_fallback_score(c), "topic_slug": None} for c in batch)
            continue

        prompt = _build_prompt(batch, words, prompt_template, diarization_instruction, diarized_words)
        try:
            raw = _call_ollama(prompt)
        except requests.exceptions.ConnectionError:
            log("[llm-score] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- "
                "falling back to heuristic scoring for every remaining candidate")
            llm_available = False
            scored.extend({**c, "score": _heuristic_fallback_score(c), "topic_slug": None} for c in batch)
            continue
        except Exception as e:
            log(f"[llm-score] WARNING: Ollama call failed for batch {batch_num} ({e}) -- "
                "falling back to heuristic scoring for this batch")
            scored.extend({**c, "score": _heuristic_fallback_score(c), "topic_slug": None} for c in batch)
            continue

        array_text = _extract_json_array(raw)
        try:
            if array_text is None:
                raise ValueError("no JSON array found in response")
            parsed = json.loads(array_text)
            if not isinstance(parsed, list) or len(parsed) != len(batch):
                got = len(parsed) if isinstance(parsed, list) else type(parsed).__name__
                raise ValueError(f"expected exactly {len(batch)} entries, got {got}")
        except (json.JSONDecodeError, ValueError) as e:
            log(f"[llm-score] WARNING: batch {batch_num} didn't return usable JSON ({e}) -- "
                "falling back to heuristic scoring for this batch")
            scored.extend({**c, "score": _heuristic_fallback_score(c), "topic_slug": None} for c in batch)
            continue

        for c, entry in zip(batch, parsed):
            try:
                score = max(0.0, min(10.0, float(entry.get("score", 0))))
            except (TypeError, ValueError, AttributeError):
                score = _heuristic_fallback_score(c)
            topic_slug = entry.get("topic_slug") if isinstance(entry, dict) else None
            scored.append({**c, "score": score, "topic_slug": str(topic_slug) if topic_slug else None})

    log(f"[llm-score] scored {len(scored)} window(s)")
    return scored
