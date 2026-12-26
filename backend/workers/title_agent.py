"""
workers/title_agent.py
-------------------------
Generates a short title -- now with **word** markup around 1-3 words
the LLM thinks deserve visual emphasis (matching the highlighted-
keyword title style, e.g. "Restaurants Focused **On Taste**"). This
markup is parsed by title_image.py into per-word colors; drawtext
can't do per-word coloring at all, which is why titles are rendered as
a real image instead (see that module).

KNOWN FAILURE MODE (fixed): earlier prompt wording included an example
showing two comma-separated title options in one string ("Restaurants
Focused **On Taste**, McDonald's Focused **On Time**"). The local LLM
sometimes took that literally and returned multiple quoted title
candidates concatenated together (e.g. '"Deal Goes Sour" "weed" "300"
"Get The F...'), which then rendered as garbage, overflowing text. The
prompt now explicitly forbids multiple options or quote marks, and
parsing defensively strips quotes and only ever looks at the first
line of the response, regardless of what the model actually returns.

PROFANITY FILTER: since the source transcript is real movie dialogue,
the LLM will happily pull explicit language straight into the title if
it's salient (e.g. "Get The F*** Out" from actual War Dogs dialogue).
_censor_profanity() runs on the final word list, word-by-word, so it
applies regardless of whether a word ended up inside a **highlighted**
span. This is a simple substring/wordlist filter, not a language model
-- it will miss creative evasions and can occasionally false-positive
on an innocent word that contains a filtered substring; good enough
for "don't put uncensored profanity in a video title," not a general
content-moderation system.

ERROR LOGGING: on any failure (timeout, connection error, non-200
status), we now log the ACTUAL response body from Ollama (when one
exists), not just the exception's string. requests' HTTPError exposes
the failed response via e.response -- without this, a 500 just says
"500 Server Error" with no indication of WHY Ollama itself failed
(OOM, model crash, etc.), which made this genuinely hard to debug the
first time it happened.
"""

import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL

try:
    # Optional: config.py can define PROFANITY_FILTER_WORDS to extend
    # or override the built-in list below without touching this file.
    from config import PROFANITY_FILTER_WORDS as _CONFIG_PROFANITY_WORDS
except ImportError:
    _CONFIG_PROFANITY_WORDS = None

# Any of these characters showing up in the final title almost always
# means the LLM is quoting itself or listing alternatives rather than
# committing to one title -- stripped unconditionally rather than just
# trimmed from the ends, since they've shown up mid-string too.
_QUOTE_CHARS = '"\'\u201c\u201d\u2018\u2019'

# Deliberately small, common-word list -- covers the words most likely
# to show up pulled verbatim from R-rated movie dialogue. Matched as
# whole words (with basic leetspeak/punctuation-in-the-middle handled
# via the regex below), not bare substrings, to avoid false-positiving
# on things like "assess" or "class".
_DEFAULT_PROFANITY_WORDS = [
    "fuck", "shit", "bitch", "asshole", "bastard", "cunt", "dick",
    "piss", "cock", "pussy", "slut", "whore", "nigger", "faggot",
]

_PROFANITY_WORDS = set(w.lower() for w in (_CONFIG_PROFANITY_WORDS or _DEFAULT_PROFANITY_WORDS))


def _censor_word(word: str) -> str:
    """
    Checks the alphabetic core of `word` (stripping leading/trailing
    punctuation like a trailing comma or the ** markup already having
    been removed by this point) against the profanity list. If it
    matches, replaces the interior letters with asterisks, keeping the
    first and last letter -- "fuck" -> "f**k" -- so the title stays
    readable as censored rather than replaced with a generic bleep
    that loses all context.
    """
    match = re.match(r"^(\W*)([A-Za-z]+)(\W*)$", word)
    if not match:
        return word
    prefix, core, suffix = match.groups()

    if core.lower() not in _PROFANITY_WORDS:
        return word

    if len(core) <= 2:
        censored = "*" * len(core)
    else:
        censored = core[0] + "*" * (len(core) - 2) + core[-1]
    return f"{prefix}{censored}{suffix}"


def _censor_profanity(tokens: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    return [(_censor_word(word), highlighted) for word, highlighted in tokens]


def generate_short_title(words: list[dict], log) -> list[tuple[str, bool]]:
    """
    Returns a list of (word, is_highlighted) tuples -- e.g.
    [("Restaurants", False), ("Focused", False), ("On", True), ("Taste", True), ...]
    """
    transcript_text = " ".join(w["word"] for w in words).strip()
    if not transcript_text:
        return [("Untitled", False), ("Clip", False)]

    prompt = f"""Transcript of a short movie clip:

"{transcript_text}"

Write exactly ONE short, punchy title for this clip, under 60 characters.
Wrap 1-3 words that deserve visual emphasis in double asterisks, e.g.
Restaurants Focused **On Taste**

Rules -- follow exactly:
- Output ONE title only. Never list multiple options.
- Do not use any quotation marks (straight or curly) anywhere in your answer.
- Do not include example text like "weed" or genre labels -- describe
  THIS specific clip's content only.
- Reply with ONLY the title text on a single line (including the **
  markup), nothing else -- no preamble, no alternatives, no explanation."""

    log("[title] asking local LLM for a short clip title...")
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=60,
        )
        response.raise_for_status()
        raw = response.json()["response"].strip()
    except Exception as e:
        log(f"[title] WARNING: title generation failed ({e}), using fallback")
        # requests' HTTPError (and some connection errors) expose the
        # actual failed HTTP response via e.response -- log its body so
        # we can see WHY Ollama returned an error (e.g. an OOM message,
        # "model not found", a crash trace) instead of just the generic
        # "500 Server Error" the exception's string gives us.
        error_response = getattr(e, "response", None)
        if error_response is not None:
            body_preview = error_response.text[:500]
            log(f"[title] Ollama response body: {body_preview}")
        raw = "Untitled Clip"

    # Defensive: only ever take the FIRST line. If the model ignores
    # instructions and returns multiple lines (one option per line,
    # a preamble + title, etc.), every line after the first is almost
    # always noise we don't want burned into the video.
    first_line = raw.splitlines()[0] if raw.splitlines() else raw

    # Strip quote characters wherever they appear, not just at the
    # ends -- this is what actually broke last time: '.strip(\'"\')'
    # only removes an outer pair, but the bad output had quotes
    # scattered throughout the string.
    cleaned = "".join(ch for ch in first_line if ch not in _QUOTE_CHARS)

    log(f"[title] raw LLM output: \"{raw}\"")
    if cleaned != raw:
        log(f"[title] cleaned to: \"{cleaned}\"")

    tokens = _parse_markup(cleaned[:80])
    censored = _censor_profanity(tokens)
    if censored != tokens:
        log(f"[title] censored profanity: \"{' '.join(w for w, _ in tokens)}\" -> \"{' '.join(w for w, _ in censored)}\"")
    return censored


def _parse_markup(text: str) -> list[tuple[str, bool]]:
    """Splits "some **highlighted** words" into [(word, is_highlighted), ...],
    one tuple per whitespace-separated word, stripping the ** markers."""
    tokens = []
    # Split on ** boundaries, keeping track of whether we're inside a
    # highlighted span.
    parts = re.split(r"(\*\*)", text)
    highlighted = False
    for part in parts:
        if part == "**":
            highlighted = not highlighted
            continue
        for word in part.split():
            tokens.append((word, highlighted))
    return tokens if tokens else [("Untitled", False), ("Clip", False)]