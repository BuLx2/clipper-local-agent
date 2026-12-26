"""
workers/reddit_source.py
----------------------------
Sources short, natively-VERTICAL clips from Reddit, as an alternative to
workers/youtube_search.py's long landscape compilations.

WHY REDDIT AT ALL -- what was actually tested:
  * plain `ytsearch` for short videos     -> 7/7 landscape
  * YouTube's "under 4 minutes" search filter -> 0/5 vertical, and lower
    resolution than the long videos it was meant to improve on
  * TikTok via yt-dlp                     -> blocked ("No working app info")
  * Reddit's JSON API                     -> 403, needs OAuth now
  * Instagram tag extractor               -> fails to extract
  * Reddit's public RSS + yt-dlp          -> 5/6 VERTICAL, worked
Only the last one delivers what this pipeline actually needs, so that's
what this module uses. YouTube Shorts are not reachable by search at
all (they live on a separate surface -- the same reason
channel_scraper.py needs a /shorts tab fallback).

WHAT THIS FIXES BEYOND ORIENTATION: a Reddit clip IS one moment. There
is no hour-long source to download, transcribe, and hunt through for
the good part -- which removes the whole per-source
transcription+segment-picking cost the YouTube path pays, and removes
the letterboxing that comes from cropping 16:9 footage into 9:16.

AND THE TITLES ARE FREE LABELS: a post title ("Tree trimmer's
nightmare") is a human-written description of the exact moment, which
is a better ranking-entry label than anything inferred from a
transcript -- these clips frequently have no speech at all.
"""

import html
import re
import time

import requests
import yt_dlp

from config import (
    REDDIT_SORTS, REDDIT_POSTS_PER_SUBREDDIT, REDDIT_MIN_CLIP_HEIGHT,
    REDDIT_MIN_CLIP_SECONDS, REDDIT_MAX_CLIP_SECONDS, REDDIT_USER_AGENT,
    REDDIT_REQUEST_DELAY_SECONDS, REDDIT_MAX_RETRIES, REDDIT_FALLBACK_SUBREDDITS,
    REDDIT_MIN_RELEVANCE_SCORE, REDDIT_MAX_SEARCH_QUERIES, REDDIT_MAX_CLIPS_PER_SUBREDDIT,
    REDDIT_TITLE_BLOCKLIST, REDDIT_MAX_SUBREDDIT_SEARCHES, ENABLE_CLIP_DEDUPE,
    REDDIT_RESERVED_FALLBACK_SLOTS, TOPIC_FILLER_WORDS,
    ENABLE_SUBREDDIT_BROWSE, REDDIT_MAX_SUBREDDIT_BROWSES,
)

_POST_LINK_RE = re.compile(r'<link href="(https://www\.reddit\.com/r/[^"]+/comments/[^"]+)"')
# Atom <entry> blocks carry the post title AND its link together. The
# title is the whole point of scoring -- a Reddit title is a human
# describing the exact moment, which is far better relevance signal
# than the subreddit it happens to live in.
_ENTRY_RE = re.compile(r"<entry>(.*?)</entry>", re.DOTALL)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL)
_CONTENT_RE = re.compile(r'<content type="html">(.*?)</content>', re.DOTALL)

# A Reddit-hosted video always links v.redd.it from the entry body;
# image posts link i.redd.it/preview.redd.it and self posts link
# neither. Measured on a live search: 1 of 22 results was a video.
# Probing the other 21 is what produced pages of "HTTP Error 403:
# Blocked" -- those posts were never videos, and 403 is simply how a
# failed image-post probe surfaces. Reading this marker costs nothing
# and it is already in the bytes we fetched.
_VIDEO_HOST = "v.redd.it"


def _parse_entries(text: str) -> list[dict]:
    out = []
    for block in _ENTRY_RE.findall(text or ""):
        link = _POST_LINK_RE.search(block)
        title = _TITLE_RE.search(block)
        if not link:
            continue
        raw = (title.group(1) if title else "").strip()
        raw = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"", raw, flags=re.DOTALL).strip()
        content = _CONTENT_RE.search(block)
        body = html.unescape(content.group(1)) if content else ""
        out.append({
            "url": link.group(1),
            "title": raw or "Untitled",
            "has_video": _VIDEO_HOST in body.lower(),
        })
    return out


def search_posts(query: str, log, subreddit: str | None = None) -> list[dict]:
    """Reddit's own SEARCH, targeted at the topic. See
    search_posts_status for why callers usually want that instead."""
    return search_posts_status(query, log, subreddit)[0]


def search_posts_status(query: str, log,
                        subreddit: str | None = None) -> tuple[list[dict], bool]:
    """(entries, request_succeeded).

    The flag matters because callers ration searches. A 429 or a 404 on
    an invented subreddit is NOT "this community has nothing" -- it is
    "we never got to ask" -- and treating the two the same is how a live
    run spent three of its six subreddit slots on rejected requests and
    concluded the topic had no clips. `[]` with ok=True means genuinely
    empty; `[]` with ok=False means try somewhere else and don't count
    it against the budget.
    """
    from urllib.parse import quote
    base = (f"https://www.reddit.com/r/{subreddit}/search.rss"
            if subreddit else "https://www.reddit.com/search.rss")
    restrict = "&restrict_sr=1" if subreddit else ""
    url = f"{base}?q={quote(query)}{restrict}&sort=top&t=year"

    for attempt in range(REDDIT_MAX_RETRIES + 1):
        _throttle()
        try:
            response = requests.get(url, headers={"User-Agent": REDDIT_USER_AGENT}, timeout=25)
        except Exception as e:
            log(f"[reddit] search '{query}' failed ({e})")
            return [], False
        if response.status_code == 429 and attempt < REDDIT_MAX_RETRIES:
            time.sleep(REDDIT_REQUEST_DELAY_SECONDS * (attempt + 2))
            continue
        if not response.ok:
            # Log it. This used to return [] in silence, so a run where
            # half the planned searches were rejected looked identical
            # to one where they came back empty -- and a 429 storm
            # (podcast_scout hits Reddit from another subsystem, and
            # _throttle only coordinates within this module) was
            # invisible in the job log.
            where = f" in r/{subreddit}" if subreddit else " site-wide"
            log(f"[reddit] search '{query}'{where} rejected "
                f"(HTTP {response.status_code}) -- not counted against the budget")
            return [], False
        entries = _parse_entries(response.text)
        videos = sum(1 for e in entries if e["has_video"])
        where = f" in r/{subreddit}" if subreddit else " site-wide"
        log(f"[reddit] search '{query}'{where} -> {len(entries)} post(s), "
            f"{videos} with video")
        return entries, True
    where = f" in r/{subreddit}" if subreddit else " site-wide"
    log(f"[reddit] search '{query}'{where} gave up after "
        f"{REDDIT_MAX_RETRIES + 1} rate-limited attempt(s)")
    return [], False


def _rss_url(subreddit: str, sort: str) -> str:
    # NOT lstrip("r/") -- that strips any leading "r" and "/" CHARACTERS,
    # not the prefix, so "rescuedogs" became "escuedogs" and 404'd. Every
    # lowercase-r subreddit was therefore rejected as "no such
    # subreddit", which is why LLM suggestions never survived validation
    # and the curated fallback list was always used instead.
    sub = subreddit.strip().strip("/")
    if sub.lower().startswith("r/"):
        sub = sub[2:]
    sub = sub.strip("/")
    return f"https://www.reddit.com/r/{sub}/{sort}.rss?t=year"


def core_search_phrase(topic: str) -> str:
    """The topic with ranking-template scaffolding removed.

        "like a boss moments"    -> "like a boss"
        "funniest cats moments"  -> "cats"
        "best fails compilation" -> "fails"

    A topic string arrives shaped for this pipeline's TITLE
    ("Ranking [Adjective] [Noun] Moments"), not for a search box. Words
    like "moments", "funniest" and "top" are how the finished video is
    named; they never appear in the title of the source clip. Searching
    with them attached narrows the match for no gain, which is what
    turned the one correctly-aimed query of a live "like a boss moments"
    run into 1 post / 0 videos.

    Falls back to the untouched topic when stripping would leave
    nothing -- a topic that is ALL filler ("best moments ever") is
    useless either way, and an empty query is worse.
    """
    words = [w for w in re.split(r"\s+", (topic or "").strip()) if w]
    kept = [w for w in words if w.lower().strip(".,!?'\"") not in TOPIC_FILLER_WORDS]
    return " ".join(kept) if kept else (topic or "").strip()


_last_request_at = 0.0


def _throttle() -> None:
    """Reddit rate-limits RSS hard and fast. Without spacing requests,
    a handful of back-to-back fetches start returning 429 -- which an
    earlier version of this module misread as "that subreddit doesn't
    exist", rejecting real communities (r/watchpeoplesurvive among
    them) purely because it had just fetched something else."""
    global _last_request_at
    wait = REDDIT_REQUEST_DELAY_SECONDS - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def _fetch_rss(subreddit: str, sort: str, log) -> tuple[int, str]:
    """(status_code, text). Reddit's JSON endpoints now 403 without
    OAuth; the RSS feed is still public, which is the only reason this
    approach works at all.

    Returns the STATUS rather than None-on-any-failure so callers can
    tell "no such subreddit" (404) apart from "slow down" (429) --
    conflating those two is what made this module reject valid input.
    """
    for attempt in range(REDDIT_MAX_RETRIES + 1):
        _throttle()
        try:
            response = requests.get(
                _rss_url(subreddit, sort),
                headers={"User-Agent": REDDIT_USER_AGENT},
                timeout=25,
            )
        except Exception as e:
            log(f"[reddit] r/{subreddit} ({sort}) fetch failed ({e})")
            return 0, ""

        if response.status_code == 429 and attempt < REDDIT_MAX_RETRIES:
            backoff = REDDIT_REQUEST_DELAY_SECONDS * (attempt + 2)
            log(f"[reddit] rate-limited on r/{subreddit} -- waiting {backoff:.0f}s")
            time.sleep(backoff)
            continue
        return response.status_code, response.text if response.ok else ""
    return 429, ""


def resolve_subreddits(suggested: list[str], log,
                       search_budget: int = REDDIT_MAX_SUBREDDIT_SEARCHES) -> list[str]:
    """Suggestions first, curated fallbacks INTERLEAVED, deduped. NOT validated.

    The interleave is the important part. Ordering was previously "every
    suggestion, then every fallback", which reads as harmless until you
    notice the caller only searches the first `search_budget` of them.
    An LLM asked for six subreddits returns six, `search_budget` is six,
    and the curated list -- the only entries known to actually contain
    vertical video -- never gets searched at all. That is exactly how a
    "like a boss moments" job spent its whole budget on r/LifeHacks and
    r/ExplainLikeImFive and came back with nothing.

    So REDDIT_RESERVED_FALLBACK_SLOTS of the budget are held for the
    curated list. Suggestions still lead, because when a topic is
    specific they are genuinely better than any generic fallback; they
    just cannot crowd the known-good communities out of the window the
    caller will actually look at.

    This used to fetch each suggested subreddit's RSS just to confirm it
    existed, because an LLM asked for community names will invent
    plausible ones. The check was real but the round-trip was redundant:
    SEARCHING inside a subreddit that doesn't exist simply returns
    nothing, so the search that follows already answers the same
    question for the same one request. Paying twice meant every job
    spent its rate-limit budget on validation, hit 429s, could then
    verify nothing, and fell back to the generic list -- so the
    LLM's genuinely better suggestions (r/AnimalRescue for a rescue
    topic) never got used. Callers order these by preference and stop
    once they have enough candidates, so a dud name costs one empty
    search and nothing else.
    """
    def _clean(name: str) -> str:
        # NOT lstrip("r/") -- that strips leading "r" and "/" CHARACTERS
        # rather than the prefix, so "rescuedogs" becomes "escuedogs".
        # See _rss_url for the same trap.
        text = name.strip().strip("/")
        if text.lower().startswith("r/"):
            text = text[2:]
        return text.strip("/")

    ordered: list[str] = []
    seen: set[str] = set()

    def _add(name: str):
        clean = _clean(name)
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            ordered.append(clean)

    budget = max(1, int(search_budget))
    reserved = min(REDDIT_RESERVED_FALLBACK_SLOTS, budget)
    suggestion_slots = max(0, budget - reserved)

    suggestions = list(suggested or [])
    fallbacks = list(REDDIT_FALLBACK_SUBREDDITS)

    for name in suggestions[:suggestion_slots]:
        _add(name)
    # The reserved block lands INSIDE the budget window, which is the
    # whole point -- appending it after every suggestion put it outside.
    for name in fallbacks[:reserved]:
        _add(name)
    # Everything else, still available if the caller searches deeper or
    # if dedupe freed slots above.
    for name in suggestions[suggestion_slots:]:
        _add(name)
    for name in fallbacks[reserved:]:
        _add(name)

    log(f"[reddit] subreddits to try (first {budget} are within the search budget): "
        + ", ".join("r/" + o for o in ordered[:budget])
        + (f" | then: {', '.join('r/' + o for o in ordered[budget:budget + 4])}"
           if len(ordered) > budget else ""))
    return ordered


def browse_posts(subreddit: str, log) -> list[dict]:
    """A subreddit's own top/hot posts, in the same shape search_posts
    returns -- title, url and the has_video marker all included.

    This replaces the older _post_links, which pulled URLs only out of
    the identical bytes and threw the titles away. Titles are what the
    relevance gate scores, and the has_video marker is what saves a
    throttled probe on every image and text post, so discarding them
    made browsing far weaker than it needed to be and helped justify
    treating it as a desperate last resort.
    """
    collected: list[dict] = []
    seen: set[str] = set()
    for sort in REDDIT_SORTS:
        _status, text = _fetch_rss(subreddit, sort, log)
        if not text:
            continue
        for entry in _parse_entries(text):
            if entry["url"] not in seen:
                seen.add(entry["url"])
                collected.append(entry)
        if len(collected) >= REDDIT_POSTS_PER_SUBREDDIT:
            break
    videos = sum(1 for e in collected if e["has_video"])
    log(f"[reddit] browsing r/{subreddit} -> {len(collected)} post(s), {videos} with video")
    return collected[:REDDIT_POSTS_PER_SUBREDDIT]


def find_clips(subreddits: list[str], want: int, log,
               topic: str = "", interpretation: dict | None = None,
               queries: list[str] | None = None) -> list[dict]:
    """
    Up to `want` usable clips as
    [{"url", "title", "width", "height", "seconds", "subreddit", "score"}, ...].

    THREE gates, in cost order -- cheapest rejection first:
      1. SEARCH, not browse. Posts come from Reddit's search for the
         topic's own phrasings rather than a subreddit's front page.
         Browsing was the root cause of "relevant-looking but unrelated"
         clips: r/nextfuckinglevel's top posts are impressive, they just
         aren't the requested subject.
      2. TITLE RELEVANCE. Every candidate title is scored against what
         the topic actually MEANS (topic_meaning_agent), in one batched
         call, before anything is probed. A Reddit title is a human
         describing the moment, so this is strong signal -- and scoring
         first means low scorers never cost a network probe.
      3. FORMAT. Vertical, tall enough, inside the length band -- the
         only checks that need yt-dlp.
    """
    if not subreddits and not queries:
        return []

    # 1. gather candidates by SEARCH
    seen_urls: set[str] = set()
    pool: list[dict] = []
    search_terms = list(queries or [])
    if topic and topic not in search_terms:
        search_terms.insert(0, topic)

    def _collect(entries):
        # Position inside its OWN search result is a popularity signal:
        # every search runs sort=top, so index 0 is the post Reddit
        # ranks highest for that phrasing. It has to be captured HERE
        # because the relevance re-sort further down destroys the
        # ordering -- and "which of these is strongest" is a different
        # question from "which are on-topic". See
        # topfive_pipeline._order_for_countdown.
        for rank, entry in enumerate(entries):
            if entry["url"] in seen_urls:
                continue
            seen_urls.add(entry["url"])
            sub_match = re.search(r"/r/([^/]+)/comments/", entry["url"])
            entry["subreddit"] = sub_match.group(1) if sub_match else "?"
            entry["popularity_rank"] = rank
            pool.append(entry)

    def _videos_found() -> int:
        return sum(1 for e in pool if e.get("has_video"))

    # Enough real video candidates and every further search is just
    # another throttled request for no gain.
    target = want * 3

    # PHASE 1 -- IN-SUBREDDIT. This runs FIRST now.
    #
    # Site-wide search is sorted by relevance across ALL of Reddit, and
    # most of Reddit is text and images: one live search for "people
    # saving animals" returned 22 posts of which exactly ONE was a
    # video. That was already documented here, and site-wide still ran
    # first anyway -- so a "like a boss moments" job burned two of its
    # four query slots on searches returning 22 posts / 0 videos and 22
    # posts / 1 video before touching a single video community. The
    # video-heavy subreddits are where the footage is, so they go first
    # and site-wide is what happens when they come up short.
    # The topic drives the in-subreddit search, with template words
    # stripped -- see core_search_phrase.
    primary = core_search_phrase(search_terms[0] if search_terms else topic)
    if primary and primary != (search_terms[0] if search_terms else topic):
        log(f"[reddit] searching for \"{primary}\" "
            f"(stripped template wording from \"{search_terms[0] if search_terms else topic}\")")
    reachable: list[str] = []
    browsed_subs: set[str] = set()
    if primary:
        searched = 0
        for sub in subreddits:
            if _videos_found() >= target:
                break
            if searched >= REDDIT_MAX_SUBREDDIT_SEARCHES:
                break
            entries, ok = search_posts_status(primary, log, subreddit=sub)
            _collect(entries)
            if not ok:
                # A 429 or a 404 on an invented subreddit means we never
                # got to ask. Charging the budget for it is how three
                # rejected requests convinced a live run that "like a
                # boss" had no clips on Reddit.
                continue
            reachable.append(sub)
            searched += 1
        log(f"[reddit] {searched} subreddit search(es) -> {_videos_found()} post(s) with video")

    # PHASE 2 -- BROWSE the communities themselves.
    #
    # This is the robustness phase, and it is deliberately ahead of
    # site-wide. A targeted search inside r/nextfuckinglevel can return
    # nothing; its top-of-year page cannot. For a GENRE topic the
    # community IS the genre, so its own top posts are on-topic by
    # construction -- and anything that isn't gets rejected by the
    # relevance gate below exactly as a search result would.
    if ENABLE_SUBREDDIT_BROWSE and _videos_found() < target:
        log(f"[reddit] {_videos_found()}/{target} video candidate(s) after targeted "
            f"search -- browsing the communities themselves")
        # Subreddits that just answered a request, so we already know
        # they exist and aren't currently throttling us. Falls back to
        # the ordered list when the search phase reached nobody at all.
        to_browse = reachable or subreddits
        for sub in to_browse:
            if _videos_found() >= target:
                break
            if len(browsed_subs) >= REDDIT_MAX_SUBREDDIT_BROWSES:
                break
            browsed_subs.add(sub)
            _collect(browse_posts(sub, log))

    # PHASE 3 -- SITE-WIDE, last. The alternative phrasings matter most
    # here: a genre's other names ("close call", "near miss") reach
    # footage the literal topic never would. It stays last because most
    # of Reddit is text and images -- one live search returned 22 posts
    # of which exactly one was a video.
    if _videos_found() < target:
        log(f"[reddit] {_videos_found()}/{target} video candidate(s) after browsing "
            f"-- widening to site-wide")
        for term in search_terms[:REDDIT_MAX_SEARCH_QUERIES]:
            if _videos_found() >= target:
                break
            _collect(search_posts(core_search_phrase(term), log))

    if not pool:
        # Last resort: browse everything left, including subreddits the
        # search phase never reached. Phase 2 already browsed the
        # reachable ones, so this only fires when the whole search
        # phase was rejected.
        log("[reddit] nothing found yet -- browsing every community not tried above")
        remaining = [s for s in subreddits if s not in browsed_subs]
        for sub in remaining[:REDDIT_MAX_SUBREDDIT_BROWSES]:
            browsed_subs.add(sub)
            _collect(browse_posts(sub, log))

    if not pool:
        return []

    # 1b. drop posts this pipeline has already shipped. FREE -- one
    # indexed batch lookup, no network, no LLM -- so it runs before
    # relevance scoring costs a call and long before anything is probed
    # or downloaded. This only catches the literal same post coming back
    # from a later search; the same footage reposted under a different
    # URL is caught after download by the perceptual gate in
    # topfive_pipeline. See workers/clip_dedupe.py.
    if ENABLE_CLIP_DEDUPE:
        import database
        already_used = database.clip_urls_already_used([e["url"] for e in pool])
        if already_used:
            pool = [e for e in pool if e["url"] not in already_used]
            log(f"[reddit] dropped {len(already_used)} post(s) already used in a previous video")
        if not pool:
            log("[reddit] every candidate was already used -- widen the queries or the subreddit list")
            return []

    # 2. score titles BEFORE probing anything
    scored = [(entry, 10) for entry in pool]
    if topic and interpretation and any(e.get("title") for e in pool):
        from workers import topic_meaning_agent
        titles = [e.get("title") or "Untitled" for e in pool]
        scores = topic_meaning_agent.score_candidates(topic, interpretation, titles, log)
        scored = sorted(zip(pool, scores), key=lambda pair: pair[1], reverse=True)

    # 3. probe the best scorers only
    found: list[dict] = []
    per_sub_count: dict[str, int] = {}
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        for entry, score in scored:
            if len(found) >= want:
                break
            if score < REDDIT_MIN_RELEVANCE_SCORE:
                log(f"[reddit] rejecting \"{(entry.get('title') or '')[:44]}\" -- relevance {score}/10")
                continue
            # Site-wide search returns link posts to news sites etc.
            # Those are never v.redd.it video and shouldn't cost a probe.
            title_l = (entry.get("title") or "").lower()
            if any(bad in title_l for bad in REDDIT_TITLE_BLOCKLIST):
                continue
            # FREE rejection: the RSS body already told us whether this
            # post has a Reddit-hosted video. Probing an image or text
            # post costs a throttled network round-trip and fails with
            # a 403 that looks alarming but means nothing.
            if not entry.get("has_video", True):
                continue
            sub = entry.get("subreddit", "?")
            # Don't let one community supply the whole list.
            if per_sub_count.get(sub, 0) >= REDDIT_MAX_CLIPS_PER_SUBREDDIT:
                continue
            # Throttle the PROBES too, not just the RSS fetches. Firing
            # ~25 yt-dlp requests back-to-back gets the whole IP a 403
            # from Reddit, which looks like "every post is broken" --
            # observed directly, and the reason relevance scoring runs
            # first so far fewer probes are needed at all.
            _throttle()
            try:
                info = ydl.extract_info(entry["url"], download=False)
            except Exception:
                continue  # text post, deleted, blocked, or unsupported host

            width, height = info.get("width"), info.get("height")
            seconds = info.get("duration")
            if not (width and height and seconds):
                continue
            if height <= width or height < REDDIT_MIN_CLIP_HEIGHT:
                continue
            if not (REDDIT_MIN_CLIP_SECONDS <= seconds <= REDDIT_MAX_CLIP_SECONDS):
                continue

            per_sub_count[sub] = per_sub_count.get(sub, 0) + 1
            found.append({
                "url": entry["url"],
                "title": (entry.get("title") or info.get("title") or "Untitled").strip(),
                "width": int(width), "height": int(height),
                "seconds": float(seconds), "subreddit": sub, "score": score,
                # Survives the relevance re-sort so the countdown can be
                # ordered by strength rather than by topicality.
                "popularity_rank": entry.get("popularity_rank"),
            })
            log(f"[reddit] clip {len(found)}/{want}: {width}x{height} {seconds:.0f}s "
                f"r/{sub} rel={score}/10 -- \"{found[-1]['title'][:44]}\"")

    return found
