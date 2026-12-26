"""
tests/test_reddit_sourcing.py
---------------------------------
Regression guards for a live failure: a "like a boss moments" job found
zero clips and errored, and every cause was upstream of the clip
filtering.

WHAT HAPPENED, from the job log:

  suggested subreddits: DontTryThisAtHome, LifeHacks, ExplainLikeImFive,
                        Overpowered, Impressive, CleverGIFS
  subreddits to try:    ...those six..., nextfuckinglevel, PublicFreakout
  search 'People get it done' site-wide      -> 22 post(s), 0 with video
  search 'Expert level achievement' site-wide-> 22 post(s), 1 with video
  search '...' in r/LifeHacks               -> 1 post(s), 0 with video
  search '...' in r/Overpowered             -> 0 post(s), 0 with video
  ...17 candidates rejected at relevance 0/10...
  no usable Reddit clips for this topic

Three distinct bugs, one test class each:

  1. BUDGET STARVATION -- six suggestions filled all six of
     REDDIT_MAX_SUBREDDIT_SEARCHES, so the curated video communities at
     positions 7 and 8 were never searched.
  2. SEARCH ORDER -- site-wide ran first and spent query budget on
     results the module's own docstring already knew were ~1 video in 22.
  3. NAME MANGLING -- lstrip("r/") strips CHARACTERS, not the prefix.
"""

import pytest

from workers import reddit_source, topic_meaning_agent
from config import (
    REDDIT_MAX_SUBREDDIT_SEARCHES,
    REDDIT_RESERVED_FALLBACK_SLOTS,
    REDDIT_FALLBACK_SUBREDDITS,
)

# The exact suggestions from the failing run.
LIVE_FAILURE_SUGGESTIONS = [
    "DontTryThisAtHome", "LifeHacks", "ExplainLikeImFive",
    "Overpowered", "Impressive", "CleverGIFS",
]


def _within_budget(ordered):
    """The slice the caller will actually search."""
    return [s.lower() for s in ordered[:REDDIT_MAX_SUBREDDIT_SEARCHES]]


class _NoProbe:
    """Stands in for yt_dlp.YoutubeDL so no test touches the network.

    find_clips' last gate probes each surviving candidate for
    width/height/duration. Left real, these tests would make live
    requests AND sit through _throttle's 6-second spacing between every
    one of them.
    """
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, *a, **k):
        raise RuntimeError("probing is disabled in tests")


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(reddit_source, "_throttle", lambda: None)
    monkeypatch.setattr(reddit_source.yt_dlp, "YoutubeDL", _NoProbe)
    monkeypatch.setattr(reddit_source, "browse_posts", lambda sub, log: [])
    # The dedupe gate opens the real jobs.db; irrelevant to search order.
    monkeypatch.setattr(reddit_source, "ENABLE_CLIP_DEDUPE", False)
    # Relevance scoring calls a local LLM.
    monkeypatch.setattr(topic_meaning_agent, "score_candidates",
                        lambda topic, interp, titles, log: [10] * len(titles))


# --------------------------------------------------------------------
# 1. Budget starvation
# --------------------------------------------------------------------

def test_curated_subs_are_searched_even_when_the_llm_fills_the_budget():
    """THE regression. Reproduces the live input exactly."""
    ordered = reddit_source.resolve_subreddits(LIVE_FAILURE_SUGGESTIONS, print)
    searched = _within_budget(ordered)

    reserved = min(REDDIT_RESERVED_FALLBACK_SLOTS, REDDIT_MAX_SUBREDDIT_SEARCHES)
    present = [f for f in REDDIT_FALLBACK_SUBREDDITS if f.lower() in searched]
    assert len(present) >= reserved, (
        f"only {len(present)} curated sub(s) inside the {REDDIT_MAX_SUBREDDIT_SEARCHES}-search "
        f"budget: {searched} -- this is the exact starvation that produced zero clips"
    )
    assert "nextfuckinglevel" in searched


def test_llm_suggestions_still_lead():
    """They are genuinely better for a specific topic -- the fix caps
    them, it must not demote them behind the generic list."""
    ordered = reddit_source.resolve_subreddits(LIVE_FAILURE_SUGGESTIONS, print)
    assert ordered[0].lower() == "donttrythisathome"


def test_no_suggestions_falls_back_cleanly():
    ordered = reddit_source.resolve_subreddits([], print)
    assert [s.lower() for s in ordered[:len(REDDIT_FALLBACK_SUBREDDITS)]] == \
           [s.lower() for s in REDDIT_FALLBACK_SUBREDDITS]


def test_nothing_is_dropped_only_reordered():
    ordered = {s.lower() for s in reddit_source.resolve_subreddits(
        LIVE_FAILURE_SUGGESTIONS, print)}
    for name in LIVE_FAILURE_SUGGESTIONS + REDDIT_FALLBACK_SUBREDDITS:
        assert name.lower() in ordered


def test_duplicates_between_suggestions_and_fallbacks_collapse():
    ordered = reddit_source.resolve_subreddits(
        ["nextfuckinglevel", "r/PublicFreakout", "Impressive"], print)
    lowered = [s.lower() for s in ordered]
    assert len(lowered) == len(set(lowered))


def test_a_tiny_budget_still_reserves_something():
    ordered = reddit_source.resolve_subreddits(
        LIVE_FAILURE_SUGGESTIONS, print, search_budget=2)
    searched = [s.lower() for s in ordered[:2]]
    assert any(f.lower() in searched for f in REDDIT_FALLBACK_SUBREDDITS)


# --------------------------------------------------------------------
# 2. Search order
# --------------------------------------------------------------------

def test_subreddit_search_runs_before_site_wide(monkeypatch):
    """Site-wide returns roughly one video per 22 posts. Spending the
    query budget there first is what left nothing for the communities
    that actually hold the footage."""
    calls = []

    def fake_search(query, log, subreddit=None):
        calls.append(subreddit or "__site_wide__")
        return []

    monkeypatch.setattr(reddit_source, "search_posts", fake_search)
    monkeypatch.setattr(reddit_source, "search_posts_status",
                        lambda q, log, subreddit=None: (fake_search(q, log, subreddit), True))

    reddit_source.find_clips(
        ["nextfuckinglevel", "PublicFreakout"], 3, print,
        topic="like a boss moments",
        interpretation={"meaning": "impressive stuff"},
        queries=["absolute unit", "nailed it"],
    )

    assert calls, "no searches ran at all"
    assert calls[0] != "__site_wide__", (
        f"site-wide search ran first: {calls}"
    )


def test_site_wide_is_skipped_entirely_once_enough_videos_are_found(monkeypatch):
    """Every extra search is a throttled request -- 6s apart."""
    calls = []

    def fake_search(query, log, subreddit=None):
        calls.append(subreddit or "__site_wide__")
        return [
            {"url": f"https://www.reddit.com/r/{subreddit or 'x'}/comments/{query}{i}/p/",
             "title": f"clip {i}", "has_video": True}
            for i in range(30)
        ]

    monkeypatch.setattr(reddit_source, "search_posts", fake_search)
    monkeypatch.setattr(reddit_source, "search_posts_status",
                        lambda q, log, subreddit=None: (fake_search(q, log, subreddit), True))

    reddit_source.find_clips(
        ["nextfuckinglevel", "PublicFreakout"], 3, print,
        topic="fails", interpretation=None, queries=["wipeout"],
    )

    assert "__site_wide__" not in calls, (
        f"site-wide ran despite the subreddit search filling the pool: {calls}"
    )


def test_subreddit_searches_respect_the_cap(monkeypatch):
    calls = []
    monkeypatch.setattr(
        reddit_source, "search_posts_status",
        lambda query, log, subreddit=None: (calls.append(subreddit) or [], True))

    reddit_source.find_clips(
        [f"sub{i}" for i in range(20)], 3, print,
        topic="fails", interpretation=None, queries=[],
    )

    in_subreddit = [c for c in calls if c is not None]
    assert len(in_subreddit) <= REDDIT_MAX_SUBREDDIT_SEARCHES


# --------------------------------------------------------------------
# 2a. Robustness: browsing, and failures not eating the budget
# --------------------------------------------------------------------

def _ok(entries):
    return lambda q, log, subreddit=None: (entries, True)


def test_browse_runs_when_targeted_search_finds_nothing(monkeypatch):
    """A search inside r/nextfuckinglevel can return 0 posts. Its
    top-of-year page cannot. For a genre topic the community IS the
    genre, so browsing is the robust path -- and it must run before
    site-wide, not after everything has already failed."""
    browsed, site_wide = [], []

    monkeypatch.setattr(reddit_source, "search_posts_status", _ok([]))
    monkeypatch.setattr(
        reddit_source, "search_posts",
        lambda q, log, subreddit=None: site_wide.append(q) or [])
    monkeypatch.setattr(
        reddit_source, "browse_posts",
        lambda sub, log: browsed.append(sub) or [])

    reddit_source.find_clips(
        ["nextfuckinglevel", "PublicFreakout"], 3, print,
        topic="like a boss moments", interpretation=None, queries=["absolute unit"],
    )

    assert browsed, "the communities were never browsed"
    assert browsed[0] in ("nextfuckinglevel", "PublicFreakout")


def test_browse_is_skipped_when_search_already_delivered(monkeypatch):
    browsed = []
    monkeypatch.setattr(reddit_source, "search_posts_status", _ok([
        {"url": f"https://www.reddit.com/r/x/comments/{i}/p/",
         "title": f"clip {i}", "has_video": True}
        for i in range(40)
    ]))
    monkeypatch.setattr(
        reddit_source, "browse_posts", lambda sub, log: browsed.append(sub) or [])

    reddit_source.find_clips(
        ["nextfuckinglevel"], 3, print,
        topic="fails", interpretation=None, queries=[],
    )
    assert not browsed, "browsed despite the search filling the pool"


def test_a_rejected_search_does_not_consume_a_subreddit_slot(monkeypatch):
    """Three of six slots went to HTTP 429/404 in the live run --
    including both good video subs. A rejected request means 'we never
    got to ask', not 'this community is empty'."""
    asked = []

    def flaky(query, log, subreddit=None):
        asked.append(subreddit)
        # Everything before the curated subs is rate-limited.
        if subreddit not in REDDIT_FALLBACK_SUBREDDITS:
            return [], False
        return [], True

    monkeypatch.setattr(reddit_source, "search_posts_status", flaky)

    subs = [f"bogus{i}" for i in range(REDDIT_MAX_SUBREDDIT_SEARCHES)] + \
           list(REDDIT_FALLBACK_SUBREDDITS)
    reddit_source.find_clips(
        subs, 3, print, topic="fails", interpretation=None, queries=[])

    assert any(s in REDDIT_FALLBACK_SUBREDDITS for s in asked), (
        f"budget was spent entirely on rejected requests: {asked}"
    )


def test_browse_prefers_subreddits_that_actually_answered(monkeypatch):
    """Communities that just answered a request are browsed first --
    a sub that 404'd is a worse bet. It may still be tried by the
    last-resort pass, but never before a known-reachable one, and never
    twice: each browse is another throttled request."""
    browsed = []

    def flaky(query, log, subreddit=None):
        return ([], subreddit == "PublicFreakout")

    monkeypatch.setattr(reddit_source, "search_posts_status", flaky)
    monkeypatch.setattr(
        reddit_source, "browse_posts", lambda sub, log: browsed.append(sub) or [])

    reddit_source.find_clips(
        ["AwesomeVideos", "PublicFreakout"], 3, print,
        topic="fails", interpretation=None, queries=[])

    assert browsed[0] == "PublicFreakout", f"unreachable sub browsed first: {browsed}"
    assert len(browsed) == len(set(browsed)), f"a community was browsed twice: {browsed}"


# --------------------------------------------------------------------
# 2b. Template wording leaking into the query
# --------------------------------------------------------------------

@pytest.mark.parametrize("topic,expected", [
    ("like a boss moments", "like a boss"),      # the live failure
    ("funniest cats moments", "cats"),
    ("best fails compilation", "fails"),         # "fails" is real title wording, kept
    ("craziest parkour clips", "parkour"),
    ("top 10 skateboard wins", "10 skateboard wins"),
])
def test_template_words_are_stripped_before_searching(topic, expected):
    assert reddit_source.core_search_phrase(topic) == expected


@pytest.mark.parametrize("topic", ["best moments ever", "top compilation", ""])
def test_an_all_filler_topic_falls_back_to_itself(topic):
    """Stripping to nothing would search for the empty string."""
    assert reddit_source.core_search_phrase(topic) == topic.strip()


def test_the_stripped_phrase_is_what_actually_gets_searched(monkeypatch):
    """The regression: 'like a boss moments' went to Reddit verbatim and
    returned 1 post / 0 videos from the one subreddit it reached."""
    queries = []
    monkeypatch.setattr(
        reddit_source, "search_posts_status",
        lambda query, log, subreddit=None: (queries.append(query) or [], True))

    reddit_source.find_clips(
        ["nextfuckinglevel"], 3, print,
        topic="like a boss moments", interpretation=None, queries=[],
    )

    assert queries, "nothing was searched"
    assert "moments" not in queries[0], f"template wording survived: {queries[0]!r}"
    assert queries[0] == "like a boss"


# --------------------------------------------------------------------
# 3. Name mangling
# --------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("rescuedogs", "rescuedogs"),      # the bug: lstrip("r/") -> "escuedogs"
    ("r/rescuedogs", "rescuedogs"),
    ("roastme", "roastme"),
    ("/r/PublicFreakout/", "PublicFreakout"),
    ("nextfuckinglevel", "nextfuckinglevel"),
])
def test_subreddit_names_survive_cleaning(raw, expected):
    ordered = reddit_source.resolve_subreddits([raw], print)
    assert ordered[0] == expected


@pytest.mark.parametrize("raw,expected", [
    ("rescuedogs", "rescuedogs"),
    ("r/rescuedogs", "rescuedogs"),
    ("roastme", "roastme"),
])
def test_llm_subreddit_names_survive_parsing(raw, expected, monkeypatch):
    """Same trap, second copy -- topic_meaning_agent had its own
    lstrip("r/") that was missed when reddit_source's was fixed."""
    monkeypatch.setattr(topic_meaning_agent, "_call_ollama",
                        lambda prompt: f'["{raw}"]')
    names = topic_meaning_agent.suggest_subreddits(
        "anything", {"meaning": "stuff", "shows": []}, print)
    assert names == [expected]


# --------------------------------------------------------------------
# 4. Prompt guards
# --------------------------------------------------------------------

def test_query_prompt_teaches_lexical_not_abstract(monkeypatch):
    """The live failure was four abstract descriptions. The prompt must
    show the model what that mistake looks like."""
    seen = {}
    monkeypatch.setattr(topic_meaning_agent, "_call_ollama",
                        lambda prompt: seen.setdefault("p", prompt) and "[]")
    topic_meaning_agent.suggest_search_queries(
        "like a boss moments", {"meaning": "impressive stuff", "shows": []}, print)

    prompt = seen["p"].lower()
    assert "bad" in prompt and "good" in prompt
    assert "expert level achievement" in prompt, "the real failure isn't shown as a counter-example"
    assert "title" in prompt


def test_subreddit_prompt_requires_video_communities(monkeypatch):
    seen = {}
    monkeypatch.setattr(topic_meaning_agent, "_call_ollama",
                        lambda prompt: seen.setdefault("p", prompt) and "[]")
    topic_meaning_agent.suggest_subreddits(
        "like a boss moments", {"meaning": "impressive stuff", "shows": []}, print)

    prompt = seen["p"].lower()
    assert "video" in prompt
    assert "explainlikeimfive" in prompt, "the text-sub failure isn't ruled out explicitly"
