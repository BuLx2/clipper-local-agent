"""
workers/hashtag_safety.py
----------------------------
Shared hashtag/title safety filtering, used by script_agent.py
(Content Engine) and metadata_agent.py (Movie/Podcast autopublish
metadata) -- anywhere an LLM generates hashtags or titles that get
published unattended.

WHY THIS EXISTS: a real incident on this channel traced a video
("Racist Encounter in Prison #Shorts") getting 6 views against
900-1,600+ on every other same-day, same-pipeline video. The likely
cause: YouTube's automated content classifiers apply stricter
distribution review to content whose metadata surfaces sensitive-topic
keywords (hate crime, discrimination, racism, etc.) -- and hashtags
get read by those classifiers directly, so a hyper-specific,
topic-literal hashtag like #hatecrime or #discrimination is far riskier
than a generic one, even when the underlying video is a neutral
first-person account rather than something promoting the topic.

WHAT THIS DOES vs. DOESN'T FIX: this reduces keyword-trigger risk in
generated metadata -- it does NOT change what topics get selected in
the first place (that's research_agent.py/script_agent.py's topic
CHOICE, a separate, not-yet-addressed concern flagged earlier), and it
can't guarantee avoiding topic-based classification entirely -- a
sensitive-topic video can still get flagged on video content/audio
alone, independent of its metadata. This is a real risk-reduction
measure, not a guarantee.

APPROACH:
1. RISKY_HASHTAG_WORDS -- topic-literal terms that read as
   describing/labeling sensitive content directly (hate crime,
   discrimination, debt distress, self-harm-adjacent finance framing,
   etc.). Hashtags containing these are dropped entirely rather than
   censored (there's no readable "partial censor" for a hashtag the
   way there is for profanity in visible text -- #h*t*cr*me is just
   broken, not safer).
2. GENERIC_FALLBACK_HASHTAGS -- when filtering drops hashtags below a
   usable count, generic high-traffic tags fill the gap, since
   research shows broad discovery tags (#shorts, #storytime) generally
   outperform hyper-specific ones for reach anyway, independent of the
   safety angle.
3. Title cleaning reuses the same risky-word check, plus the
   defensive quote/first-line stripping already proven necessary in
   title_agent.py.
"""

import re

try:
    from config import RISKY_HASHTAG_WORDS as _CONFIG_RISKY_WORDS
except ImportError:
    _CONFIG_RISKY_WORDS = None

try:
    from config import GENERIC_FALLBACK_HASHTAGS as _CONFIG_FALLBACK_TAGS
except ImportError:
    _CONFIG_FALLBACK_TAGS = None

# Topic-literal terms that read as LABELING sensitive content directly
# in metadata, which YouTube's classifiers read independently of the
# actual video. Deliberately narrow and conservative -- this is NOT a
# general content-moderation list (see profanity_filter.py for that);
# it's specifically terms that are fine to discuss in a video but risky
# to stamp as a hashtag label.
_DEFAULT_RISKY_WORDS = [
    "hatecrime", "hate", "racism", "racist", "discrimination", "discriminatory",
    "bigotry", "bigot", "slur", "extremism", "extremist", "terrorism", "terrorist",
    "suicide", "selfharm", "overdose", "graphic", "violence", "violent", "gore",
    "debtrelief", "debtcrisis", "bankruptcy", "foreclosure",
]

RISKY_WORDS = set(w.lower() for w in (_CONFIG_RISKY_WORDS or _DEFAULT_RISKY_WORDS))

# Broad, high-traffic, topic-agnostic tags -- safe fallback fill and
# generally good for discovery regardless of the safety angle.
_DEFAULT_FALLBACK_TAGS = [
    "shorts", "storytime", "truestory", "viral", "fyp", "trending", "podcastclips",
]

FALLBACK_TAGS = _CONFIG_FALLBACK_TAGS or _DEFAULT_FALLBACK_TAGS


def _is_risky(word: str) -> bool:
    """Checks a hashtag/word's alphanumeric core against RISKY_WORDS.
    Case-insensitive, ignores punctuation -- matches the same
    conservative whole-term approach as profanity_filter.py's
    censor_word(), just without the censoring step (a dropped hashtag,
    not a partially-starred one)."""
    core = re.sub(r"[^a-zA-Z0-9]", "", word).lower()
    return core in RISKY_WORDS


def filter_hashtags(hashtags: list[str], target_count: int = 5) -> list[str]:
    """
    Drops any hashtag matching RISKY_WORDS entirely, then tops up with
    FALLBACK_TAGS (skipping duplicates) if filtering left fewer than
    `target_count`. Order of surviving original hashtags is preserved;
    fallback tags are appended only as needed, not prepended over real
    ones -- specific-but-safe tags are still more relevant than purely
    generic ones when available.
    """
    safe = [h for h in hashtags if h and not _is_risky(h)]

    if len(safe) < target_count:
        existing_lower = {h.lower() for h in safe}
        for fallback in FALLBACK_TAGS:
            if len(safe) >= target_count:
                break
            if fallback.lower() not in existing_lower:
                safe.append(fallback)
                existing_lower.add(fallback.lower())

    return safe[:target_count] if len(safe) > target_count else safe


def clean_title(title: str) -> str:
    """
    Defensive title cleanup: strips quote characters (same lesson
    learned in title_agent.py -- an LLM asked for "just the title"
    sometimes wraps it in quotes or adds alternatives), takes only the
    first line if multiple got returned, and drops the title entirely
    back to the caller's own fallback if what's left, after removing
    risky words, is empty or just whitespace.

    Unlike hashtags, we DON'T silently drop risky words mid-title and
    splice the rest back together -- that produces grammatically broken
    titles ("A Encounter" instead of "A Racist Encounter"). Instead,
    if the title contains a risky word, the WHOLE title is flagged
    (returned as None) so the caller can fall back to a safer,
    non-topic-literal version (e.g. re-deriving from the script's
    first sentence, or a generic title) rather than publishing a
    grammatically mangled one.
    """
    if not title:
        return None

    quote_chars = '"\'\u201c\u201d\u2018\u2019'
    first_line = title.strip().splitlines()[0] if title.strip().splitlines() else title.strip()
    cleaned = "".join(ch for ch in first_line if ch not in quote_chars).strip()

    if not cleaned:
        return None

    words = cleaned.split()
    if any(_is_risky(w) for w in words):
        return None

    return cleaned