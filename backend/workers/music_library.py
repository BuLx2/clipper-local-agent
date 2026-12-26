"""
workers/music_library.py
----------------------------
Local folder scan for background music tracks. No network call, no
API key, no license lookup -- you are responsible for only placing
tracks you have the rights to use into MUSIC_LIBRARY_DIR.

VIBE-AWARE SELECTION (this revision): MUSIC_LIBRARY_DIR now contains
one subfolder per mood (Calm, Energetic, Sad, Story, etc. -- see
config.MUSIC_VIBE_CATEGORIES for the authoritative list, which must
match real folder names on disk). pick_local_track() takes a `vibe`
string (from music_vibe_agent.classify_vibe()) and picks a random
track from THAT subfolder specifically.

FALLBACK CHAIN if the requested vibe folder is missing or empty:
1. Try MUSIC_DEFAULT_VIBE's folder instead (a sane default mood).
2. Try the root of MUSIC_LIBRARY_DIR directly (in case some tracks
   sit ungrouped, or an "ALL SONGS" folder is meant as a catch-all --
   see MUSIC_CATCHALL_SUBFOLDER).
3. Return None (mixer skips music for this clip) -- never crash a
   render over a missing folder.
"""

import random
from pathlib import Path

from config import MUSIC_LIBRARY_DIR, MUSIC_DEFAULT_VIBE, MUSIC_CATCHALL_SUBFOLDER

_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".flac", ".ogg"}


def _tracks_in(folder: Path) -> list[Path]:
    if not folder.exists() or not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _AUDIO_EXTENSIONS]


def pick_local_track(vibe: str, log) -> dict | None:
    """
    Returns {"audio_path": Path, "name": str, "vibe": str} for a
    randomly-chosen track matching `vibe`, or None if no usable track
    is found anywhere in the fallback chain.
    """
    library_dir = Path(MUSIC_LIBRARY_DIR)
    if not library_dir.exists():
        log(f"[music] MUSIC_LIBRARY_DIR does not exist: {library_dir} -- skipping background music")
        return None

    vibe_dir = library_dir / vibe
    tracks = _tracks_in(vibe_dir)

    if not tracks and vibe != MUSIC_DEFAULT_VIBE:
        log(f"[music] no tracks found in \"{vibe}\" folder -- falling back to \"{MUSIC_DEFAULT_VIBE}\"")
        vibe = MUSIC_DEFAULT_VIBE
        tracks = _tracks_in(library_dir / vibe)

    if not tracks and MUSIC_CATCHALL_SUBFOLDER:
        log(f"[music] no tracks found in \"{vibe}\" either -- falling back to \"{MUSIC_CATCHALL_SUBFOLDER}\"")
        vibe = MUSIC_CATCHALL_SUBFOLDER
        tracks = _tracks_in(library_dir / vibe)

    if not tracks:
        log(f"[music] no usable tracks found anywhere in {library_dir} -- skipping background music")
        return None

    chosen = random.choice(tracks)
    log(f"[music] picked \"{chosen.stem}\" from \"{vibe}\" ({len(tracks)} track(s) available in that folder)")

    return {"audio_path": chosen, "name": chosen.stem, "vibe": vibe}