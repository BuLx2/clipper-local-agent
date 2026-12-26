"""
workers/clip_scout.py
---------------------
Find which CLIP to go get, by reading what an audience already said.

WHY THIS EXISTS. Every proxy for "is this clip good" that got measured
on this channel is weak. Opening motion separates some winners from some
flops. Visual variety separates them better but on five data points.
Saturation separated nothing. Meanwhile the upload that produced the
channel's best swipe-away rate (16.5%, against a previous best of 24.6%)
was sourced a completely different way: find a ranking short on the
topic that ALREADY went viral, read its comments to see which clip
people actually reacted to, and go source that clip.

Comments are not a proxy. They are people telling you, unprompted,
which moment landed. That is the signal this module extracts.

WHAT IT DOES NOT DO. It does not download, re-encode, or strip anything
from anyone's video. It reads public titles, view counts and comments
and hands back a shortlist plus the reference URLs. Finding the clip and
sourcing it from its ORIGINAL uploader stays a human step, deliberately.

DATA SOURCE is yt-dlp for the same reasons as competitor_scout.py: no
API key, no quota, already a dependency.
"""

import json
import re
import shutil
import subprocess
import time
from collections import Counter
from pathlib import Path

from config import (
    CLIP_SCOUT_SEARCH_RESULTS,
    CLIP_SCOUT_VIDEOS_TO_MINE,
    CLIP_SCOUT_MAX_COMMENTS,
    CLIP_SCOUT_MIN_VIEWS,
    CONTENT_DATA_DIR,
)

_CACHE_DIR = Path(CONTENT_DATA_DIR) / "clip_scout"

# Shorts are up to 3 minutes. Anything longer is a compilation or a
# broadcast clip and its comments are about a different kind of video.
_MAX_SHORT_SECONDS = 185


def _ytdlp() -> str:
    found = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if found:
        return found
    local = Path(__file__).resolve().parents[1] / "venv" / "Scripts" / "yt-dlp.exe"
    if local.exists():
        return str(local)
    raise RuntimeError("yt-dlp not found -- it is required to scout clips")


def _run(args: list[str], log, timeout: int = 300):
    try:
        proc = subprocess.run([_ytdlp()] + args, capture_output=True, timeout=timeout)
    except Exception as e:
        log(f"[scout] yt-dlp failed to run -- {e}")
        return None
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip()[-200:]
        log(f"[scout] yt-dlp exit {proc.returncode} -- {tail}")
        return None
    try:
        return json.loads(proc.stdout.decode("utf-8", "replace"))
    except Exception as e:
        log(f"[scout] unreadable yt-dlp output -- {e}")
        return None


# --------------------------------------------------------------------
# Search
# --------------------------------------------------------------------

# A search for "ranking best diving moments" returns the Olympics
# channel's own uploads before it returns anything in this format. These
# are the words the format actually uses in its titles, and a hit needs
# at least one -- otherwise the comments being mined belong to a video
# built on completely different rules.
_FORMAT_HINTS = (
    "ranking", "ranked", "top 5", "top five", "top 10",
    "moments", "fails", "wins", "reactions",
)


def _looks_like_the_format(title: str) -> bool:
    lowered = title.lower()
    return any(hint in lowered for hint in _FORMAT_HINTS)


def search_shorts(topic: str, log, limit: int | None = None) -> list[dict]:
    """Ranking-format Shorts about `topic`, most-viewed first.

    PLAIN ytsearch, NOT the &sp= Shorts filter. The filtered results URL
    was tried first and yt-dlp returns exactly ONE entry from it -- a
    133-second long-form video at that -- so the filter either no longer
    parses or no longer means what it did. ytsearch returns a full page
    with view counts and durations in one request, and the duration
    filter below does the job the URL parameter was supposed to.
    """
    limit = int(limit or CLIP_SCOUT_SEARCH_RESULTS)

    # SEVERAL QUERIES, NOT ONE. A single "ranking best X moments" search
    # on "diving" returned 20 results of which ONE survived filtering --
    # the topic's search space was owned by Olympic broadcast uploads.
    # Each variant is one cheap flat request and they overlap heavily,
    # so the marginal cost is small and the marginal coverage is not.
    queries = [
        f"ranking best {topic} moments",
        f"ranking funniest {topic} moments",
        f"top 5 {topic} fails",
        f"{topic} fails ranked",
    ]

    entries = []
    seen_ids = set()
    for query in queries:
        data = _run(["-J", "--flat-playlist", "--no-warnings",
                     f"ytsearch{limit}:{query}"], log)
        if data is None:
            continue
        for entry in (data.get("entries") or []):
            vid = entry.get("id")
            if vid and vid not in seen_ids:
                seen_ids.add(vid)
                entries.append(entry)

    if not entries:
        return []

    dropped = {"format": 0, "long": 0, "views": 0}
    out = []
    for entry in entries:
        title = (entry.get("title") or "").strip()
        if not title or not entry.get("id"):
            continue
        if not _looks_like_the_format(title):
            dropped["format"] += 1
            continue
        # duration is absent on some search payloads. Absent means
        # UNKNOWN, so keep it -- dropping every entry whose length yt-dlp
        # declined to report would silently empty the list, which is
        # exactly how the first version of this returned zero results.
        duration = entry.get("duration")
        if duration is not None and duration > _MAX_SHORT_SECONDS:
            dropped["long"] += 1
            continue
        views = int(entry.get("view_count") or 0)
        if views < CLIP_SCOUT_MIN_VIEWS:
            dropped["views"] += 1
            continue
        out.append({
            "video_id": entry["id"],
            "title": title,
            "views": views,
            "duration": duration,
            "channel": entry.get("channel") or entry.get("uploader") or "",
            "url": f"https://www.youtube.com/shorts/{entry['id']}",
        })

    out.sort(key=lambda v: v["views"], reverse=True)
    log(f"[scout] {len(queries)} queries -> {len(entries)} unique result(s) -> "
        f"{len(out)} usable (dropped {dropped['format']} wrong-format, "
        f"{dropped['long']} too long, {dropped['views']} under "
        f"{CLIP_SCOUT_MIN_VIEWS:,} views)")
    return out


# --------------------------------------------------------------------
# Comments -> which rank people are talking about
# --------------------------------------------------------------------

# "number 1" and "the last one" both point at rank 1 in a countdown --
# but "the first one" means the clip that PLAYED first, which in a
# countdown is the WORST rank. Getting that backwards would send you
# after exactly the wrong clip, so playback-position phrases are kept
# separate from rank numbers and resolved by the caller.
_RANK_WORDS = {
    "one": 1, "1": 1, "two": 2, "2": 2, "three": 3, "3": 3,
    "four": 4, "4": 4, "five": 5, "5": 5, "six": 6, "6": 6,
    "first": 1, "second": 2, "third": 3,
    "fourth": 4, "fifth": 5, "sixth": 6,
}

_NUMBERED = re.compile(
    r"(?:number|no\.?|#|rank)\s*(one|two|three|four|five|six|[1-6])\b", re.I)
_ORDINAL = re.compile(
    r"\b(second|third|fourth|fifth|sixth)\s+(?:one|clip)\b", re.I)
_LAST = re.compile(r"\b(?:the\s+)?last\s+(?:one|clip)\b", re.I)
_FIRST = re.compile(r"\b(?:the\s+)?first\s+(?:one|clip)\b", re.I)


def rank_mentions(comments: list[dict]) -> dict:
    """Which ranks the audience actually talked about, and what they said.

    WEIGHTED BY LIKES, not counted. One comment with 400 likes is a
    stronger signal than four with none -- the likes are other viewers
    agreeing that this is the moment worth mentioning. +1 so a
    zero-like comment still carries something.
    """
    weights: Counter = Counter()
    quotes: dict[int, list[tuple[int, str]]] = {}
    position: dict[str, list[tuple[int, str]]] = {"first_played": [], "last_played": []}

    for comment in comments:
        text = str(comment.get("text") or "")
        likes = int(comment.get("like_count") or 0)
        weight = likes + 1

        found = set()
        for match in _NUMBERED.finditer(text):
            found.add(_RANK_WORDS[match.group(1).lower()])
        for match in _ORDINAL.finditer(text):
            found.add(_RANK_WORDS[match.group(1).lower()])
        for rank in found:
            weights[rank] += weight
            quotes.setdefault(rank, []).append((likes, text))

        if _LAST.search(text):
            position["last_played"].append((likes, text))
        if _FIRST.search(text):
            position["first_played"].append((likes, text))

    for rank in quotes:
        quotes[rank].sort(reverse=True)

    return {
        "weights": dict(weights),
        "quotes": {r: [t for _, t in q[:3]] for r, q in quotes.items()},
        "first_played": [t for _, t in sorted(position["first_played"], reverse=True)[:3]],
        "last_played": [t for _, t in sorted(position["last_played"], reverse=True)[:3]],
        "first_played_weight": sum(l + 1 for l, _ in position["first_played"]),
        "last_played_weight": sum(l + 1 for l, _ in position["last_played"]),
    }


def fetch_comments(video_id: str, log, limit: int | None = None) -> list[dict]:
    """Top comments for one video, or [] -- comments can be disabled."""
    limit = int(limit or CLIP_SCOUT_MAX_COMMENTS)
    data = _run(
        ["-J", "--skip-download", "--write-comments", "--no-warnings",
         "--extractor-args",
         f"youtube:comment_sort=top;max_comments={limit},all,{limit}",
         f"https://www.youtube.com/watch?v={video_id}"],
        log)
    if data is None:
        return []
    return data.get("comments") or []


# --------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------

def scout_topic(topic: str, log, refresh: bool = False) -> dict:
    """{topic, videos: [...]} -- the shortlist, each with what its
    audience said about which clip.

    Cached per topic: mining one video's comments is its own yt-dlp
    request, so a three-video scout is four round trips and 20-40s. You
    should not pay that twice for the same search.
    """
    topic = (topic or "").strip()
    if not topic:
        return {"topic": "", "videos": [], "error": "give it a topic first"}

    safe = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:60] or "topic"
    cache_path = _CACHE_DIR / f"{safe}.json"

    if not refresh and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            log(f"[scout] serving cached scout for \"{topic}\"")
            return cached
        except Exception:
            pass

    found = search_shorts(topic, log)
    if not found:
        return {"topic": topic, "videos": [],
                "error": "no ranking-format shorts found for that topic"}

    videos = []
    for video in found[:CLIP_SCOUT_VIDEOS_TO_MINE]:
        comments = fetch_comments(video["video_id"], log)
        mentions = rank_mentions(comments)
        ranked = sorted(mentions["weights"].items(), key=lambda kv: kv[1], reverse=True)
        video = dict(video)
        video["comment_count"] = len(comments)
        video["mentions"] = mentions
        video["top_ranks"] = ranked[:3]
        videos.append(video)
        log(f"[scout] {video['title'][:44]}: {len(comments)} comments, "
            f"ranks talked about: {ranked[:3] or 'none'}")

    result = {
        "topic": topic,
        "generated_at": time.time(),
        "videos": videos,
    }
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"[scout] could not cache -- {e}")
    return result
