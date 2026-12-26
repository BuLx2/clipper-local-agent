"""
workers/topic_relevance_agent.py
------------------------------------
Turns a source video's own title (+ description, if present) into a set
of topic keywords for segment_picker.py to bias clip selection toward --
so a 90-minute podcast titled "KSI Leaving The Sidemen" (a hot, heavily
-discussed topic) actually gets clipped around moments discussing THAT,
not just whichever moment happens to be loudest/densest by chance.

WHY THIS EXISTS: segment_picker's density+energy scoring has zero
concept of WHAT is being said, only HOW it's being said (fast/loud). A
video's own title is frequently phrased more dramatically or
differently than how a guest actually talks about it on camera (title
says "KSI Leaving The Sidemen," the guest just says "when KSI left the
group..."), and slang/phrasing for a topic shifts fast on social
platforms. So rather than ONLY keyword-matching the raw title, this
also searches Reddit + Google News (workers/research_agent.py's same
free, keyless RSS lookups -- see that module's docstring for why RSS,
not a paid search API) for how OTHERS are currently talking about the
same topic, and folds those related headlines' own vocabulary in as
extra keyword candidates.

FAIL-SOFT BY DESIGN: every step here (the LLM call, each RSS fetch) is
wrapped so a failure just means "no topic keywords this run" --
segment_picker treats an empty keyword list as "score on density/energy
alone," exactly today's existing behavior. A flaky local Ollama
instance or no network access must never fail a clip job over this.
"""

import re
import requests

from config import OLLAMA_URL, OLLAMA_MODEL, TOPIC_KEYWORD_SEARCH_RESULTS
from workers.research_agent import fetch_reddit_rss, fetch_google_news_rss

# Small, generic stopword list -- just enough to filter out connective
# words when breaking headlines down into individual keywords. Not
# trying to be a complete NLP stopword list, just good enough that
# "the," "a," "for" etc. don't dilute the keyword set.
_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "of", "to", "in", "on", "for",
    "with", "is", "are", "was", "were", "be", "been", "being", "this",
    "that", "these", "those", "it", "its", "as", "at", "by", "from",
    "has", "have", "had", "not", "no", "so", "if", "than", "then",
    "will", "would", "can", "could", "about", "into", "over", "after",
}


def ask_llm_for_key_phrases(title: str, description: str, log) -> list[str]:
    text = title if not description else f"{title}\n\n{description[:500]}"
    prompt = f"""Title and description of a video:

"{text}"

List the 2-4 most SPECIFIC key phrases someone would actually search to
find discussion of this video's real topic -- people's names, events,
"X vs Y" conflicts, etc. Skip generic words like "podcast," "video," or
"interview."

Reply with ONLY the phrases, one per line, nothing else -- no numbering,
no explanation, no quotes."""

    log("[topic] asking local LLM to extract key phrases from the video title...")
    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            timeout=60,
        )
        response.raise_for_status()
        raw = response.json()["response"].strip()
    except Exception as e:
        log(f"[topic] WARNING: key-phrase extraction failed ({e}) -- skipping topic-relevance scoring")
        return []

    phrases = [line.strip(" -*•\"'") for line in raw.splitlines() if line.strip()]
    log(f"[topic] LLM extracted: {phrases}")
    return phrases


def _significant_words(text: str) -> set[str]:
    """Lowercase words of 3+ letters that aren't stopwords -- used to
    pull individual keywords out of both the LLM's own key phrases and
    related Reddit/news headlines. 3+ (not 4+) deliberately keeps short
    but high-value proper nouns/initialisms like "KSI" -- exactly the
    kind of word this module exists to catch, and the stopword list
    already covers the common short connective words (for/are/was/etc)
    that a lower length floor would otherwise let through."""
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {w for w in words if len(w) >= 3 and w not in _STOPWORDS}


def gather_topic_keywords(title: str, description: str, log) -> list[str]:
    """
    Returns a deduplicated, lowercase list of keywords/phrases for
    segment_picker to match clip transcript text against. Combines:
      1. Key phrases the LLM extracted directly from the title/description.
      2. Extra vocabulary pulled from Reddit/Google News headlines
         actually discussing those phrases right now.
    Returns [] (not an error) if title is empty or every step fails --
    callers must treat that as "no topic signal," not a failure.
    """
    if not title:
        return []

    key_phrases = ask_llm_for_key_phrases(title, description or "", log)
    if not key_phrases:
        return []

    # Keep each phrase whole (rewards a clip that happens to say the
    # exact multi-word phrase) AND its individual significant words
    # (covers the far more common case where speech only hits ONE word
    # from a multi-word phrase, e.g. just "Sidemen" without "drama").
    keywords: set[str] = set()
    for phrase in key_phrases:
        if not phrase:
            continue
        keywords.add(phrase.lower())
        keywords |= _significant_words(phrase)

    # Cap at 2 phrases worth of network lookups -- plenty of signal,
    # keeps this stage fast and avoids hammering Reddit/Google News for
    # a single clip job.
    for phrase in key_phrases[:2]:
        try:
            reddit_hits = fetch_reddit_rss(phrase, log)[:TOPIC_KEYWORD_SEARCH_RESULTS]
            news_hits = fetch_google_news_rss(phrase, log)[:TOPIC_KEYWORD_SEARCH_RESULTS]
        except Exception as e:
            log(f"[topic] WARNING: related-topic search failed for \"{phrase}\" ({e})")
            continue
        for hit in reddit_hits + news_hits:
            keywords |= _significant_words(hit["title"])

    keywords_list = sorted(keywords)
    log(f"[topic] final keyword set ({len(keywords_list)}): {keywords_list}")
    return keywords_list
