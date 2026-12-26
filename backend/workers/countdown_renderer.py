"""
workers/countdown_renderer.py
---------------------------------
Topfive-pipeline-only rendering: burns a PERSISTENT on-screen HUD (a
3-line title + a left-side countdown list) onto each already-rendered
moment clip, and concatenates the results into one final video.

NO MORE TITLE CARDS (this revision): the previous design showed a
solid-background "#5" card before each clip. Per direct user feedback
("my videos are supposed to look like [a real Top-5-style short]"),
real examples of this format keep the title and countdown list visible
THE WHOLE TIME, overlaid on the actual footage, not as separate
interstitial screens -- so the title/list here get burned onto every
segment via overlay_countdown_hud() instead of ever being their own
video segment. This also directly serves the total-runtime budget: no
title-card segments means no time spent on anything that isn't a real
moment (see config.TOPFIVE_CLIP_MIN_SECONDS / TOPFIVE_CLIP_MAX_SECONDS /
TOPFIVE_MAX_TOTAL_SECONDS).

NARRATION IS OPTIONAL: `narration_audio_path` may be None (voice_engine
== "none") -- in that case the clip's own original audio plays
untouched. When present, it's mixed UNDER/OVER the clip's own audio
(amix, original ducked) rather than replacing it, so on-clip reactions
stay audible.

CONCAT: unchanged pattern from before -- every segment already carries
its own audio, so this uses ffmpeg-python's documented combined v+a
concat idiom (alternate ['v']/['a'] streams into concat(v=1, a=1), pull
the two outputs off `.node`), with SAR forced to 1:1 on every segment
first (clip footage inherits the source video's own SAR, which is
usually not 1:1 -- concat requires every input's video parameters to
match exactly).
"""

import subprocess
from pathlib import Path
import ffmpeg

from config import (
    OUTPUT_WIDTH, OUTPUT_HEIGHT, TOPFIVE_FONT_CANDIDATES,
    TOPFIVE_TITLE_RANK_LABEL_COLOR, TOPFIVE_TITLE_HIGHLIGHT_COLOR, TOPFIVE_TITLE_NORMAL_COLOR,
    TOPFIVE_RANK_COLORS, TOPFIVE_RANK_ACTIVE_FONTSIZE, TOPFIVE_RANK_INACTIVE_FONTSIZE,
)
from workers import font_utils

_TITLE_FONTSIZE = 58
_TITLE_LINE_Y = [50, 122, 194]  # top, middle (highlighted), bottom
_LIST_LEFT_X = 40
_LIST_TOP_Y = 560
_LIST_SLOT_HEIGHT = 185


def _run(output_stream, job_dir: Path, output_path: Path, log, what: str):
    cmd = ffmpeg.compile(output_stream, overwrite_output=True)
    log(f"[countdown-render] {what} -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)
    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed while {what} ({output_path.name}):\n{tail}")
    log(f"[countdown-render] wrote {output_path}")
    return output_path


def overlay_countdown_hud(clip_path: Path, rank: int, total_ranks: int, topic: str,
                           narration_audio_path: Path | None,
                           output_path: Path, job_dir: Path, log) -> Path:
    """
    Burns the persistent title ("TOP {total_ranks}" / topic (highlighted)
    / "MOMENTS") and a left-side countdown list (1..total_ranks, this
    segment's own `rank` drawn larger/emphasized) onto `clip_path`.
    Mixes `narration_audio_path` under the clip's own audio if given,
    otherwise leaves the clip's audio untouched.
    """
    font_filename = font_utils.ensure_font_in_job_dir(TOPFIVE_FONT_CANDIDATES, job_dir, "countdown_font.ttf")

    video_input = ffmpeg.input(str(clip_path))
    video = video_input.video

    # "TOP {n}" in yellow, the topic in blue, "MOMENTS" in white -- matches
    # a real "Ranking Top 5 ___ Moments" short's title coloring.
    title_lines = [f"TOP {total_ranks}", topic.upper(), "MOMENTS"]
    title_colors = [TOPFIVE_TITLE_RANK_LABEL_COLOR, TOPFIVE_TITLE_HIGHLIGHT_COLOR, TOPFIVE_TITLE_NORMAL_COLOR]
    for text, color, y in zip(title_lines, title_colors, _TITLE_LINE_Y):
        video = video.filter(
            "drawtext",
            fontfile=font_filename,
            text=text,
            fontsize=_TITLE_FONTSIZE,
            fontcolor=color,
            x="(w-text_w)/2",
            y=y,
            box=1,
            boxcolor="black@0.6",
            boxborderw=14,
            borderw=3,
            bordercolor="black",
        )

    for i in range(1, total_ranks + 1):
        is_active = i == rank
        video = video.filter(
            "drawtext",
            fontfile=font_filename,
            text=f"{i}.",
            fontsize=TOPFIVE_RANK_ACTIVE_FONTSIZE if is_active else TOPFIVE_RANK_INACTIVE_FONTSIZE,
            fontcolor=TOPFIVE_RANK_COLORS[i - 1] if (i - 1) < len(TOPFIVE_RANK_COLORS) else "white",
            x=_LIST_LEFT_X,
            y=_LIST_TOP_Y + (i - 1) * _LIST_SLOT_HEIGHT,
            alpha=1.0 if is_active else 0.55,
            borderw=6,
            bordercolor="black",
        )

    if narration_audio_path is not None:
        narration_input = ffmpeg.input(str(narration_audio_path)).audio
        original_audio = video_input.audio.filter("volume", "0.5")
        narration_audio = narration_input.filter("volume", "1.4")
        # duration="first" caps the mix to the CLIP's own length (first
        # input) -- narration is written short enough to fit, but this
        # guarantees a longer line never drags the segment out.
        audio = ffmpeg.filter([original_audio, narration_audio], "amix", inputs=2, duration="first", dropout_transition=0)
    else:
        audio = video_input.audio

    output_stream = (
        ffmpeg
        .output(
            video, audio, str(output_path),
            vcodec="libx264", acodec="aac", preset="veryfast", crf=23,
            movflags="+faststart",
        )
        .overwrite_output()
    )
    return _run(output_stream, job_dir, output_path, log, f"overlaying HUD for #{rank}")


def concat_countdown_segments(segments: list[Path], output_path: Path, job_dir: Path, log) -> Path:
    """
    Concatenates the HUD-overlaid moment clips (already in final
    playback order) into one video, carrying each segment's own audio
    straight through.
    """
    log(f"[countdown-render] concatenating {len(segments)} segment(s) into the final video...")

    inputs = [ffmpeg.input(str(p)) for p in segments]
    concat_args = []
    for inp in inputs:
        concat_args.append(inp["v"].filter("setsar", "1"))
        concat_args.append(inp["a"])

    joined = ffmpeg.concat(*concat_args, v=1, a=1).node
    video, audio = joined[0], joined[1]

    output_stream = (
        ffmpeg
        .output(
            video, audio, str(output_path),
            vcodec="libx264", acodec="aac", preset="veryfast", crf=23,
            movflags="+faststart",
        )
        .overwrite_output()
    )
    return _run(output_stream, job_dir, output_path, log, "concatenating final countdown video")
