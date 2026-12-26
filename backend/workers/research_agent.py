"""
workers/research_agent.py
----------------------------
Stage 1 of the content-generation pipeline: turn a niche prompt (e.g.
"gaming lore", "financial markets") into a list of currently-trending
candidate topics to potentially make a video about.

WHY RSS FEEDS, NOT A SEARCH API: Reddit and Google News both expose
free, keyless RSS endpoints for search results -- no signup, no rate
limit tokens, no cost. This matters a lot for a $0/local tool: it means
this entire stage works the moment you run it, with zero account setup,
unlike (for example) the official Reddit API which requires registering
an app and OAuth. The tradeoff is RSS gives you less structured data
(just title + link + summary, no upvote counts or comment activity) --
we don't get a true "popularity" signal, just "this exists and was
recently published," which the LLM stage then has to judge for
newsworthiness/interest from the text alone.
"""

import feedparser
from urllib.parse import quote_plus

from config import RESEARCH_CANDIDATE_COUNT


def fetch_reddit_rss(query: str, log) -> list[dict]:
    """
    Reddit's search RSS feed. No API key needed -- any subreddit or
    sitewide search exposes an .rss endpoint for free. We search
    site-wide (not one subreddit) so this works for ANY niche prompt,
    not just niches that map cleanly onto one specific subreddit.

    Public (not module-private) so workers/topic_relevance_agent.py can
    reuse this same free lookup instead of duplicating it.
    """
    url = f"https://www.reddit.com/search.rss?q={quote_plus(query)}&sort=new"
    log(f"[research] querying Reddit for '{query}'")
    feed = feedparser.parse(url)
    return [
        {"source": "reddit", "title": entry.title, "link": entry.link,
         "summary": getattr(entry, "summary", "")[:300]}
        for entry in feed.entries
    ]


def fetch_google_news_rss(query: str, log) -> list[dict]:
    """
    Google News' search RSS feed -- same "free, keyless" property as
    Reddit's. This covers actual news coverage, which Reddit alone
    tends to lag behind or miss entirely for fast-moving topics.

    Public (not module-private) so workers/topic_relevance_agent.py can
    reuse this same free lookup instead of duplicating it.
    """
    url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
    log(f"[research] querying Google News for '{query}'")
    feed = feedparser.parse(url)
    return [
        {"source": "google_news", "title": entry.title, "link": entry.link,
         "summary": getattr(entry, "summary", "")[:300]}
        for entry in feed.entries
    ]


def gather_trending_topics(niche_prompt: str, log) -> list[dict]:
    """
    Returns up to RESEARCH_CANDIDATE_COUNT candidate topics, deduplicated
    by title, pulled from both sources. This is deliberately "gather
    raw candidates" only -- picking the single BEST one is the LLM's
    job (script_agent.py), not this module's.
    """
    reddit_results = fetch_reddit_rss(niche_prompt, log)
    news_results = fetch_google_news_rss(niche_prompt, log)

    combined = reddit_results + news_results
    seen_titles = set()
    deduped = []
    for item in combined:
        key = item["title"].strip().lower()
        if key not in seen_titles:
            seen_titles.add(key)
            deduped.append(item)

    candidates = deduped[:RESEARCH_CANDIDATE_COUNT]
    log(f"[research] gathered {len(candidates)} candidate topics")
    for c in candidates:
        log(f"[research]   - ({c['source']}) {c['title']}")

    if not candidates:
        log("[research] WARNING: no results found -- try a broader niche prompt")

    return candidates