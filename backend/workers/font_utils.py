"""
workers/font_utils.py
------------------------
Shared font-resolution logic, used by movie_renderer.py (title) and
subtitles.py (captions).

WHY SHARED: both need the same two things -- a real .ttf FILE copied
into the job's own folder (ffmpeg's drawtext needs a file path; ffmpeg's
subtitles/libass filter needs a fontsdir pointing at a folder plus the
font's FAMILY NAME in the .ass Style line, not a file path) -- and
previously this logic only existed once, inline in movie_renderer.py,
with no way for subtitles.py to reuse it without duplicating the same
copy-if-missing logic.

WHY WE READ THE FAMILY NAME FROM THE FILE INSTEAD OF HARDCODING IT:
libass matches fonts by family name, and guessing wrong (e.g. assuming
a .ttf's internal name matches its filename) silently falls back to a
default font with no error -- reading it via PIL's ImageFont.getname()
gets the font's ACTUAL family name directly from the file's own
metadata, which is the only way to guarantee libass finds it.
"""

import shutil
from pathlib import Path
from PIL import ImageFont


def ensure_font_in_job_dir(candidates: list[str], job_dir: Path, dest_filename: str) -> str:
    """
    Copies the first existing font file from `candidates` into
    `job_dir` as `dest_filename`, if not already there. Returns the
    filename (not full path) -- callers pass this as a bare relative
    name to ffmpeg, since subprocess.run is always invoked with
    cwd=job_dir (see movie_renderer.py/subtitles.py for why: avoids
    Windows path-escaping issues in ffmpeg filter strings).
    """
    dest = job_dir / dest_filename
    if dest.exists():
        return dest.name
    for candidate in candidates:
        candidate_path = Path(candidate)
        if candidate_path.exists():
            shutil.copy(candidate_path, dest)
            return dest.name
    raise RuntimeError(
        f"No usable font file found for {dest_filename} (checked: " + ", ".join(candidates) + "). "
        "Place a real .ttf at one of these paths, or add a path to the relevant "
        "*_FONT_CANDIDATES list in config.py."
    )


def get_font_family_name(font_path: Path) -> str:
    """
    Reads the font's actual family name directly from the file, via
    PIL. This is what goes in an .ass Style's Fontname field -- NOT
    the filename, and not a guess based on the filename.
    """
    font = ImageFont.truetype(str(font_path), 12)  # size is irrelevant, just need metadata
    family_name, _style_name = font.getname()
    return family_name