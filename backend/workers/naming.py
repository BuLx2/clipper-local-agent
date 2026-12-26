"""
workers/naming.py
--------------------
Builds a descriptive final-clip filename from a niche's
output_naming_template -- e.g. "{source_title}_{topic_slug}_{start_ts}" ->
"my-podcast-ep-42_sasuke-hot-take_04-12.mp4".

SCOPE: only ever applied to the FINAL artifact (what gets stored in
database.add_clip's file_path / served at GET /clips/{job_id}/{filename}).
Every INTERNAL working filename during rendering (clip_{i}.ass, clip_{i}.mp4,
{stem}_music.mp4, {stem}_broll.mp4) is untouched -- ffmpeg's subtitles
filter has a documented fragile spot around Windows path handling
(clipper.py's module docstring) that isn't worth risking for a cosmetic
rename partway through a multi-stage render chain. pipeline.py only ever
renames the file ONCE, after every ffmpeg stage has already finished
consuming the old name.
"""

import re
from pathlib import Path


def _slugify(text: str, max_length: int = 40) -> str:
    """Lowercase, non-alphanumeric runs collapsed to a single '-', trimmed
    of leading/trailing '-', capped to max_length. Empty/whitespace-only
    input returns "" -- callers treat that as "no usable value," same as an
    absent topic_slug."""
    if not text:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_length].strip("-")


def _format_timestamp(start_seconds: float) -> str:
    minutes = int(start_seconds // 60)
    seconds = int(start_seconds % 60)
    return f"{minutes:02d}-{seconds:02d}"


def build_clip_filename(source_title: str, topic_slug: str | None, start_seconds: float,
                         clip_index: int, template: str, suffix: str = ".mp4") -> str:
    """
    Returns just a filename (no directory), e.g.
    "my-podcast-ep-42_sasuke-hot-take_04-12.mp4". Falls back to
    "clip-{clip_index}" for the topic part when topic_slug is None/empty
    (LLM scoring unavailable, or this niche uses the plain heuristic) --
    exactly the fallback named in the original request.
    """
    source_part = _slugify(source_title) or "clip"
    topic_part = _slugify(topic_slug) if topic_slug else f"clip-{clip_index}"
    start_ts = _format_timestamp(start_seconds)

    name = template.format(source_title=source_part, topic_slug=topic_part, start_ts=start_ts)
    # Template fill-ins are already slugified, but the template's own
    # literal characters (if a niche config gets creative) aren't --
    # one more sanitize pass keeps the result a safe filename regardless.
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-")
    return f"{name}{suffix}"


def resolve_unique_path(job_dir: Path, filename: str) -> Path:
    """If `filename` already exists in job_dir (rare collision -- e.g. two
    clips landing on the same source/topic/timestamp), appends a numeric
    suffix until it doesn't. Returns the final Path, not yet created."""
    candidate = job_dir / filename
    if not candidate.exists():
        return candidate

    stem, suffix = Path(filename).stem, Path(filename).suffix
    n = 2
    while (job_dir / f"{stem}-{n}{suffix}").exists():
        n += 1
    return job_dir / f"{stem}-{n}{suffix}"
