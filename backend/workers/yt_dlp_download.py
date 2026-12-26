"""
workers/yt_dlp_download.py
------------------------------
Shared yt-dlp download logic for anywhere in this codebase that turns a
URL into a local video file (workers/downloader.py's main source
download, workers/clip_enhancer.py's Enhance insert downloads).

TWO SEPARATE PROBLEMS THIS SOLVES:

1. QUALITY vs. RELIABILITY: YouTube's default "web" player client
   exposes the FULL quality range -- but its resolved media URLs
   sometimes 403 on the actual byte download (a YouTube-side
   signature/PO-token enforcement change; the info/metadata call
   succeeds either way, only the follow-up fragment download is
   blocked). THE ACTUAL FIX (confirmed by direct testing): borrow your
   own YouTube login session from a real browser (config.
   YT_DLP_COOKIES_BROWSER) via cookiesfrombrowser -- an authenticated
   request isn't subject to the same anonymous-request block, so this
   gets full quality AND doesn't 403, instead of trading quality away.
   Forcing yt-dlp's "android" player client (the fallback below) also
   dodges the 403, but Android's own app only ever requests up to
   ~360p in the first place -- a real ceiling on that client, not a
   yt-dlp limitation. That's now the LAST resort, not the first fix,
   reached only if cookie auth itself isn't available.

2. JS CHALLENGE SOLVING: entirely separate from the above -- yt-dlp
   now needs an actual JavaScript runtime (config.YT_DLP_DENO_PATH,
   Deno) plus a fetched challenge-solver script (config.
   YT_DLP_REMOTE_COMPONENTS) to resolve YouTube's current obfuscated
   format URLs at all. Without it, formats silently disappear from the
   list regardless of client/cookies ("Only images are available for
   download"). Applied to every real attempt below except the final
   android-forced fallback, which worked fine without it in testing --
   no reason to add a new dependency to the one path that's supposed
   to be the simplest, most reliable last resort.
"""

import yt_dlp

from config import YT_DLP_COOKIES_BROWSER, YT_DLP_DENO_PATH, YT_DLP_REMOTE_COMPONENTS


def _js_challenge_opts() -> dict:
    return {
        "js_runtimes": {"deno": {"path": YT_DLP_DENO_PATH}},
        "remote_components": YT_DLP_REMOTE_COMPONENTS,
    }


def download(url: str, ydl_opts: dict, log) -> dict:
    """
    Tries, in order:
    1. Authenticated via YT_DLP_COOKIES_BROWSER's real login session --
       fixes the 403 at its actual root cause, so this is usually both
       the highest-quality AND most reliable attempt.
    2. Same (default) client, no cookies -- covers cookie extraction
       itself failing (browser not installed, no YouTube session,
       locked/undecryptable profile) rather than the download being
       blocked; still gets full quality if the video doesn't need
       auth to avoid the block.
    3. Forced "android" client -- last resort, always works but caps
       at ~360p. Only reached if both above failed.

    `ydl_opts` should NOT set extractor_args/player_client/
    cookiesfrombrowser/js_runtimes/remote_components -- this function
    owns those decisions. Returns the info dict from
    extract_info(download=True). Re-raises whatever yt-dlp raised if
    every attempt fails.
    """
    js_opts = _js_challenge_opts()

    cookie_opts = {**ydl_opts, **js_opts, "cookiesfrombrowser": (YT_DLP_COOKIES_BROWSER,)}
    try:
        with yt_dlp.YoutubeDL(cookie_opts) as ydl:
            return ydl.extract_info(url, download=True)
    except Exception as e:
        log(f"[download] {YT_DLP_COOKIES_BROWSER}-authenticated download failed ({e}) -- "
            "trying without cookies...")

    anon_opts = {**ydl_opts, **js_opts}
    try:
        with yt_dlp.YoutubeDL(anon_opts) as ydl:
            return ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadError as e:
        if "403" not in str(e):
            raise
        log("[download] default client's resolved URL got a 403 (YouTube signature/PO-token "
            "block) -- retrying with a lower-quality but reliable client...")
        fallback_opts = {**ydl_opts, "extractor_args": {"youtube": {"player_client": ["android"]}}}
        with yt_dlp.YoutubeDL(fallback_opts) as ydl:
            return ydl.extract_info(url, download=True)
