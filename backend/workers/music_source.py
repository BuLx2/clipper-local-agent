"""
workers/music_source.py
--------------------------
Searches Jamendo (a free, Creative-Commons-licensed music library with
a real API) for a background track and returns it -- not downloaded
yet, just picked.

WHY JAMENDO SPECIFICALLY: Pexels/Pixabay/Giphy are video/image
libraries with no meaningful music search. Jamendo is built for exactly
this -- royalty-free instrumental tracks, searchable by mood/genre tag,
with a real free API (one client_id, no per-request cost).

LICENSE FILTERING (this matters given this project's monetization
plans, discussed at length earlier today): every Jamendo track has a
"license_ccurl" field naming its exact Creative Commons license.
Licenses containing "-nc-" (non-commercial) forbid use in monetized
content -- using one anyway would reintroduce the exact kind of
monetization-eligibility risk already flagged for reused video content.
_is_commercial_safe() filters these out BEFORE a track is ever
selectable, not as an afterthought.
"""

import random
import requests

from config import JAMENDO_CLIENT_ID, MUSIC_SEARCH_TAGS, MUSIC_MIN_TRACK_SECONDS

JAMENDO_SEARCH_URL = "https://api.jamendo.com/v3.0/tracks/"


def _is_commercial_safe(track: dict) -> bool:
    """
    Rejects any Creative Commons license containing "-nc-"
    (non-commercial) or "-nd-" (no-derivatives -- technically fine
    unmodified, but this pipeline loops/trims/fades tracks, which is a
    derivative use). Only BY and BY-SA style licenses pass.
    """
    license_url = (track.get("license_ccurl") or "").lower()
    if not license_url:
        return False
    if "-nc-" in license_url or "/nc/" in license_url:
        return False
    if "-nd-" in license_url or "/nd/" in license_url:
        return False
    return True


def search_track(log) -> dict | None:
    """
    Returns {"audio_url", "name", "duration", "license"} for a
    randomly-selected, commercial-safe track, or None if Jamendo has
    nothing usable (missing client_id, no results, or every result
    filtered out by license).
    """
    if not JAMENDO_CLIENT_ID:
        log("[music] JAMENDO_CLIENT_ID not set -- skipping background music")
        return None

    tag = random.choice(MUSIC_SEARCH_TAGS)
    log(f"[music] searching Jamendo for a \"{tag}\" background track...")

    try:
        response = requests.get(
            JAMENDO_SEARCH_URL,
            params={
                "client_id": JAMENDO_CLIENT_ID,
                "format": "json",
                "limit": 20,
                "tags": tag,
                "audioformat": "mp32",
                "order": "popularity_total",
                "include": "musicinfo",
            },
            timeout=30,
        )
        response.raise_for_status()
        results = response.json().get("results", [])
    except Exception as e:
        log(f"[music] Jamendo search failed ({e})")
        return None

    safe_tracks = [
        t for t in results
        if _is_commercial_safe(t) and float(t.get("duration") or 0) >= MUSIC_MIN_TRACK_SECONDS
    ]

    if not safe_tracks:
        log(f"[music] no commercial-safe tracks found for tag \"{tag}\"")
        return None

    chosen = random.choice(safe_tracks)
    log(f"[music] picked \"{chosen.get('name', 'untitled')}\" by {chosen.get('artist_name', 'unknown')} "
        f"({chosen.get('license_ccurl', 'license unknown')})")

    return {
        "audio_url": chosen["audio"],
        "name": chosen.get("name", "untitled"),
        "duration": float(chosen.get("duration") or 0),
        "license": chosen.get("license_ccurl", ""),
    }