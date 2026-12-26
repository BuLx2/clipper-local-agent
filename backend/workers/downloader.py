"""
workers/downloader.py
----------------------
Stage A: turn a URL into a local video file.

WHY yt-dlp instead of `requests.get(url)`: video platforms don't serve a
single downloadable file at a stable URL. They serve an HTML page that
references adaptive-bitrate manifests (HLS/DASH), signed/expiring CDN
URLs, and sometimes separate audio/video streams that need muxing.
yt-dlp encapsulates hundreds of site-specific extractors that know how
to resolve all of that down to "here are the actual media streams" --
reimplementing that ourselves is a non-starter.

TITLE/DESCRIPTION (this revision): download_video now returns the
source's title and description alongside the file path, for
workers/topic_relevance_agent.py to bias clip selection toward what the
video is actually titled/about. This costs NOTHING extra over plain
downloading -- yt-dlp always resolves full video info before fetching
media regardless, switching from ydl.download() to
ydl.extract_info(download=True) just captures that info dict yt-dlp was
already building instead of discarding it.

QUALITY-VS-RELIABILITY FALLBACK (see workers/yt_dlp_download.py for the
full story): YouTube's default "web" client sometimes 403s on the actual
media download (a signature/PO-token block, not anything specific to
this codebase) -- an earlier revision "fixed" that by forcing yt-dlp's
"android" client unconditionally, which resolves URLs that don't 403 but
also silently caps every download at whatever low resolution Android
itself requests (confirmed: same video, default client offers up to
1080p, android-forced offers only 360p). Now the default (best quality)
is tried first; android is only forced as a retry, and only after an
actual 403.
"""

from pathlib import Path

from config import DATA_DIR
from workers import yt_dlp_download


def download_video(job_id: str, url: str, log) -> tuple[Path, str, str]:
    """
    Downloads `url` into DATA_DIR/<job_id>/source.mp4.
    Returns (source_path, title, description) -- title/description are
    "" if yt-dlp didn't report them (e.g. some extractors omit
    description).

    `log` is a callback: log(str) -> None. Every worker takes this same
    callback shape so pipeline.py can wire them all up identically to
    the WebSocket broadcaster without each worker needing to know
    anything about WebSockets, FastAPI, or threading.
    """
    job_dir = DATA_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(job_dir / "source.%(ext)s")

    def progress_hook(d):
        # yt-dlp calls this repeatedly during download with a dict of
        # progress info. We forward a compact human-readable line to
        # the live console rather than the raw dict.
        if d["status"] == "downloading":
            pct = d.get("_percent_str", "").strip()
            speed = d.get("_speed_str", "").strip()
            log(f"[download] {pct} at {speed}")
        elif d["status"] == "finished":
            log("[download] finished, merging streams if needed...")

    ydl_opts = {
        # "best video+audio, merged into a single mp4" -- we want one
        # file we can hand straight to ffmpeg later, not separate
        # audio/video streams to reconcile ourselves.
        "format": "bestvideo*+bestaudio/best",
        "outtmpl": output_template,
        "merge_output_format": "mp4",
        "progress_hooks": [progress_hook],
        "quiet": True,          # suppress yt-dlp's own stdout spam;
        "no_warnings": True,    # we log ourselves via progress_hook instead.
    }

    log(f"[download] starting yt-dlp for {url}")
    info = yt_dlp_download.download(url, ydl_opts, log)

    title = (info or {}).get("title") or ""
    description = (info or {}).get("description") or ""

    # yt-dlp names the file based on the template + actual extension;
    # after merge_output_format="mp4" it should always land as .mp4.
    result_path = job_dir / "source.mp4"
    if not result_path.exists():
        # Fallback: find whatever yt-dlp actually produced.
        candidates = list(job_dir.glob("source.*"))
        if not candidates:
            raise RuntimeError("yt-dlp reported success but no output file was found")
        result_path = candidates[0]

    log(f"[download] saved to {result_path.name}")
    return result_path, title, description
