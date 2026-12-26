"""
workers/competitor_scout.py
---------------------------
Topic gaps: what a reference channel has covered that you have not,
ranked by how well it did for them.

DATA SOURCE IS yt-dlp, NOT AN API. The YouTube Data API needs a key and
burns quota; vidIQ needs credits, which ran out mid-investigation and
took the whole feature's data source with it. yt-dlp is already a
dependency of this project, already used by the sourcing path, needs no
key, and reads a channel's /shorts tab in one request.

WHAT THAT COSTS -- read this before trusting a number here:

  * NO UPLOAD DATES. A flat channel-tab listing carries id, title,
    thumbnails and view_count and nothing else; --extractor-args
    youtubetab:approximate_date was tried against AuraShorts and still
    returned upload_date=None. So there is no views-per-day, no "posted
    this week", and ranking is by RAW VIEWS, which structurally favours
    older videos that have had longer to accumulate. Tab position is
    the only recency signal available (the /shorts tab is newest-first)
    and is exposed as `position` for callers that want it.
  * VIEW COUNTS ARE ROUNDED by YouTube itself at this scale -- 2800000,
    419000. Fine for ordering, useless for precise ratios.

Neither of those undermines the actual job, which is "which subjects
are worth making a video about", not "how fast is this growing".
"""

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from config import (
    COMPETITOR_CHANNELS,
    COMPETITOR_OWN_CHANNEL,
    COMPETITOR_FETCH_LIMIT,
    COMPETITOR_CACHE_SECONDS,
    COMPETITOR_MIN_TOPIC_WORDS,
    CONTENT_DATA_DIR,
    TOPIC_FILLER_WORDS,
)

_CACHE_PATH = Path(CONTENT_DATA_DIR) / "competitor_cache.json"
_CHANNELS_PATH = Path(CONTENT_DATA_DIR) / "competitor_channels.json"


# --------------------------------------------------------------------
# The watch list (editable from the app, seeded from config)
# --------------------------------------------------------------------

def list_channels() -> list[str]:
    try:
        stored = json.loads(_CHANNELS_PATH.read_text(encoding="utf-8"))
        if isinstance(stored, list) and stored:
            return [str(h) for h in stored]
    except Exception:
        pass
    return list(COMPETITOR_CHANNELS)


def set_channels(handles: list[str]) -> list[str]:
    cleaned = []
    for handle in handles:
        handle = str(handle).strip()
        if not handle:
            continue
        # Accept a bare name, a @handle, or a full URL and normalise to
        # @handle -- the operator is pasting from a browser, not typing
        # a canonical identifier.
        match = re.search(r"youtube\.com/(@[\w.\-]+)", handle)
        if match:
            handle = match.group(1)
        if not handle.startswith("@") and not handle.startswith("UC"):
            handle = "@" + handle
        if handle not in cleaned:
            cleaned.append(handle)
    _CHANNELS_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CHANNELS_PATH.write_text(json.dumps(cleaned, indent=2), encoding="utf-8")
    return cleaned


# --------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------

def _ytdlp() -> str:
    found = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
    if found:
        return found
    local = Path(__file__).resolve().parents[1] / "venv" / "Scripts" / "yt-dlp.exe"
    if local.exists():
        return str(local)
    raise RuntimeError("yt-dlp not found -- it is required to read competitor channels")


def _channel_url(handle: str) -> str:
    if handle.startswith("UC"):
        return f"https://www.youtube.com/channel/{handle}/shorts"
    return f"https://www.youtube.com/{handle}/shorts"


def fetch_channel_shorts(handle: str, log, limit: int | None = None) -> list[dict]:
    """[{video_id, title, views, position}] newest-first, or [] on failure.

    Returns [] rather than raising: one unreachable channel must not
    take down a panel that is watching several.
    """
    limit = int(limit or COMPETITOR_FETCH_LIMIT)
    url = _channel_url(handle)
    try:
        proc = subprocess.run(
            [_ytdlp(), "-J", "--flat-playlist", "--playlist-end", str(limit),
             "--no-warnings", url],
            capture_output=True, timeout=180,
        )
    except Exception as e:
        log(f"[scout] {handle}: yt-dlp failed to run -- {e}")
        return []

    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", "replace").strip()[-200:]
        log(f"[scout] {handle}: could not read the channel -- {tail}")
        return []

    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace"))
    except Exception as e:
        log(f"[scout] {handle}: unreadable yt-dlp output -- {e}")
        return []

    out = []
    for position, entry in enumerate(data.get("entries") or []):
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        out.append({
            "video_id": entry.get("id") or "",
            "title": title,
            "views": int(entry.get("view_count") or 0),
            "position": position,
            "channel": data.get("channel") or handle,
        })
    log(f"[scout] {handle}: {len(out)} short(s)")
    return out


# --------------------------------------------------------------------
# Topic extraction
# --------------------------------------------------------------------

_PUNCT = re.compile(r"[^\w\s'&-]+", re.UNICODE)


def topic_from_title(title: str) -> str:
    """"Ranking Funniest Parachute Moments" -> "parachute".

    Strips the format scaffolding using the same TOPIC_FILLER_WORDS the
    sourcing agent already uses, so "Ranking", "Funniest" and "Moments"
    fall away and the SUBJECT survives. Everything is lowercased; the
    result is what gap-matching compares on.
    """
    cleaned = _PUNCT.sub(" ", title.lower())
    words = [w for w in cleaned.split() if w and w not in TOPIC_FILLER_WORDS]
    # Hashtag spam and stray numerals are noise, not subject.
    words = [w for w in words if not w.isdigit()]
    return " ".join(words)


def _topic_key(topic: str) -> frozenset:
    """Order-insensitive identity, so "spicy food" and "food spicy"
    are one topic and not two."""
    return frozenset(topic.split())


def _overlaps(a: frozenset, b: frozenset) -> bool:
    """Treated as the same subject when either is contained in the
    other -- "skateboard" covers "skateboard park", which is what a
    viewer scrolling a feed would conclude too."""
    if not a or not b:
        return False
    return a <= b or b <= a


# --------------------------------------------------------------------
# Gaps
# --------------------------------------------------------------------

def find_topic_gaps(competitor_videos: list[dict], own_videos: list[dict],
                    log, own_extra_titles: list[str] | None = None) -> list[dict]:
    """Their topics that none of yours covers, best-performing first.

    `own_extra_titles` MATTERS MORE THAN IT LOOKS. A published YouTube
    title is often not the subject: the skateboard upload went out as
    "Why You Should Wear a Helmet", whose extracted topic shares no word
    with "skateboard", so matching on published titles alone would have
    recommended a skateboard video the day after making one. Pass the
    banners from past jobs here -- those say what the video was
    actually about.
    """
    titles = [v["title"] for v in own_videos] + list(own_extra_titles or [])
    mine = [_topic_key(topic_from_title(t)) for t in titles]
    mine = [m for m in mine if m]

    views = sorted(v["views"] for v in competitor_videos if v["views"] > 0)
    median = views[len(views) // 2] if views else 0

    gaps: list[dict] = []
    for video in competitor_videos:
        topic = topic_from_title(video["title"])
        key = _topic_key(topic)
        if len(key) < COMPETITOR_MIN_TOPIC_WORDS:
            continue
        if any(_overlaps(key, m) for m in mine):
            continue
        entry = {
            "topic": topic,
            "title": video["title"],
            "views": video["views"],
            "video_id": video["video_id"],
            "position": video["position"],
            "channel": video.get("channel", ""),
            # How far above THEIR OWN typical video this one sat. Their
            # median, not a cross-channel benchmark -- a 400k video on a
            # channel that averages 3M is a miss, not a hit.
            "vs_median": round(video["views"] / median, 2) if median else 0.0,
            "url": f"https://www.youtube.com/shorts/{video['video_id']}",
            "suggested_banner": _banner_for(topic, video["title"]),
        }

        # Collapse their own repeats of a subject, keeping the best.
        # REPLACE THE WHOLE ENTRY, never patch fields onto the old one:
        # vs_median, url and suggested_banner are all derived from the
        # video, and an in-place update that forgot them shipped rows
        # reading "38,000,000 views  x1.21" against a 3.9M median.
        existing = next((i for i, g in enumerate(gaps)
                         if _overlaps(key, _topic_key(g["topic"]))), None)
        if existing is not None:
            if entry["views"] > gaps[existing]["views"]:
                gaps[existing] = entry
            continue
        gaps.append(entry)

    gaps.sort(key=lambda g: g["views"], reverse=True)
    log(f"[scout] {len(gaps)} topic gap(s) from {len(competitor_videos)} "
        f"competitor video(s), their median {median:,} views")
    return gaps


def _banner_for(topic: str, source_title: str) -> str:
    """A ready-to-use on-screen banner for the Ranking Builder.

    Mirrors the reference channel's own phrasing rather than inventing
    one: their titles are "Ranking <adjective> <subject> Moments" and
    that is the shape the format was measured on.
    """
    lowered = source_title.lower()
    adjective = "Funniest"
    for candidate in ("funniest", "best", "craziest", "wildest", "dumbest", "worst"):
        if candidate in lowered:
            adjective = candidate.capitalize()
            break
    subject = " ".join(w.capitalize() for w in topic.split())
    return f"{adjective} {subject} Moments"


# --------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------

def suggestions(log, refresh: bool = False,
                own_extra_titles: list[str] | None = None) -> dict:
    """{generated_at, stale, channels, own_count, gaps: [...]}.

    Cached: a full fetch runs yt-dlp once per watched channel plus once
    for your own, which is ~10-20s a channel. The panel should open
    instantly and only pay that when asked to.
    """
    if not refresh:
        try:
            cached = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
            age = time.time() - cached.get("generated_at", 0)
            if age < COMPETITOR_CACHE_SECONDS:
                cached["stale"] = False
                return cached
            cached["stale"] = True
            return cached
        except Exception:
            pass

    channels = list_channels()
    competitor_videos: list[dict] = []
    for handle in channels:
        competitor_videos.extend(fetch_channel_shorts(handle, log))

    own_videos = fetch_channel_shorts(COMPETITOR_OWN_CHANNEL, log) \
        if COMPETITOR_OWN_CHANNEL else []

    result = {
        "generated_at": time.time(),
        "stale": False,
        "channels": channels,
        "own_channel": COMPETITOR_OWN_CHANNEL,
        "own_count": len(own_videos),
        "competitor_count": len(competitor_videos),
        "own_extra_count": len(own_extra_titles or []),
        "gaps": find_topic_gaps(competitor_videos, own_videos, log,
                                own_extra_titles),
    }

    try:
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(result, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"[scout] could not write the cache -- {e}")
    return result
