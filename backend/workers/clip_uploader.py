"""
workers/clip_uploader.py
------------------------
Who uploaded a supplied clip, read off its FILENAME.

WHY THIS EXISTS. The 1n4Ujr2d9TI upload ("Super Market Fail Moments",
1,407 views) filled five ranking slots with two TikTok accounts:
elonemo4 for clips 1-2 and comedyloop09 for clips 3-5. Its YouTube
retention falls to the 42nd percentile of comparable videos at the 37%
mark -- which lands on the first cut, into the second clip of the SAME
freezer aisle the viewer had just watched. The two uploads that did
12,015 and 11,356 views used five and three distinct accounts.

Perceptual hashing (workers/clip_dedupe.py) does not catch this: two
clips from one creator's account are genuinely different footage, so
their hashes are far apart. The thing that repeats is the setting, the
camera and the person -- which is exactly what a viewer recognises.

FILENAME, NOT METADATA, because these arrive as manual downloads from
ssstik.io, which names its files
"ssstik.io__<handle>_<epoch_ms>.mp4" -- the handle is right there. A
file from anywhere else returns None and is never blocked: guessing an
uploader wrong and refusing a good clip is worse than missing one.
"""

import re
from pathlib import Path

# ssstik.io__truda.minnie_1787530445262  ->  truda.minnie
# ssstik.io__videos_graciosos_funfun_1787530530123  ->  videos_graciosos_funfun
# Non-greedy handle plus an anchored timestamp, so handles containing
# underscores survive intact.
_SSSTIK = re.compile(r"^ssstik\.io__(?P<handle>.+?)_(?P<ts>\d{10,})$", re.IGNORECASE)


def uploader_from_filename(path) -> str | None:
    """The uploader handle for `path`, or None when it can't be read.

    None means "unknown", never "no uploader" -- callers must treat it
    as un-checkable rather than as a distinct account.
    """
    stem = Path(path).stem
    match = _SSSTIK.match(stem)
    if not match:
        return None
    handle = match.group("handle").strip().lower()
    return handle or None


def duplicate_uploaders(paths) -> dict[str, list[str]]:
    """{handle: [filenames]} for every handle used by more than one clip.

    Empty dict means "no repeat found" -- which includes the case where
    no filename was readable at all. Callers that need to distinguish
    those two should call uploader_from_filename themselves.
    """
    by_handle: dict[str, list[str]] = {}
    for path in paths:
        handle = uploader_from_filename(path)
        if handle is None:
            continue
        by_handle.setdefault(handle, []).append(Path(path).name)
    return {h: names for h, names in by_handle.items() if len(names) > 1}


def describe_duplicates(paths) -> str | None:
    """One human-readable line naming the repeats, or None if there are none."""
    dupes = duplicate_uploaders(paths)
    if not dupes:
        return None
    parts = [f"@{handle} ({len(names)} clips)" for handle, names in sorted(dupes.items())]
    return "same uploader used more than once: " + ", ".join(parts)
