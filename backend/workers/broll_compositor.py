"""
workers/broll_compositor.py
------------------------------
Fetches stock footage for each B-roll coverage span and overlays it
onto an ALREADY-RENDERED podcast clip -- continuously, with zero gaps
back to real footage within a speaker's turn.

THREE SOURCES, GIPHY FIRST (this revision): Giphy is now the PRIMARY
source -- its library is far larger than Pexels/Pixabay for the kind
of specific, concrete concepts these queries produce, which was the
actual failure mode with stock-only sourcing (searches returning
generic office/city footage for specific subject matter). Pexels and
Pixabay remain as fallbacks, tried in order only when Giphy returns
nothing usable, so the previous behavior is fully preserved as a
safety net rather than discarded.

FILLING A SPAN, IN PRIORITY ORDER: Giphy clips are short and variable,
so giphy_source.py already ranks candidates partly on how well their
length fits the span. Whatever gets picked, _build_overlay() then
fills the span using the least-visible method available:
  1. Clip is long enough -> plain trim. Nothing else needed.
  2. Clip is slightly short (within BROLL_MAX_SLOWDOWN) -> slow it
     down with setpts to stretch it to fit. A mild slowdown reads as
     deliberate; a severe one reads as broken, hence the cap.
  3. Clip is far too short -> loop it. Visible repetition, but the
     motion stays natural, which is the lesser evil past the slowdown
     cap.
Real duration for this decision comes from ffprobe AFTER download, not
from Giphy's frame-count estimate -- the estimate is only good enough
for ranking, not for timing math.
"""

import re
import subprocess
from pathlib import Path
import ffmpeg
import requests

from config import (
    PEXELS_API_KEY, PIXABAY_API_KEY, OUTPUT_WIDTH, OUTPUT_HEIGHT,
    BROLL_SOURCE_SKIP_SECONDS, BROLL_MAX_SLOWDOWN,
)
from workers import giphy_source

PEXELS_SEARCH_URL = "https://api.pexels.com/videos/search"
PIXABAY_SEARCH_URL = "https://pixabay.com/api/videos/"
_CANDIDATE_POOL_SIZE = 6
_LOOP_FRAME_BUFFER = 32767


def _normalize_words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _score_overlap(query: str, haystack_text: str) -> int:
    query_words = _normalize_words(query)
    if not query_words:
        return 0
    return len(query_words & _normalize_words(haystack_text))


def _search_pexels(query: str, log) -> tuple[str, int, dict] | None:
    if not PEXELS_API_KEY:
        return None
    try:
        response = requests.get(
            PEXELS_SEARCH_URL,
            headers={"Authorization": PEXELS_API_KEY},
            params={"query": query, "orientation": "portrait", "per_page": _CANDIDATE_POOL_SIZE},
            timeout=30,
        )
        response.raise_for_status()
        results = response.json().get("videos", [])
    except Exception as e:
        log(f"[broll] Pexels search failed for \"{query}\" ({e})")
        return None

    if not results:
        return None

    haystacks = [v.get("url", "") for v in results]
    scored = sorted(enumerate(results), key=lambda p: (-_score_overlap(query, haystacks[p[0]]), p[0]))
    best_idx, video = scored[0]
    best_score = _score_overlap(query, haystacks[best_idx])

    video_files = sorted(video["video_files"], key=lambda f: f.get("width") or 0)
    best_file = next((f for f in video_files if (f.get("width") or 0) >= 1080), video_files[-1])
    slug = video.get("url", "").rstrip("/").rsplit("/", 1)[-1]
    return best_file["link"], best_score, {"source": "pexels", "label": slug}


def _search_pixabay(query: str, log) -> tuple[str, int, dict] | None:
    if not PIXABAY_API_KEY:
        return None
    try:
        response = requests.get(
            PIXABAY_SEARCH_URL,
            params={
                "key": PIXABAY_API_KEY, "q": query, "video_type": "film",
                "per_page": _CANDIDATE_POOL_SIZE, "safesearch": "true",
            },
            timeout=30,
        )
        response.raise_for_status()
        results = response.json().get("hits", [])
    except Exception as e:
        log(f"[broll] Pixabay search failed for \"{query}\" ({e})")
        return None

    if not results:
        return None

    haystacks = [v.get("tags", "") for v in results]
    scored = sorted(enumerate(results), key=lambda p: (-_score_overlap(query, haystacks[p[0]]), p[0]))
    best_idx, video = scored[0]
    best_score = _score_overlap(query, haystacks[best_idx])

    sizes = video.get("videos", {})
    best_size = sizes.get("large") or sizes.get("medium") or sizes.get("small")
    if not best_size or not best_size.get("url"):
        return None

    return best_size["url"], best_score, {"source": "pixabay", "label": video.get("tags", "")[:40]}


def _download(url: str, dest_path: Path, query: str, log) -> Path | None:
    try:
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)
    except Exception as e:
        log(f"[broll] download failed for \"{query}\" ({e}) -- skipping this segment")
        return None
    return dest_path


def _search_and_download_one(query: str, needed_duration: float, dest_path: Path, log) -> Path | None:
    """
    Giphy first (primary), then Pexels, then Pixabay as fallbacks --
    each only tried if the previous returned nothing usable.
    """
    giphy_pick = giphy_source.search_and_pick(query, needed_duration, log)
    if giphy_pick:
        return _download(giphy_pick["url"], dest_path, query, log)

    log(f"[broll] Giphy had nothing usable for \"{query}\" -- falling back to stock sources")

    for search_fn in (_search_pexels, _search_pixabay):
        result = search_fn(query, log)
        if result is None:
            continue
        url, score, info = result
        log(f"[broll] \"{query}\" -> {info['source']} (overlap {score}): {info['label']}")
        return _download(url, dest_path, query, log)

    log(f"[broll] no footage found for \"{query}\" on any source -- skipping this segment")
    return None


def _probe_duration(path: Path) -> float:
    """Real duration of the downloaded file -- Giphy's frame-count
    estimate is fine for ranking but not for timing math."""
    try:
        probe = ffmpeg.probe(str(path))
        return float(probe["format"]["duration"])
    except Exception:
        return 0.0


def _build_overlay(seg: dict, log):
    """
    Builds the overlay stream for one span, choosing trim / slowdown /
    loop based on the clip's REAL duration vs. what the span needs --
    see module docstring for why this order.
    """
    source_duration = _probe_duration(seg["path"])
    needed = seg["duration"]

    # Giphy clips are short enough that skipping into them the way we
    # do for stock footage would often consume the whole clip -- only
    # skip when there's comfortably enough material to spare.
    skip = BROLL_SOURCE_SKIP_SECONDS if source_duration > (needed + BROLL_SOURCE_SKIP_SECONDS + 0.5) else 0
    usable = max(source_duration - skip, 0.1)

    stream = ffmpeg.input(str(seg["path"]), ss=skip).video

    if usable >= needed:
        method = "trim"
        stream = stream.filter("trim", duration=needed).filter("setpts", "PTS-STARTPTS")
    elif needed / usable <= BROLL_MAX_SLOWDOWN:
        # Mild stretch: setpts multiplies presentation timestamps, so
        # a factor >1 slows playback. Trim after, to land exactly on
        # the needed duration rather than slightly over.
        factor = needed / usable
        method = f"slowed {factor:.2f}x"
        stream = (
            stream
            .filter("setpts", f"{factor}*PTS")
            .filter("trim", duration=needed)
            .filter("setpts", "PTS-STARTPTS")
        )
    else:
        loops = needed / usable
        method = f"looped {loops:.1f}x"
        stream = (
            stream
            .filter("loop", loop=-1, size=_LOOP_FRAME_BUFFER, start=0)
            .filter("trim", duration=needed)
            .filter("setpts", "PTS-STARTPTS")
        )

    log(f"[broll] segment at +{seg['rel_start']:.1f}s: {source_duration:.1f}s source "
        f"-> {needed:.1f}s needed ({method})")

    return (
        stream
        .filter("scale", OUTPUT_WIDTH, OUTPUT_HEIGHT, force_original_aspect_ratio="increase")
        .filter("crop", OUTPUT_WIDTH, OUTPUT_HEIGHT)
        .filter("setpts", f"PTS-STARTPTS+{seg['rel_start']}/TB")
    )


def composite_broll_coverage(base_video_path: Path, spans: list[dict], clip_start: float,
                               output_path: Path, job_dir: Path, log) -> Path:
    if not spans:
        log("[broll] no B-roll spans to composite -- using base render as-is")
        return base_video_path

    fetched = []
    for i, span in enumerate(spans):
        rel_start = span["start"] - clip_start
        rel_end = span["coverage_end"] - clip_start
        needed_duration = max(rel_end - rel_start, 0.1)

        clip_path = job_dir / f"broll_{i}.mp4"
        source_path = _search_and_download_one(span["query"], needed_duration, clip_path, log)
        if source_path is None:
            continue

        fetched.append({"path": source_path, "rel_start": rel_start, "duration": needed_duration})

    if not fetched:
        log("[broll] no usable footage found for any segment -- using base render as-is")
        return base_video_path

    base = ffmpeg.input(str(base_video_path))
    video = base.video

    for seg in fetched:
        rel_end = seg["rel_start"] + seg["duration"]
        video = ffmpeg.filter(
            [video, _build_overlay(seg, log)], "overlay",
            x=0, y=0,
            enable=f"between(t,{seg['rel_start']},{rel_end})",
        )

    output_stream = (
        ffmpeg
        .output(
            video, base.audio, str(output_path),
            vcodec="libx264", acodec="copy", preset="veryfast", crf=23, movflags="+faststart",
        )
        .overwrite_output()
    )

    cmd = ffmpeg.compile(output_stream, overwrite_output=True)
    log(f"[broll] compositing {len(fetched)} B-roll segment(s), gap-free -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed compositing B-roll into {output_path.name}:\n{tail}")

    log(f"[broll] wrote {output_path}")
    return output_path