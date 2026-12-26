"""
workers/giphy_source.py
--------------------------
Giphy as a B-roll footage source, scored on THREE axes rather than
relevance alone.

WHY MP4, NOT .GIF: Giphy serves an mp4 rendition of essentially every
result. It's a real video codec -- no 256-colour palette quantization,
no GIF frame-delay quirks, much smaller download, and ffmpeg reads it
natively with no special handling. There is no upside to the .gif file
here.

THE SCORING PROBLEM: unlike Pexels/Pixabay (where results are long
enough that duration never matters), Giphy results are SHORT and vary
wildly -- 0.8s to 6s. A perfectly-relevant 1s result covering an 8s
span means either an ugly 8x slowdown or 8 visible loops. So relevance
alone is the wrong sort key here. pick_best() scores each candidate on:

  1. RELEVANCE  -- word overlap between the query and the result's own
                   title + slug (Giphy exposes both).
  2. DURATION FIT -- how close the result's length is to the span it
                   needs to fill. A result at/above the needed length
                   scores best (it can simply be trimmed); shorter
                   results lose points proportionally to how much
                   looping/slowdown they'd force.
  3. QUALITY    -- pixel height of the mp4 rendition, normalized. Giphy
                   quality is genuinely inconsistent (a 200px-tall
                   result next to a 480px one), and upscaling the small
                   one into a 1080x1920 canvas looks noticeably worse.

Weights are config-tunable (GIPHY_WEIGHT_*) because the right balance
is a taste call, not a fact -- raise the duration weight if you keep
seeing loops, raise relevance if you keep seeing well-fitting but
off-topic results.

DURATION IS ESTIMATED, NOT EXACT: Giphy's API does not return a
duration field. It DOES return a frame count on the original
rendition, and GIF-sourced content runs at roughly GIPHY_ASSUMED_FPS
-- so duration is inferred as frames/fps. This is an approximation
used only for RANKING candidates; the compositor re-checks the real
duration with ffprobe after download and adjusts, so a bad estimate
costs a slightly worse pick, never a broken render.
"""

import re
import requests

from config import (
    GIPHY_API_KEY, GIPHY_SEARCH_LIMIT, GIPHY_ASSUMED_FPS,
    GIPHY_WEIGHT_RELEVANCE, GIPHY_WEIGHT_DURATION, GIPHY_WEIGHT_QUALITY,
    GIPHY_IDEAL_HEIGHT,
)

GIPHY_SEARCH_URL = "https://api.giphy.com/v1/gifs/search"


def _normalize_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _relevance_score(query: str, gif: dict) -> float:
    """
    0.0-1.0: fraction of the query's words that appear in the result's
    title or slug. Giphy titles are human-written ("instant ramen
    noodles cooking") and its slug carries the same words, so this is
    a genuinely usable signal -- richer than Pexels' URL-only text.
    """
    query_words = _normalize_words(query)
    if not query_words:
        return 0.0

    haystack = _normalize_words(gif.get("title", "")) | _normalize_words(gif.get("slug", ""))
    return len(query_words & haystack) / len(query_words)


def _estimate_duration(gif: dict) -> float:
    """Frames / assumed fps -- see module docstring on why this is an
    estimate. Falls back to a middling 2.0s guess when frame data is
    missing entirely, so a result isn't unfairly penalized for an
    incomplete API response."""
    original = gif.get("images", {}).get("original", {})
    try:
        frames = int(original.get("frames", 0))
    except (TypeError, ValueError):
        frames = 0

    if frames <= 0:
        return 2.0
    return frames / GIPHY_ASSUMED_FPS


def _duration_score(estimated: float, needed: float) -> float:
    """
    1.0 when the result is at least as long as the span it must fill
    (it can just be trimmed -- no loop, no slowdown). Below that,
    scores as the ratio of what it has to what's needed, so a 4s
    result for a 5s span (0.8) ranks well above a 1s result for the
    same span (0.2).
    """
    if needed <= 0:
        return 1.0
    if estimated >= needed:
        return 1.0
    return estimated / needed


def _quality_score(gif: dict) -> float:
    """
    Normalized against GIPHY_IDEAL_HEIGHT -- capped at 1.0, so an
    unusually large result isn't rewarded beyond "good enough for our
    canvas", it just stops losing points.
    """
    original = gif.get("images", {}).get("original", {})
    try:
        height = int(original.get("height", 0))
    except (TypeError, ValueError):
        height = 0

    if height <= 0:
        return 0.0
    return min(height / GIPHY_IDEAL_HEIGHT, 1.0)


def _mp4_url(gif: dict) -> str | None:
    """
    Prefers the original mp4 rendition; falls back through smaller
    renditions if the original has no mp4 (rare, but Giphy's rendition
    set isn't guaranteed complete for every result -- especially
    stickers and very old uploads).
    """
    images = gif.get("images", {})
    for rendition in ("original", "downsized_large", "downsized_medium", "looping"):
        url = images.get(rendition, {}).get("mp4")
        if url:
            return url
    return None


def search_and_pick(query: str, needed_duration: float, log) -> dict | None:
    """
    Returns the best candidate as
    {"url", "score", "relevance", "duration", "height", "title"},
    or None if Giphy has nothing usable / no API key is set.

    `needed_duration` is how long the span this clip must fill actually
    is -- this is what makes duration-fit scoring meaningful rather
    than an abstract preference for longer clips.
    """
    if not GIPHY_API_KEY:
        return None

    try:
        response = requests.get(
            GIPHY_SEARCH_URL,
            params={
                "api_key": GIPHY_API_KEY,
                "q": query,
                "limit": GIPHY_SEARCH_LIMIT,
                "rating": "pg-13",
                "lang": "en",
            },
            timeout=30,
        )
        response.raise_for_status()
        results = response.json().get("data", [])
    except Exception as e:
        log(f"[broll] Giphy search failed for \"{query}\" ({e})")
        return None

    if not results:
        return None

    scored = []
    for gif in results:
        url = _mp4_url(gif)
        if not url:
            continue

        relevance = _relevance_score(query, gif)
        estimated = _estimate_duration(gif)
        duration_fit = _duration_score(estimated, needed_duration)
        quality = _quality_score(gif)

        total = (
            GIPHY_WEIGHT_RELEVANCE * relevance
            + GIPHY_WEIGHT_DURATION * duration_fit
            + GIPHY_WEIGHT_QUALITY * quality
        )

        scored.append({
            "url": url,
            "score": total,
            "relevance": relevance,
            "duration": estimated,
            "height": _quality_score(gif) * GIPHY_IDEAL_HEIGHT,
            "title": (gif.get("title") or gif.get("slug") or "untitled")[:50],
        })

    if not scored:
        return None

    best = max(scored, key=lambda c: c["score"])
    log(f"[broll] Giphy \"{query}\" -> \"{best['title']}\" "
        f"(score {best['score']:.2f}: relevance {best['relevance']:.2f}, "
        f"~{best['duration']:.1f}s vs {needed_duration:.1f}s needed)")
    return best