"""
workers/movie_renderer.py
----------------------------
Renders a "movie clip": the source frame is scaled to fit the output
width, with black bars filling whatever vertical space is left. A
MINIMUM bar size is enforced (MOVIE_MIN_BAR_FRACTION) so there's
always room for the title.

BAR SHRINKING (MOVIE_BAR_SHRINK): shrinks bars toward a target
fraction of their "natural" no-crop size by cropping some width off
the sides -- bounded, never below MOVIE_MIN_BAR_FRACTION's floor.

NOTE: we ALSO crop out the source's own PRE-EXISTING black bars (as
detected by cropdetect) first, unconditionally.

TITLE SIZING: _fit_title_fontsize() measures actual rendered text
width and shrinks/truncates to fit, since drawtext doesn't wrap or
constrain width on its own.

FONTS: title and caption fonts are now resolved via the shared
workers/font_utils.py (previously this file had its own private
_ensure_font_in_job_dir -- moved out so subtitles.py can use the same
logic for the caption font). The subtitles filter now passes
fontsdir="." so libass can find BOTH the title font (drawtext, which
takes a file path directly) and the caption font (subtitles/libass,
which needs a folder + the font's real family name) sitting in the
job directory -- previously fontsdir was never passed, meaning
subtitles.py's new custom caption font would have silently fallen
back to a system default rather than actually being used.
"""

import re
import subprocess
from pathlib import Path
import ffmpeg
from PIL import ImageFont

from config import (
    OUTPUT_WIDTH, OUTPUT_HEIGHT, WINDOWS_FONT_CANDIDATES,
    MOVIE_MIN_BAR_FRACTION, MOVIE_BAR_SHRINK, LOGO_PATH, LOGO_MAX_WIDTH,
)
from workers import font_utils

_TITLE_MAX_FONTSIZE = 56
_TITLE_MIN_FONTSIZE = 28
_TITLE_WIDTH_MARGIN = 80


def _fit_title_fontsize(text: str, font_path: Path, log) -> tuple[int, str]:
    available_width = OUTPUT_WIDTH - (2 * _TITLE_WIDTH_MARGIN)

    for size in range(_TITLE_MAX_FONTSIZE, _TITLE_MIN_FONTSIZE - 1, -2):
        font = ImageFont.truetype(str(font_path), size)
        text_width = font.getbbox(text)[2]
        if text_width <= available_width:
            if size < _TITLE_MAX_FONTSIZE:
                log(f"[render] title shrunk to fontsize {size} to fit frame width")
            return size, text

    font = ImageFont.truetype(str(font_path), _TITLE_MIN_FONTSIZE)
    truncated = text
    while truncated and font.getbbox(truncated + "...")[2] > available_width:
        truncated = truncated[:-1]
    truncated = (truncated + "...") if truncated != text else text
    log(f"[render] title truncated to fit at minimum fontsize {_TITLE_MIN_FONTSIZE}: \"{truncated}\"")
    return _TITLE_MIN_FONTSIZE, truncated


def _detect_real_content_box(source_path: Path, start: float, log) -> tuple[int, int, int, int]:
    log("[render] detecting real content boundaries (checking for pre-existing black bars)...")
    cmd = [
        "ffmpeg", "-ss", str(start), "-i", str(source_path), "-t", "8",
        "-vf", "cropdetect=24:16:0", "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)

    matches = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", result.stderr)
    if not matches:
        log("[render] cropdetect found nothing usable -- assuming no pre-existing bars")
        probe = ffmpeg.probe(str(source_path))
        vs = next(s for s in probe["streams"] if s["codec_type"] == "video")
        return int(vs["width"]), int(vs["height"]), 0, 0

    w, h, x, y = (int(v) for v in matches[-1])
    log(f"[render] detected real content box: {w}x{h} at offset ({x},{y})")
    return w, h, x, y


def _compute_layout(src_w: int, src_h: int, content_x: int, content_y: int, log) -> dict:
    natural_scaled_h = int(OUTPUT_WIDTH * src_h / src_w)
    natural_bar_height = (OUTPUT_HEIGHT - natural_scaled_h) // 2
    min_bar_height = int(OUTPUT_HEIGHT * MOVIE_MIN_BAR_FRACTION)

    if natural_bar_height < min_bar_height:
        available_video_height = OUTPUT_HEIGHT - (min_bar_height * 2)
        scaled_h = available_video_height
        scaled_w = int(available_video_height * src_w / src_h)
        bar_height = min_bar_height
        crop_w, crop_h, crop_x, crop_y = src_w, src_h, content_x, content_y

    elif MOVIE_BAR_SHRINK >= 1.0:
        scaled_w, scaled_h = OUTPUT_WIDTH, natural_scaled_h
        bar_height = natural_bar_height
        crop_w, crop_h, crop_x, crop_y = src_w, src_h, content_x, content_y

    else:
        target_bar_height = max(int(natural_bar_height * MOVIE_BAR_SHRINK), min_bar_height)
        target_scaled_h = OUTPUT_HEIGHT - (2 * target_bar_height)

        new_crop_w = int(src_h * OUTPUT_WIDTH / target_scaled_h)
        new_crop_w = min(new_crop_w, src_w)
        new_crop_w -= new_crop_w % 2

        if new_crop_w >= src_w:
            scaled_w, scaled_h = OUTPUT_WIDTH, natural_scaled_h
            bar_height = natural_bar_height
            crop_w, crop_h, crop_x, crop_y = src_w, src_h, content_x, content_y
        else:
            crop_w, crop_h = new_crop_w, src_h
            crop_x = content_x + (src_w - new_crop_w) // 2
            crop_y = content_y
            scaled_w, scaled_h = OUTPUT_WIDTH, target_scaled_h
            bar_height = target_bar_height
            log(f"[render] shrinking bars via MOVIE_BAR_SHRINK={MOVIE_BAR_SHRINK}: "
                f"natural bar {natural_bar_height}px -> target {target_bar_height}px "
                f"(cropping content width {src_w}px -> {new_crop_w}px)")

    scaled_w -= scaled_w % 2
    scaled_h -= scaled_h % 2
    x_offset = (OUTPUT_WIDTH - scaled_w) // 2

    return {
        "crop_w": crop_w, "crop_h": crop_h, "crop_x": crop_x, "crop_y": crop_y,
        "scaled_w": scaled_w, "scaled_h": scaled_h,
        "bar_height": bar_height, "x_offset": x_offset,
    }


def render_movie_clip(source_path: Path, start: float, end: float,
                       ass_path: Path, title: str, output_path: Path, log) -> Path:
    duration = end - start
    job_dir = ass_path.parent
    log(f"[render] rendering movie clip {start:.0f}s-{end:.0f}s (bar shrink={MOVIE_BAR_SHRINK})")
    log(f"[render] title text: \"{title}\"")

    src_w, src_h, content_x, content_y = _detect_real_content_box(source_path, start, log)
    layout = _compute_layout(src_w, src_h, content_x, content_y, log)

    title_font_filename = font_utils.ensure_font_in_job_dir(WINDOWS_FONT_CANDIDATES, job_dir, "title_font.ttf")
    fontsize, title = _fit_title_fontsize(title, job_dir / title_font_filename, log)

    input_stream = ffmpeg.input(str(source_path), ss=start, t=duration)

    video = (
        input_stream.video
        .filter("crop", layout["crop_w"], layout["crop_h"], layout["crop_x"], layout["crop_y"])
        .filter("scale", layout["scaled_w"], layout["scaled_h"])
        .filter("pad", OUTPUT_WIDTH, OUTPUT_HEIGHT, layout["x_offset"], layout["bar_height"], color="black")
        .filter(
            "drawtext",
            fontfile=title_font_filename,
            text=title,
            fontsize=fontsize,
            fontcolor="white",
            x="(w-text_w)/2",
            y=max(20, layout["bar_height"] // 2 - 28),
            box=1,
            boxcolor="black@0.5",
            boxborderw=10,
        )
        # fontsdir="." lets libass find BOTH title_font.ttf and
        # caption_font.ttf sitting in job_dir (cwd during the
        # subprocess.run below) -- without this, the .ass file's
        # Fontname would silently fail to match and libass would fall
        # back to whatever default font is installed, ignoring
        # subtitles.py's font entirely.
        .filter("subtitles", ass_path.name, fontsdir=".")
    )

    if LOGO_PATH.exists():
        log(f"[render] compositing logo from {LOGO_PATH.name}")
        logo_input = ffmpeg.input(str(LOGO_PATH))
        logo_scaled = logo_input.filter("scale", LOGO_MAX_WIDTH, -1)
        video = ffmpeg.filter(
            [video, logo_scaled], "overlay",
            x="W-w-20", y=f"H-{layout['bar_height']}+({layout['bar_height']}-h)/2",
        )

    audio = ffmpeg.input(str(source_path), ss=start, t=duration).audio

    output_stream = (
        ffmpeg
        .output(
            video, audio, str(output_path),
            vcodec="libx264", acodec="aac", preset="veryfast", crf=23, movflags="+faststart",
        )
        .overwrite_output()
    )

    cmd = ffmpeg.compile(output_stream, overwrite_output=True)
    log(f"[render] encoding movie clip -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed rendering movie clip {output_path.name}:\n{tail}")

    log(f"[render] wrote {output_path}")
    return output_path