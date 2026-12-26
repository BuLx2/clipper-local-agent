"""
workers/sfx_library.py
--------------------------
Local folder scan for one-shot sound effects (whoosh, pop, ding, impact,
etc.) -- same "no network call, no API key, you supply the licensed
files" contract as workers/music_library.py, but keyword-matched
against filenames instead of picked from mood subfolders, since
SFX_LIBRARY_DIR is a flat pack (see config.py's SFX_LIBRARY_DIR
docstring) rather than one-subfolder-per-category.

WHY SUBSTRING MATCHING, NOT AN EXACT LOOKUP TABLE: a real downloaded
SFX pack's filenames are never consistently formatted -- "Short
Whoosh.mp3", "WHOOSH FIRE TRANSITION.mp3", "swinging-staff-whoosh-
strong-08-44658.mp3" are all real filenames in the same pack. Matching
on "does the lowercased filename contain this keyword" is the only
approach that doesn't require hand-curating 225 files into categories.
"""

import random
import subprocess
from pathlib import Path

from config import SFX_LIBRARY_DIR, SFX_MAX_ONESHOT_SECONDS


def _duration(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=15,
        )
        return float(out.stdout.decode().strip())
    except Exception:
        return None

_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}

# Each SFX "kind" the rest of the codebase can ask for, mapped to the
# filename substrings that identify it. Order matters within a kind's
# list only in that earlier entries are just as valid as later ones --
# all matches are pooled together, one is picked at random.
KIND_KEYWORDS: dict[str, list[str]] = {
    "whoosh": ["whoosh", "swoosh", "swing"],
    "pop": ["pop", "bloop"],
    "click": ["click"],
    "ding": ["ding", "notification", "apple receive", "iphone receive"],
    "impact": ["boom", "hit ", "impact", "drop", "grand hit", "struck down"],
    "transition": ["transition", "riser", "swell", "build-up", "buildup"],
    "camera": ["camera", "shutter", "shot flash"],
    "glitch": ["glitch"],
    "suspense": ["suspense", "spooky", "dark drop"],
    "cash": ["cash register", "quick-win"],
    "applause": ["applause"],
    "record_scratch": ["record", "rewinding"],
    # The opening bloop. Discord's join chime is instantly recognisable
    # to the audience this format targets, which is the point -- it
    # reads as "something is starting" before a single frame registers.
    "intro": ["discord_join", "discord join", "network connect", "access granted"],
}


def _all_tracks(library_dir: Path) -> list[Path]:
    if not library_dir.exists() or not library_dir.is_dir():
        return []
    return [p for p in library_dir.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTENSIONS]


def pick_sfx(kind: str, log) -> dict | None:
    """
    Returns {"audio_path": Path, "name": str, "kind": str} for a
    randomly-chosen effect matching `kind` (a key in KIND_KEYWORDS,
    e.g. "whoosh", "pop", "ding"), or None if the library is missing,
    empty, or has nothing matching that kind -- callers should treat
    None as "skip this SFX," never as an error worth failing a render
    over, same contract as music_library.pick_local_track().
    """
    library_dir = Path(SFX_LIBRARY_DIR)
    if not library_dir.exists():
        log(f"[sfx] SFX_LIBRARY_DIR does not exist: {library_dir} -- skipping sound effect")
        return None

    keywords = KIND_KEYWORDS.get(kind)
    if not keywords:
        log(f"[sfx] unknown SFX kind \"{kind}\" -- skipping sound effect")
        return None

    candidates = [
        p for p in _all_tracks(library_dir)
        if any(kw in p.stem.lower() for kw in keywords)
    ]
    if not candidates:
        log(f"[sfx] no \"{kind}\" effect found in {library_dir} -- skipping sound effect")
        return None

    # LENGTH MATTERS, not just kind. These play as a one-shot hit on a
    # cut; the pack's "whoosh" matches include an 11-second sweep and a
    # 4-second one, and picking those at random produced a loud swoosh
    # running into the MIDDLE of a clip (and over the next one). Filter
    # by real duration rather than trusting names -- "Short Whoosh" is
    # 4 seconds.
    short_enough = []
    for path in candidates:
        seconds = _duration(path)
        if seconds is not None and seconds <= SFX_MAX_ONESHOT_SECONDS:
            short_enough.append(path)

    usable = short_enough or candidates
    if not short_enough:
        log(f"[sfx] no \"{kind}\" effect under {SFX_MAX_ONESHOT_SECONDS}s -- using an untrimmed one")

    chosen = random.choice(usable)
    log(f"[sfx] picked \"{chosen.stem}\" for \"{kind}\" "
        f"({len(short_enough)}/{len(candidates)} match(es) short enough)")
    return {"audio_path": chosen, "name": chosen.stem, "kind": kind}
