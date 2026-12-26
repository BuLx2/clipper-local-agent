"""
workers/channel_scraper.py
------------------------------
OAuth-free, keyless yt-dlp scraping for the Channel Replicator
(channel_replicator.py) -- lets you point the analyzer at ANY public
YouTube channel, not just your own authorized ones. Same "flat listing
for cheap breadth, targeted non-flat resolves for the few videos that
actually matter" pattern podcast_scout.py already proved in production;
this module just generalizes it to accept a caller-supplied channel
(URL, @handle, or plain search text) instead of one inferred from your
own publish history.

WHY THIS ISN'T JUST podcast_scout.py's HELPERS DIRECTLY: those are
private (underscore-prefixed), tuned to podcast_scout's own constants,
and podcast_scout's whole framing is "watch a channel over time for new
uploads" -- this module's framing is "get a one-shot representative
snapshot of a channel's content right now." Different enough callers
that copying the (small) pattern here is clearer than threading a new
parameter through podcast_scout's private helpers.
"""

import re
from datetime import datetime, timezone

import requests
import yt_dlp

from config import CHANNEL_REPLICATOR_VIDEO_BATCH_COUNT, CHANNEL_REPLICATOR_DETAIL_COUNT


def _looks_like_direct_reference(channel_input: str) -> bool:
    """True for anything that's clearly ALREADY a channel reference
    (a URL, or an @handle) rather than free-text to search for."""
    text = channel_input.strip()
    return text.startswith(("http://", "https://", "www.", "@"))


def _normalize_channel_url(channel_input: str) -> str:
    text = channel_input.strip()
    if text.startswith("@"):
        return f"https://www.youtube.com/{text}"
    if not text.startswith(("http://", "https://")):
        return f"https://{text}"
    return text


def _channel_videos_url(channel_url: str) -> str:
    base = channel_url.rstrip("/")
    return base if base.endswith("/videos") else base + "/videos"


def _channel_shorts_url(channel_url: str) -> str:
    base = channel_url.rstrip("/")
    for suffix in ("/videos", "/shorts"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base + "/shorts"


def _flat_listing(channel_url: str, ydl_opts: dict, log) -> dict | None:
    """Tries the /videos tab first, then /shorts -- a Shorts-only
    channel (common for exactly the small/niche ranking channels this
    module exists to analyze) has an empty or nonexistent /videos tab
    and yt-dlp raises "This channel does not have a videos tab" rather
    than returning zero entries, so this needs a real try/except
    fallback, not just an empty-entries check. Returns the raw flat-
    listing info dict from whichever tab actually resolved, or None if
    neither did."""
    for url in (_channel_videos_url(channel_url), _channel_shorts_url(channel_url)):
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and (info.get("entries") or info.get("channel_url") or info.get("uploader_url")):
                return info
        except Exception as e:
            log(f"[channel_scraper] {url} didn't resolve ({e}), trying next tab...")
    return None


def _resolve_video_channel(video_url: str, log) -> dict | None:
    """Non-flat single-video resolve, used only to find out WHICH
    channel a search-result video belongs to -- same field access as
    podcast_scout._resolve_source_channel, no caching here (this is a
    one-shot analysis, not a repeated poll)."""
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
        channel_url = info.get("channel_url") or info.get("uploader_url")
        label = info.get("channel") or info.get("uploader") or channel_url
        if not channel_url:
            return None
        return {"channel_url": channel_url, "label": label}
    except Exception as e:
        log(f"[channel_scraper] WARNING: couldn't resolve channel for {video_url} ({e})")
        return None


def resolve_channel(channel_input: str, log) -> dict | None:
    """
    Turns whatever you typed -- a full URL, an @handle, or plain search
    text -- into `{"channel_url": ..., "label": ...}`, or None if it
    couldn't be resolved to a real channel at all.

    URL/@handle: yt-dlp resolves it directly via a flat /videos listing
    (same call podcast_scout._fetch_channel_videos makes) -- the
    listing's own top-level metadata gives the confirmed channel
    URL/label, so a slightly-off URL (wrong casing, missing /videos,
    etc.) still resolves correctly as long as yt-dlp can reach it.

    Plain text: treated as a search (same free, keyless
    `ytsearchN:<text>` + take-the-top-hit's-uploader pattern
    podcast_scout._discover_channels_from_bootstrap_niche uses for a
    one-time bootstrap niche).
    """
    if _looks_like_direct_reference(channel_input):
        channel_url = _normalize_channel_url(channel_input)
        ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True, "playlistend": 1}
        info = _flat_listing(channel_url, ydl_opts, log)
        if not info:
            log(f"[channel_scraper] WARNING: couldn't resolve channel \"{channel_input}\" (no /videos or /shorts tab)")
            return None
        resolved_url = info.get("channel_url") or info.get("uploader_url") or channel_url
        label = info.get("channel") or info.get("uploader") or info.get("title") or channel_input
        return {"channel_url": resolved_url, "label": label}

    log(f"[channel_scraper] \"{channel_input}\" isn't a URL/@handle -- searching YouTube for it instead")
    ydl_opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"ytsearch5:{channel_input}", download=False)
    except Exception as e:
        log(f"[channel_scraper] WARNING: search failed for \"{channel_input}\" ({e})")
        return None

    entries = [e for e in ((info or {}).get("entries") or []) if e and e.get("id")]
    for entry in entries:
        resolved = _resolve_video_channel(f"https://www.youtube.com/watch?v={entry['id']}", log)
        if resolved:
            return resolved
    log(f"[channel_scraper] no resolvable channel found for \"{channel_input}\"")
    return None


def fetch_channel_joined_date(channel_url: str, log) -> float | None:
    """
    The channel's REAL creation date, scraped from YouTube's public
    /about page (every channel shows a "Joined <date>" line there) --
    no OAuth, no API key, works for any public channel including your
    own authorized publish channels (which this app otherwise only
    knows by an internal id -- see database.youtube_channels.
    channel_url -- it never learns the real YouTube channel identity
    from the upload-only OAuth flow). Returns a unix timestamp, or None
    if the page didn't parse (layout change, network failure, private/
    deleted channel, etc.) -- never raises, this is a best-effort
    signal, not something callers should depend on always succeeding.

    Confirmed working directly against real channels: MKBHD -> "Joined
    Mar 21, 2008", MrBeast -> "Joined Feb 19, 2012" -- both via this
    exact request shape (Accept-Language pinned so the label parses in
    English regardless of the requester's own locale).
    """
    about_url = channel_url.rstrip("/")
    if not about_url.endswith("/about"):
        about_url += "/about"
    try:
        response = requests.get(
            about_url,
            headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US,en;q=0.9"},
            timeout=15,
        )
        response.raise_for_status()
        match = re.search(r'"joinedDateText":\{"content":"([^"]*)"', response.text)
        if not match:
            log(f"[channel_scraper] no joined-date found on {about_url}")
            return None
        text = match.group(1).replace("Joined", "", 1).strip()
        dt = datetime.strptime(text, "%b %d, %Y").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception as e:
        log(f"[channel_scraper] WARNING: couldn't fetch joined date for {channel_url} ({e})")
        return None


def fetch_video_batch(channel_url: str, log, count: int = CHANNEL_REPLICATOR_VIDEO_BATCH_COUNT) -> list[dict]:
    """Flat listing -- title/url/view_count/duration for the channel's
    `count` most recent uploads, newest first, one request, no auth.
    Same shape as podcast_scout._fetch_channel_videos."""
    ydl_opts = {
        "quiet": True, "no_warnings": True, "extract_flat": True,
        "skip_download": True, "playlistend": count,
    }
    log(f"[channel_scraper] listing recent uploads for {channel_url}")
    info = _flat_listing(channel_url, ydl_opts, log)
    if not info:
        log(f"[channel_scraper] WARNING: couldn't list videos for {channel_url} (no /videos or /shorts tab)")
        return []
    return [e for e in ((info or {}).get("entries") or []) if e]


def resolve_video_details(video_id: str, log) -> dict:
    """Non-flat single-video resolve -- thumbnail/description/upload
    date, for the small representative subset only (see
    CHANNEL_REPLICATOR_DETAIL_COUNT), same "targeted resolve for just
    the finalists" cost tradeoff as podcast_scout._resolve_upload_
    timestamp. Never raises -- returns whatever it could get, missing
    fields stay None."""
    result = {"thumbnail": None, "description": None, "uploaded_at": None}
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        result["thumbnail"] = info.get("thumbnail")
        result["description"] = (info.get("description") or "")[:500]
        ts = info.get("timestamp") or info.get("release_timestamp")
        if ts:
            result["uploaded_at"] = float(ts)
        else:
            upload_date = info.get("upload_date")  # "YYYYMMDD"
            if upload_date:
                dt = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
                result["uploaded_at"] = dt.timestamp()
    except Exception as e:
        log(f"[channel_scraper] WARNING: couldn't resolve details for video {video_id} ({e})")
    return result
