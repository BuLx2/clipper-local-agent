"""
workers/clip_enhancer.py
----------------------------
Manual multi-insert clip editor, driven by the "ENHANCE" button on a
finished clip. Unlike workers/broll_compositor.py (auto-detects B-roll
spans from diarized speaker turns and fetches matching stock footage),
every entry here is fully user-specified: a source (URL or local file
path YOU provide), a [start, end] zone within the clip's own timeline,
and framing controls (scale/zoom/focus_x/focus_y). Nothing is
auto-searched or auto-downloaded on your behalf -- you bring the footage.

ARCHITECTURE REUSE: this is deliberately built on the exact same shape as
broll_compositor.py's composite_broll_coverage() -- one span-scoped
overlay per entry, chained onto a base video with
enable="between(t,start,end)" per span, final output muxed with the
base's own (untouched) audio via acodec="copy". The trim/slowdown/loop
duration-fitting logic below is the same technique
broll_compositor._build_overlay() uses; the framing math (scale/zoom/
focus_x/focus_y) is new, replacing that function's fixed full-frame
centered crop.

SPLIT-SCREEN LAYOUT (entry["split"] = "top"|"bottom", default "none"):
for a real reaction-short format (talking-head half + the actual footage
being discussed in the other half, e.g. a podcast clip reacting to a
specific anime scene), a plain overlay-over-the-full-frame isn't enough
-- the BASE clip needs to shrink into its own half too, not just sit
underneath a smaller inset. _build_split_stream() crops the base clip's
OWN footage for that [start,end] window into one half and the insert
into the other (reusing the same _crop_to_size() zoom/focus math), then
vstacks them into a single FULL-FRAME stream -- which then plugs into
the exact same overlay(x=0,y=0,enable=between(...)) mechanism every
other entry already uses, no changes needed to the outer compositing
loop below.

TITLE CARD (entry["title_line1"/"title_line2"/"title_citation"], all
optional): reuses workers/countdown_renderer.py's PROVEN chained-per-
line drawtext-with-box technique (confirmed via research that the
never-finished workers/title_image.py PNG-overlay path was only ever
referenced in comments, not actually built) -- one drawtext filter per
non-empty line, each with its own color, centered on the split seam (or
frame-center for non-split entries). You type the text yourself, same
"you're already manually curating everything else" philosophy as the
source/timing/framing fields -- no extra LLM call guessing at wording.

RE-DERIVABLE, NOT COMPOUNDING: always renders from clip["original_file_path"]
(set once at insert time, see database.add_clip -- never the current
file_path), so re-running Enhance with a different entry list doesn't
stack edits on top of a previous Enhance pass. database.mark_clip_enhanced
only advances file_path/enhanced_at; original_file_path never changes.

COPYRIGHT: entries with a URL source get downloaded via yt-dlp and
composited into a clip that may get published to YouTube. You are
responsible for having the rights to use whatever you point this at --
same "your responsibility" framing workers/music_library.py already
carries for licensed audio.

PER-ENTRY RESILIENCE: a bad URL, a missing local path, or a filter-graph
failure skips THAT entry (logged, reported in the result's "skipped"
list) -- the rest still apply. The whole call only reports failure if
literally nothing could be composited.
"""

import subprocess
from pathlib import Path

import ffmpeg

from config import (
    OUTPUT_WIDTH, OUTPUT_HEIGHT, BROLL_SOURCE_SKIP_SECONDS, BROLL_MAX_SLOWDOWN,
    TOPFIVE_FONT_CANDIDATES, ENHANCE_TITLE_LINE1_COLOR, ENHANCE_TITLE_LINE2_COLOR,
    ENHANCE_TITLE_CITATION_COLOR, ENHANCE_TITLE_LINE_FONTSIZE, ENHANCE_TITLE_CITATION_FONTSIZE,
)
from workers import font_utils, yt_dlp_download

_LOOP_FRAME_BUFFER = 32767


def _probe_duration(path: Path) -> float:
    try:
        probe = ffmpeg.probe(str(path))
        return float(probe["format"]["duration"])
    except Exception:
        return 0.0


def _download_url(url: str, job_dir: Path, dest_stem: str, log) -> Path | None:
    """Downloads `url` to job_dir/{dest_stem}.mp4 -- a clip-and-entry-
    specific filename, never the job's own DATA_DIR/{job_id}/source.mp4
    (workers/downloader.py owns that name; reusing it here would clobber
    the job's real source video). Reuses the shared quality-first,
    403-triggered-fallback logic from workers/yt_dlp_download.py."""
    output_template = str(job_dir / f"{dest_stem}.%(ext)s")
    ydl_opts = {
        "format": "bestvideo*+bestaudio/best",
        "outtmpl": output_template,
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
    }

    try:
        log(f"[enhance] downloading {url}...")
        yt_dlp_download.download(url, ydl_opts, log)
    except Exception as e:
        log(f"[enhance] WARNING: download failed for {url} ({e}) -- skipping this entry")
        return None

    result_path = job_dir / f"{dest_stem}.mp4"
    if result_path.exists():
        return result_path

    candidates = list(job_dir.glob(f"{dest_stem}.*"))
    if not candidates:
        log(f"[enhance] WARNING: yt-dlp reported success but no output file was found for {url} -- skipping this entry")
        return None
    return candidates[0]


def resolve_source(entry: dict, job_dir: Path, clip_id: str, index: int, log) -> Path | None:
    """URL (http/https) -> downloaded via yt-dlp. Anything else -> treated
    as a local file path, used directly if it exists. Returns None (never
    raises) on any failure -- the caller skips this one entry."""
    source = str(entry.get("source", "")).strip()
    if not source:
        log(f"[enhance] WARNING: entry {index} has no source -- skipping")
        return None

    if source.lower().startswith(("http://", "https://")):
        return _download_url(source, job_dir, f"enhance_{clip_id}_{index}", log)

    local_path = Path(source)
    if not local_path.is_file():
        log(f"[enhance] WARNING: local path does not exist: {local_path} -- skipping this entry")
        return None
    return local_path


def _trim_to_duration(source_path: Path, needed_duration: float, log):
    """Trims/slows/loops `source_path` to exactly `needed_duration` (same
    selection as broll_compositor._build_overlay) -- no scale/crop yet,
    just duration fitting. Shared by both the normal cover/pip path and
    the split-screen path below."""
    source_duration = _probe_duration(source_path)
    if source_duration <= 0:
        raise RuntimeError(f"couldn't read duration for {source_path.name} -- corrupt or unsupported file")

    skip = BROLL_SOURCE_SKIP_SECONDS if source_duration > (needed_duration + BROLL_SOURCE_SKIP_SECONDS + 0.5) else 0
    usable = max(source_duration - skip, 0.1)

    stream = ffmpeg.input(str(source_path), ss=skip).video

    if usable >= needed_duration:
        return stream.filter("trim", duration=needed_duration).filter("setpts", "PTS-STARTPTS")
    elif needed_duration / usable <= BROLL_MAX_SLOWDOWN:
        factor = needed_duration / usable
        return (
            stream
            .filter("setpts", f"{factor}*PTS")
            .filter("trim", duration=needed_duration)
            .filter("setpts", "PTS-STARTPTS")
        )
    else:
        return (
            stream
            .filter("loop", loop=-1, size=_LOOP_FRAME_BUFFER, start=0)
            .filter("trim", duration=needed_duration)
            .filter("setpts", "PTS-STARTPTS")
        )


def _crop_to_size(stream, target_w: float, target_h: float, zoom: float, focus_x: float, focus_y: float):
    """Scales `stream` up to (target*zoom) and crops down to exactly
    target_w x target_h at a position determined by focus_x/focus_y
    (0-100, 0=left/top, 50=center, 100=right/bottom of the source) --
    "zoomed in on the bottom-right" is zoom>1, focus_x=100, focus_y=100.
    Reusable at ANY target size, not just the full frame -- this is what
    lets the split-screen path apply the same zoom/focus controls to a
    half-height target. Returns (stream, target_w, target_h) with target
    dims rounded to even numbers (required for libx264 yuv420p)."""
    target_w = max(int(target_w) // 2 * 2, 2)
    target_h = max(int(target_h) // 2 * 2, 2)
    scaled_w = max(int(target_w * zoom), target_w)
    scaled_h = max(int(target_h * zoom), target_h)

    # force_original_aspect_ratio="increase" guarantees the actual scaled
    # frame (ffmpeg's own `iw`/`ih` at crop time) is at least target_w x
    # target_h even when aspect preservation overshoots one dimension --
    # the crop offset below is computed from that real iw/ih, not our
    # requested scaled_w/h, so it's correct either way.
    stream = (
        stream
        .filter("scale", scaled_w, scaled_h, force_original_aspect_ratio="increase")
        .filter("crop", target_w, target_h, f"(iw-{target_w})*{focus_x / 100}", f"(ih-{target_h})*{focus_y / 100}")
    )
    return stream, target_w, target_h


def _fit_and_frame(source_path: Path, needed_duration: float, scale: float, zoom: float,
                    focus_x: float, focus_y: float, rel_start: float, log):
    """Cover/inset path (split == "none"): trims to duration, crops to
    (OUTPUT_WIDTH*scale, OUTPUT_HEIGHT*scale), time-shifts. Returns
    (stream, target_w, target_h) -- the caller centers this target-sized
    stream on the full OUTPUT_WIDTH x OUTPUT_HEIGHT canvas."""
    stream = _trim_to_duration(source_path, needed_duration, log)
    stream, target_w, target_h = _crop_to_size(stream, OUTPUT_WIDTH * scale, OUTPUT_HEIGHT * scale, zoom, focus_x, focus_y)
    stream = stream.filter("setpts", f"PTS-STARTPTS+{rel_start}/TB")
    return stream, target_w, target_h


def _build_split_stream(base_path, source_path: Path, start: float, end: float,
                         scale: float, zoom: float, focus_x: float, focus_y: float,
                         split: str, log):
    """Split-screen path (split == "top"|"bottom"): the base clip's OWN
    footage for this [start,end] window fills one half, the insert
    (fit/zoomed/focused same as _fit_and_frame) fills the other, vstacked
    into a stream that already covers the FULL frame -- so it plugs into
    the exact same overlay(x=0,y=0,enable=between(...)) the caller
    already uses for every other entry, no special-casing downstream.
    `scale` is the INSERT's height fraction of the frame (0.5 = even
    split). Returns (stream, seam_y) -- seam_y is where the two halves
    meet, for _apply_title_card() to center on.
    """
    needed_duration = end - start
    insert_h = max(int(OUTPUT_HEIGHT * scale) // 2 * 2, 2)
    base_h = OUTPUT_HEIGHT - insert_h

    insert_stream = _trim_to_duration(source_path, needed_duration, log)
    insert_stream, _, _ = _crop_to_size(insert_stream, OUTPUT_WIDTH, insert_h, zoom, focus_x, focus_y)

    # Base half: the CLIP's own footage for this exact window -- ss/t
    # already gives exactly the right length at its own natural speed,
    # no duration-fitting needed. Always centered (zoom=1, focus=50/50)
    # -- it's your own footage, not something you're framing.
    base_stream = ffmpeg.input(str(base_path), ss=start, t=needed_duration).video
    base_stream, _, _ = _crop_to_size(base_stream, OUTPUT_WIDTH, base_h, 1.0, 50, 50)

    if split == "top":
        stacked = ffmpeg.filter([insert_stream, base_stream], "vstack")
        seam_y = insert_h
    else:  # "bottom"
        stacked = ffmpeg.filter([base_stream, insert_stream], "vstack")
        seam_y = base_h

    stacked = stacked.filter("setpts", f"PTS-STARTPTS+{start}/TB")
    return stacked, seam_y


def _apply_title_card(stream, title_line1: str, title_line2: str, title_citation: str,
                       center_y: float, job_dir: Path, log):
    """Chains one drawtext filter per non-empty title line onto `stream`,
    each with its own color, vertically stacked and centered on
    center_y -- the exact technique workers/countdown_renderer.py's
    overlay_countdown_hud() already uses for its multi-color HUD text,
    reused here instead of building out the never-finished
    title_image.py PNG-overlay path (see module docstring)."""
    lines = []
    if title_line1:
        lines.append((title_line1, ENHANCE_TITLE_LINE1_COLOR, ENHANCE_TITLE_LINE_FONTSIZE))
    if title_line2:
        lines.append((title_line2, ENHANCE_TITLE_LINE2_COLOR, ENHANCE_TITLE_LINE_FONTSIZE))
    if title_citation:
        lines.append((title_citation, ENHANCE_TITLE_CITATION_COLOR, ENHANCE_TITLE_CITATION_FONTSIZE))
    if not lines:
        return stream

    font_filename = font_utils.ensure_font_in_job_dir(TOPFIVE_FONT_CANDIDATES, job_dir, "enhance_title_font.ttf")

    line_gap = 14
    line_boxes = [size + 16 for _, _, size in lines]  # padding per line's box
    total_h = sum(line_boxes) + line_gap * (len(lines) - 1)
    y = center_y - total_h / 2

    for (text, color, size), box_h in zip(lines, line_boxes):
        stream = stream.filter(
            "drawtext", fontfile=font_filename, text=text, fontsize=size, fontcolor=color,
            x="(w-text_w)/2", y=int(y), box=1, boxcolor="black@0.75", boxborderw=12,
            borderw=2, bordercolor="black",
        )
        y += box_h + line_gap

    return stream


def apply_enhancements(clip: dict, entries: list[dict], job_dir: Path, output_path: Path, log) -> dict:
    """
    Returns {"success": True, "file_path": str, "applied": n, "skipped": [...]}
    or {"success": False, "message": "..."} (empty entries, every entry
    failed, or the ffmpeg pass itself failed). Never raises.
    """
    base_path = clip.get("original_file_path") or clip.get("file_path")
    if not base_path or not Path(base_path).exists():
        return {"success": False, "message": "this clip's original file is missing on disk"}

    if not entries:
        return {"success": False, "message": "no entries provided"}

    clip_duration = clip["end_seconds"] - clip["start_seconds"]

    overlays = []
    skipped = []
    for i, entry in enumerate(entries):
        start = max(0.0, float(entry.get("start_seconds", 0)))
        end = min(float(entry.get("end_seconds", 0)), clip_duration)
        if end <= start:
            skipped.append({"index": i, "reason": "start/end doesn't fall within the clip's own duration"})
            continue

        source_path = resolve_source(entry, job_dir, clip["id"], i, log)
        if source_path is None:
            skipped.append({"index": i, "reason": "source couldn't be resolved (bad URL or missing local file)"})
            continue

        split = str(entry.get("split") or "none").strip().lower()
        title_line1 = str(entry.get("title_line1") or "").strip()
        title_line2 = str(entry.get("title_line2") or "").strip()
        title_citation = str(entry.get("title_citation") or "").strip()

        try:
            scale = max(0.1, min(1.0, float(entry.get("scale", 1.0))))
            zoom = max(1.0, float(entry.get("zoom", 1.0)))
            focus_x = max(0.0, min(100.0, float(entry.get("focus_x", 50))))
            focus_y = max(0.0, min(100.0, float(entry.get("focus_y", 50))))

            if split in ("top", "bottom"):
                stream, title_center_y = _build_split_stream(
                    base_path, source_path, start, end, scale, zoom, focus_x, focus_y, split, log,
                )
                target_w, target_h = OUTPUT_WIDTH, OUTPUT_HEIGHT
            else:
                stream, target_w, target_h = _fit_and_frame(
                    source_path, end - start, scale, zoom, focus_x, focus_y, start, log,
                )
                title_center_y = OUTPUT_HEIGHT / 2

            if title_line1 or title_line2 or title_citation:
                stream = _apply_title_card(stream, title_line1, title_line2, title_citation, title_center_y, job_dir, log)
        except Exception as e:
            log(f"[enhance] WARNING: building overlay for entry {i} failed ({e}) -- skipping this entry")
            skipped.append({"index": i, "reason": str(e)})
            continue

        overlays.append({
            "stream": stream, "start": start, "end": end,
            "x": (OUTPUT_WIDTH - target_w) // 2, "y": (OUTPUT_HEIGHT - target_h) // 2,
        })

    if not overlays:
        reason = f" ({skipped[0]['reason']})" if len(skipped) == 1 else ""
        return {"success": False, "message": f"no entries could be applied{reason}"}

    base = ffmpeg.input(str(base_path))
    video = base.video
    for ov in overlays:
        video = ffmpeg.filter(
            [video, ov["stream"]], "overlay",
            x=ov["x"], y=ov["y"],
            enable=f"between(t,{ov['start']},{ov['end']})",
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
    log(f"[enhance] compositing {len(overlays)} insert(s) -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        return {"success": False, "message": f"ffmpeg failed compositing enhancements: {tail}"}

    log(f"[enhance] wrote {output_path}")
    return {"success": True, "file_path": str(output_path), "applied": len(overlays), "skipped": skipped}
