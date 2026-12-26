"""
workers/profanity_filter.py
------------------------------
Shared word-level profanity censoring, used by BOTH title_agent.py
(clip titles) and subtitles.py (burned-in captions).

WHY THIS EXISTS AS ITS OWN MODULE: censoring only existed in
title_agent.py originally -- subtitles.py's burned-in .ass captions
went straight from whisper's raw transcript to the video with zero
filtering. This was a real problem, not just a theoretical gap:
YouTube auto-selects a thumbnail frame from partway into a video, and
if that frame lands on a caption line containing profanity, the
uncensored word ends up directly in the thumbnail -- a likely
contributor to at least two videos landing at single-digit views
despite otherwise-normal upload patterns (profane/vulgar thumbnail
text is a real YouTube policy violation that suppresses reach).
Splitting this into a shared module means both call sites always
censor the same words the same way -- no risk of the wordlist or
censoring logic drifting apart between title and captions over time.
"""

import re

try:
    # Optional: config.py can define PROFANITY_FILTER_WORDS to extend
    # or override the built-in list below without touching this file.
    from config import PROFANITY_FILTER_WORDS as _CONFIG_PROFANITY_WORDS
except ImportError:
    _CONFIG_PROFANITY_WORDS = None

# Deliberately small, common-word list -- covers the words most likely
# to show up pulled verbatim from R-rated movie dialogue. Matched as
# whole words (with basic leading/trailing punctuation handled via the
# regex below), not bare substrings, to avoid false-positiving on
# things like "assess" or "class".
_DEFAULT_PROFANITY_WORDS = [
    "fuck", "shit", "bitch", "asshole", "bastard", "cunt", "dick",
    "piss", "cock", "pussy", "slut", "whore", "nigger", "faggot",
]

PROFANITY_WORDS = set(w.lower() for w in (_CONFIG_PROFANITY_WORDS or _DEFAULT_PROFANITY_WORDS))


def censor_word(word: str) -> str:
    """
    Checks the alphabetic core of `word` (stripping leading/trailing
    punctuation) against the profanity list. If it matches, replaces
    the interior letters with asterisks, keeping the first and last
    letter -- "fuck" -> "f**k" -- so text stays readable as censored
    rather than replaced with a generic bleep that loses all context.
    Non-matching words are returned completely unchanged.
    """
    match = re.match(r"^(\W*)([A-Za-z]+)(\W*)$", word)
    if not match:
        return word
    prefix, core, suffix = match.groups()

    if core.lower() not in PROFANITY_WORDS:
        return word

    if len(core) <= 2:
        censored = "*" * len(core)
    else:
        censored = core[0] + "*" * (len(core) - 2) + core[-1]
    return f"{prefix}{censored}{suffix}"


def censor_text(text: str) -> str:
    """Censors every whitespace-separated word in a plain string,
    rejoining with single spaces. Used by subtitles.py, where each
    caption chunk is already a simple space-joined phrase."""
    return " ".join(censor_word(w) for w in text.split())