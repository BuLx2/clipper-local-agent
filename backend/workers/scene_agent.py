"""
workers/scene_agent.py
-------------------------
Final judgment call for "did the scene actually conclude here" --
given a shortlist of candidate boundary timestamps (already narrowed
down by scene_detector.py's cheap pause/shot-cut signals), asks the
local LLM which one is the most natural place to end the clip, using
the actual transcript text leading up to each candidate as context.

WHY AN LLM HERE AND NOT JUST "pick the strongest signal": a pause or a
shot cut is a mechanical signal -- it doesn't know whether the
dialogue/story beat that was happening actually RESOLVED at that
point, versus a mid-sentence edit or a reaction shot in the middle of
an ongoing exchange. The LLM is given real transcript content and
asked to reason about narrative completion, which the raw signals
can't do alone.

DEFENSIVE PARSING: mirrors title_agent.py's lessons learned the hard
way -- constrain the prompt to a single-letter answer, defensively
parse the FIRST valid option letter found anywhere in the response (in
case the model adds preamble despite instructions), log Ollama's raw
error body on failure (same as title_agent.py), and always fall back
to a safe default (the latest/furthest candidate) rather than raising,
so a flaky LLM response degrades gracefully instead of crashing the
render.
"""

import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL


def choose_scene_boundary(words: list[dict], clip_start: float,
                           candidates: list[dict], log) -> dict:
    """
    `candidates`: [{"time": 47.3, "confidence": "strong"|"weak"}, ...],
    sorted ascending by time. "strong" = a speech pause AND a visual
    cut agreed (within SCENE_BOUNDARY_MATCH_TOLERANCE of each other);
    "weak" = only one signal fired.

    Returns one candidate dict, unchanged, from the input list -- never
    invents a new timestamp, never returns None.
    """
    if len(candidates) == 1:
        # Nothing to actually judge between -- skip the LLM call
        # entirely rather than spend a request on a forced choice.
        return candidates[0]

    letters = [chr(ord("A") + i) for i in range(len(candidates))]
    option_lines = []
    for letter, cand in zip(letters, candidates):
        snippet_words = [w["word"] for w in words if clip_start <= w["start"] < cand["time"]]
        snippet = " ".join(snippet_words[-25:])  # last ~25 words leading up to this point
        option_lines.append(
            f'{letter}) ends at +{cand["time"] - clip_start:.0f}s '
            f'({cand["confidence"]} signal) -- clip would end right after: "...{snippet}"'
        )

    prompt = f"""You're picking where a movie clip should END so it stops at a natural
scene/beat conclusion, not mid-sentence or mid-action.

Here are the candidate ending points, each with the dialogue leading up to it:

{chr(10).join(option_lines)}

Which option is the best place to end the clip -- where the scene has
genuinely concluded (a beat finishes, a line lands, an exchange
resolves)? Reply with ONLY the single letter of your choice, nothing
else -- no explanation, no punctuation, just one letter."""

    log(f"[scene] asking local LLM to judge best scene boundary among {len(candidates)} candidates...")
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=60,
        )
        response.raise_for_status()
        raw = response.json()["response"].strip()
    except Exception as e:
        log(f"[scene] WARNING: scene boundary judgment failed ({e}), using latest candidate")
        error_response = getattr(e, "response", None)
        if error_response is not None:
            log(f"[scene] Ollama response body: {error_response.text[:500]}")
        return candidates[-1]

    log(f"[scene] raw LLM output: \"{raw}\"")

    # Defensive: find the FIRST character in the response that's a
    # valid option letter -- handles the model adding preamble
    # ("I choose B" -> finds "B") despite being told not to.
    match = re.search(r"[A-Z]", raw.upper())
    if match and match.group(0) in letters:
        chosen = candidates[letters.index(match.group(0))]
        log(f"[scene] chose option {match.group(0)} -- ends at +{chosen['time'] - clip_start:.0f}s")
        return chosen

    log("[scene] couldn't parse a valid letter from LLM response -- using latest candidate")
    return candidates[-1]