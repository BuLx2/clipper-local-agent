"""
workers/topic_meaning_agent.py
----------------------------------
Works out what a TOPIC PHRASE actually means as a category of video,
then judges candidate source videos against that meaning.

WHY THIS EXISTS (the concrete failure it fixes): a topfive job for
"cameraman never dies moments" pulled in "The CameraMan - Animation
Part 1" as a source. Every word of the topic appears in that title, so
keyword matching rates it a perfect hit -- but the phrase is not
literal. It names a genre: near-miss moments where whoever is holding
the camera narrowly avoids being hit and keeps filming. An animation
about a character called The Cameraman shares the words and none of
the meaning.

So this asks the model to EXPLAIN the phrase first (including whether
it's a meme/idiom with a settled meaning in the way people actually
use it), and only then to score candidates against that explanation.
Judging titles directly against the raw topic string reproduces the
keyword-matching failure with extra steps.

Distinct from workers/topic_relevance_agent.py, which pulls keywords
out of an ALREADY-CHOSEN source video's title to bias which moments
inside it get clipped. This one runs earlier and decides which source
videos are worth downloading at all.

FAIL-SOFT, like every other *_agent.py here: no Ollama, bad JSON, or
an unparseable reply degrades to "no opinion" -- callers keep every
candidate, which is exactly the behavior that existed before this
module. A flaky local model must never empty the source list.
"""

import json
import re

import time
import requests

from config import (
    OLLAMA_URL, OLLAMA_MODEL, OLLAMA_MAX_ATTEMPTS, OLLAMA_RETRY_DELAY_SECONDS,
    SCORE_BATCH_SIZE, UNSCORED_SCORE,
)


def _call_ollama(prompt: str) -> str:
    """Retries once on a transient failure.

    WHY: every caller here fails SOFT -- score_candidates returns
    all-10s, i.e. "keep everything" -- so a single hiccup doesn't error
    a job, it silently switches relevance filtering OFF and lets every
    candidate through with a perfect score. That happened on a real
    job (one 500 from Ollama) and the result was a countdown built from
    unrelated posts. A lone 500 or dropped connection should not cost
    the whole filter, so it is worth one more attempt before giving up.
    """
    last_error: Exception | None = None
    for attempt in range(OLLAMA_MAX_ATTEMPTS):
        try:
            response = requests.post(
                OLLAMA_URL,
                json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
                timeout=120,
            )
            response.raise_for_status()
            return response.json()["response"]
        except Exception as e:
            last_error = e
            if attempt < OLLAMA_MAX_ATTEMPTS - 1:
                time.sleep(OLLAMA_RETRY_DELAY_SECONDS)
    raise last_error


def _extract_json(raw: str, opener: str, closer: str) -> str | None:
    start = raw.find(opener)
    end = raw.rfind(closer)
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def interpret_topic(topic: str, log) -> dict:
    """
    Returns {"meaning": str, "shows": list[str], "reject": list[str]}.

    `meaning` is a plain-language description of what a video in this
    category actually contains. `shows` are concrete things such a
    video would show; `reject` are things that merely share the words.
    Returns empty strings/lists if the model can't be reached -- the
    caller treats that as "score nothing, keep everything."
    """
    empty = {"meaning": "", "shows": [], "reject": []}

    prompt = f"""A short-form video channel wants clips for the topic: "{topic}"

That phrase may be a literal description OR an internet
meme/genre whose real meaning differs from the individual words. Work
out how people ACTUALLY use it when they post videos with that label.

For example, "cameraman never dies" is not about a person who cannot
die -- it names clips where whoever is filming narrowly avoids being
hit (a tire flies off a crashing car and just misses them, etc.) and
keeps recording. A cartoon character named "The Cameraman" matches the
words but not the meaning.

Answer for "{topic}":
1. "meaning": 1-2 sentences on what footage a video in this category
   actually contains.
2. "shows": 3-5 concrete things such footage would show.
3. "reject": 3-5 kinds of video that share these WORDS but are not
   this category. Always include retellings that match the subject but
   not the MEDIUM -- animated recaps, narrated "top 10" listicles,
   documentaries, reenactments -- since those match the words and the
   meaning while being unusable as real footage.

Respond with ONLY valid JSON, no other text:
{{"meaning": "...", "shows": ["...", "..."], "reject": ["...", "..."]}}"""

    try:
        log(f"[meaning] working out what \"{topic}\" actually refers to...")
        raw = _call_ollama(prompt)
    except requests.exceptions.ConnectionError:
        log("[meaning] WARNING: couldn't reach Ollama -- skipping relevance filtering")
        return empty
    except Exception as e:
        log(f"[meaning] WARNING: Ollama call failed ({e}) -- skipping relevance filtering")
        return empty

    candidate = _extract_json(raw, "{", "}")
    parsed: dict = {}
    try:
        if candidate is None:
            raise ValueError("no JSON object found")
        parsed = json.loads(candidate)
        meaning = str(parsed.get("meaning") or "").strip()
        if not meaning:
            raise ValueError("no meaning returned")
    except (json.JSONDecodeError, ValueError) as e:
        # The model reliably gets the PROSE right and the JSON syntax
        # wrong -- an unescaped apostrophe or a trailing comma inside
        # the shows/reject arrays kills the whole parse even though the
        # meaning string itself is perfectly good. Salvage that one
        # field rather than throwing the useful part away with the
        # malformed punctuation; shows/reject are optional refinements.
        salvaged = re.search(r'"meaning"\s*:\s*"([^"]{10,})"', raw)
        if not salvaged:
            log(f"[meaning] WARNING: unusable reply ({e}) -- skipping relevance filtering")
            return empty
        meaning = salvaged.group(1).strip()
        log(f"[meaning] reply had malformed JSON ({e}) -- salvaged the meaning field")

    result = {
        "meaning": meaning,
        "shows": [str(s) for s in (parsed.get("shows") or []) if s][:5],
        "reject": [str(s) for s in (parsed.get("reject") or []) if s][:5],
    }
    log(f"[meaning] \"{topic}\" = {meaning}")
    return result


def suggest_search_queries(topic: str, interpretation: dict, log) -> list[str]:
    """
    Extra YouTube search phrases for the SAME genre, worded the way
    other uploaders would title it.

    WHY THIS MATTERS MORE THAN THE FILTER BELOW: videos in a genre are
    routinely titled in vocabulary that shares nothing with the topic
    string -- "cameraman never dies" footage also gets posted as "near
    death captured", "close call compilation", "caught on camera". A
    filter alone can only reject; it can never surface a good source
    the original query never returned. Searching the genre's other
    names is what actually widens the pool.

    Returns [] on any failure -- the caller keeps its own query
    variants, so this can only ever add sources, never remove them.
    """
    if not interpretation.get("meaning"):
        return []

    shows = "; ".join(interpretation.get("shows") or []) or "n/a"
    # The examples and the explicit bad-list are load bearing. Asked only
    # for "alternative names for this genre", the model returns ABSTRACT
    # DESCRIPTIONS of the category -- a live run on "like a boss moments"
    # produced "Expert level achievement", "Mastery in action", "People
    # get it done", "Impressive skills on display". Each is an accurate
    # description and none is a phrase any human has typed into a title,
    # so they matched nothing: 22 posts / 0 videos, then 22 posts / 1
    # video, then 17 candidates rejected at relevance 0/10.
    #
    # These strings get matched LEXICALLY against titles written by
    # ordinary people, so what is needed is their vocabulary -- slang,
    # clichés, the phrase shouted in the comments -- not a summary of
    # the concept.
    prompt = f"""People upload videos of: {interpretation['meaning']}
Examples of what that footage shows: {shows}

Each phrase gets typed into a search box that matches the WORDS IN THE
TITLE of real posts. So I need the words ordinary people actually put in
titles for this footage -- slang, clichés, the thing someone shouts in
the comments. NOT a description of the category.

BAD (abstract descriptions -- these match nothing):
  "expert level achievement", "mastery in action",
  "impressive skills on display", "people get it done"

GOOD (how people really title things):
  "absolute unit", "nailed it", "close call", "caught on camera",
  "instant regret", "what could go wrong", "he did not miss"

Write 4 SHORT phrases (2-5 words each) for THIS footage, worded
differently from "{topic}". Prefer everyday and slang wording over
formal wording. No hashtags, no punctuation.

Respond with ONLY a JSON array of 4 strings, no other text."""

    try:
        raw = _call_ollama(prompt)
    except Exception as e:
        log(f"[meaning] couldn't get extra search phrasings ({e})")
        return []

    candidate = _extract_json(raw, "[", "]")
    try:
        if candidate is None:
            raise ValueError("no JSON array found")
        parsed = json.loads(candidate)
        if not isinstance(parsed, list):
            raise ValueError("not a list")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[meaning] unusable search phrasings ({e})")
        return []

    queries = []
    for value in parsed[:4]:
        text = " ".join(str(value).strip().strip('"').split()[:6])
        if text:
            queries.append(text)
    if queries:
        log(f"[meaning] also searching: {', '.join(queries)}")
    return queries


def suggest_subreddits(topic: str, interpretation: dict, log) -> list[str]:
    """
    Subreddit names likely to carry this genre's footage, most specific
    first.

    These are CANDIDATES, NOT FACTS -- asked for community names, a
    model will happily return plausible-sounding subreddits that do not
    exist, and ones that exist but carry no video. There is no longer a
    validation call (reddit_source.resolve_subreddits' docstring
    explains why paying for one cost more than it saved); instead
    reddit_source reserves part of its search budget for a curated
    known-good list, so a dud suggestion costs one empty search rather
    than the whole job.

    Falls back to [] on any failure -- the caller keeps its own
    known-good defaults, so this can only add reach.
    """
    if not interpretation.get("meaning"):
        return []

    shows = "; ".join(interpretation.get("shows") or []) or "n/a"
    # "Prefer dedicated communities over huge general ones" reads as good
    # advice and produced r/LifeHacks, r/ExplainLikeImFive and
    # r/Overpowered for "like a boss moments" -- a text Q&A sub, an image
    # sub, and one that appears not to exist. The caller only has a
    # handful of throttled searches, so a suggestion that carries no
    # VIDEO is worse than no suggestion at all.
    prompt = f"""People post videos of: {interpretation['meaning']}
Examples of what that footage shows: {shows}

Name 6 real subreddits where that footage gets posted.

HARD REQUIREMENT: the community must be one where people post VIDEO
CLIPS. Text/discussion/advice subs (r/ExplainLikeImFive,
r/AskReddit, r/LifeProTips) and image subs are useless here even when
the subject matches -- there is nothing to download.

If this genre has a community NAMED AFTER IT, include that first --
a topic like "like a boss" or "instant regret" is often literally a
subreddit name, and that is the single best place to look.

Otherwise name a large general video community rather than inventing a
niche one. A made-up name wastes a search and returns nothing.

Names only, no "r/" prefix, no descriptions.

Respond with ONLY a JSON array of 6 strings, no other text."""

    try:
        raw = _call_ollama(prompt)
    except Exception as e:
        log(f"[meaning] couldn't get subreddit suggestions ({e})")
        return []

    candidate = _extract_json(raw, "[", "]")
    try:
        if candidate is None:
            raise ValueError("no JSON array found")
        parsed = json.loads(candidate)
        if not isinstance(parsed, list):
            raise ValueError("not a list")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[meaning] unusable subreddit suggestions ({e})")
        return []

    names = []
    for value in parsed[:6]:
        name = str(value).strip().strip('"')
        # NOT lstrip("r/") -- that strips leading "r" and "/" CHARACTERS
        # rather than the prefix, so "rescuedogs" became "escuedogs" and
        # every lowercase-r suggestion was mangled into a subreddit that
        # doesn't exist, then silently returned nothing when searched.
        # reddit_source._rss_url documents the identical trap; this copy
        # was missed when that one was fixed.
        if name.lower().startswith("r/"):
            name = name[2:]
        name = name.strip("/").split()[0] if name.strip() else ""
        name = re.sub(r"[^A-Za-z0-9_]", "", name)
        if name and name.lower() not in [n.lower() for n in names]:
            names.append(name)
    if names:
        log(f"[meaning] suggested subreddits: {', '.join(names)}")
    return names


def _score_chunk(topic: str, interpretation: dict, titles: list[str], log) -> list[int]:
    """
    One batch of titles, scored 0-10; same length/order as `titles`.
    10 = certainly this category, 0 = shares words only.

    Call score_candidates() instead -- it splits the work into batches
    this size. Several titles go in one call rather than one call each
    so the model judges them relative to each other, but the batch is
    kept small because a long list is what makes it lose count.

    Anything not scored keeps UNSCORED_SCORE rather than 0, so a parsing
    failure can never be read as "reject everything."

    WHY THAT VALUE IS NOT 10. It used to be, on the reasoning that
    unscored means "keep it". But callers do not merely filter on this
    number, they SORT by it and take the best few -- so defaulting to 10
    handed every title the model failed to score the maximum rank, and
    they went to the front of the queue ahead of titles the model had
    actually endorsed. A job for "skateboard fails" opened on a burning
    building and a volcano, both sitting at 10/10.

    UNSCORED_SCORE is the documented "plausibly, can't tell from the
    title alone" value, and it equals REDDIT_MIN_RELEVANCE_SCORE. So
    unscored titles are still kept -- the fail-open property is intact --
    they simply cannot outrank anything the model deliberately scored
    above the threshold.
    """
    keep_all = [UNSCORED_SCORE] * len(titles)
    if not titles or not interpretation.get("meaning"):
        return keep_all

    listing = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    shows = "; ".join(interpretation.get("shows") or []) or "n/a"
    reject = "; ".join(interpretation.get("reject") or []) or "n/a"

    prompt = f"""Topic: "{topic}"
What that actually means: {interpretation['meaning']}
Such footage typically shows: {shows}
NOT this category (shares the words only): {reject}

Rate how likely each video below is to actually contain that footage,
based on its title.

Judge ONLY by whether the FOOTAGE would match. Word overlap with the
topic is not evidence either way, in EITHER direction:
- A title repeating every word of the topic can still be the wrong kind
  of video (wrong medium, wrong sense of a word) -- score it LOW.
- A title sharing NONE of the topic's words can still be exactly this
  footage, described differently -- score it HIGH. Videos in one genre
  are routinely titled in completely different vocabulary.

MEDIUM MATTERS AS MUCH AS SUBJECT. This format needs REAL footage of
the event as it happened -- filmed by a bystander, a dashcam, a
security camera, a phone. Score 0 for anything that only RETELLS or
RECREATES an event, however well it matches the subject:
- animation, cartoons, illustrated recaps
- narrated "top 10 / luckiest / most shocking" recap-channel videos
- documentaries, reenactments, news packages, court-case retellings
A real job accepted "Luckiest Cave Divers Who Escaped Death by a
Miracle" -- a perfect subject match, but an ANIMATED retelling of a
fatal accident, which is neither real footage nor usable content.

Also score 0 for anything centred on real death, fatal accidents or
serious injury -- this is an entertainment format.

10 = certainly this footage, filmed as it happened
5  = plausibly, can't tell from the title alone
0  = wrong subject, OR a retelling/animation rather than real footage

Videos:
{listing}

Respond with one line per video and NOTHING else, each line being the
video's number, a colon, and its score:
1: 10
2: 0
3: 7"""

    try:
        raw = _call_ollama(prompt)
    except Exception as e:
        log(f"[meaning] WARNING: scoring failed ({e}) -- keeping this batch")
        return keep_all

    # INDEX-TAGGED, not a positional array. An 8B model asked for "45
    # integers in the same order" reliably returns 44 or 46 of them, and
    # the old strict length check threw away EVERY score when that
    # happened -- failing open to all-10s, which is how a McDonald's CEO
    # clip ended up in a countdown about saving animals. Tagging each
    # score with its own number means a dropped line costs that one
    # title instead of the whole batch, and nothing can silently
    # misalign.
    scores = list(keep_all)
    seen = set()
    for match in re.finditer(r"^\s*(\d+)\s*[:.)-]\s*(\d+)", raw, re.MULTILINE):
        index = int(match.group(1)) - 1
        if 0 <= index < len(titles) and index not in seen:
            seen.add(index)
            scores[index] = max(0, min(10, int(match.group(2))))

    if not seen:
        log(f"[meaning] WARNING: no parseable scores -- keeping this batch")
    elif len(seen) < len(titles):
        log(f"[meaning] scored {len(seen)}/{len(titles)} in this batch "
            f"-- the {len(titles) - len(seen)} unscored are kept")
    return scores


def score_candidates(topic: str, interpretation: dict, titles: list[str], log) -> list[int]:
    """
    0-10 relevance for each title, same length/order as `titles`.

    Scored in SMALL BATCHES rather than one call. Batching everything
    into a single request was cheaper but asked the model to emit 45
    numbers in exact order, which it routinely got wrong by one -- and
    one miscount discarded every score in the job. Smaller batches keep
    each list short enough to count, and confine any remaining failure
    to its own batch.
    """
    if not titles or not interpretation.get("meaning"):
        return [10] * len(titles)

    out: list[int] = []
    for start in range(0, len(titles), SCORE_BATCH_SIZE):
        chunk = titles[start:start + SCORE_BATCH_SIZE]
        out.extend(_score_chunk(topic, interpretation, chunk, log))
    return out
