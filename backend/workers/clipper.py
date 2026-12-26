"""
workers/clipper.py
--------------------
Stage D: turn (source video, [start,end], subtitle file) into a final
vertical, captioned MP4 -- now with face-aware cropping: the 9:16 crop
position follows where the talking face actually is, hard-cutting to a
new position when the shot changes (see workers/face_tracker.py for
the detection logic).

HOW THE FACE-AWARE CROP IS BUILT: face_tracker.py returns a list of
"shots" -- time ranges that each get ONE fixed crop position. For each
shot, we trim that time range out of the source, crop it at that
shot's position, and scale it -- exactly like the old single-crop
version did for the whole clip. The shots are then concatenated back
together in order. A shot boundary is therefore a genuine hard cut in
the output video: frame N is cropped one way, frame N+1 (the first
frame of the next shot) is cropped a different way, with no
transition -- which is exactly "cut to the new position," not a pan.

The audio track is NOT split into shots -- it's trimmed once across
the whole [start, end] range, since audio doesn't have a "crop
position" to jump between; only concatenating it back together with
itself would risk audible seams at shot boundaries for no benefit.

CAPTION FONT (NEW): the subtitles filter now passes fontsdir="." so
libass can find the custom caption font (workers/subtitles.py, via
font_utils.py) sitting in the job directory (cwd during the
subprocess.run below). Without this, subtitles.py's font selection
would silently fall back to whatever default font is installed,
regardless of what CAPTION_FONT_CANDIDATES resolves to -- same fix
already applied to movie_renderer.py.

BLURRED LETTERBOX MODE (opt-in via blurred_letterbox=True, used by
topfive_pipeline.py): instead of face-tracked crop-fill (which always
cuts off the left/right edges of the source frame), shows the source
frame at `zoom` (default 1.0 == the full frame, nothing cropped) with
a blurred/darkened, cropped-to-fill copy of the same frame behind it
filling the empty space above/below. `zoom` > 1.0, centered on
`focus_x_ratio`, crops in on the sides for a bigger/punchier subject --
topfive_pipeline.py gets this pair from workers/zoom_agent.py, which
picks the largest zoom that keeps the detected face safely in frame
across the WHOLE clip rather than a fixed amount that could crop
someone out entirely. This still skips face_tracker's shot-by-shot
concat (a single zoom/focus for the whole clip, not per-shot hard
cuts, keeps the format's continuous feel). Regular clips (pipeline.py)
are unaffected -- they keep calling render_clip with the default
blurred_letterbox=False.

--------------------------------------------------------------------
A NOTE ON THE WINDOWS SUBTITLES-PATH PROBLEM (unchanged from before):
FFmpeg's subtitles filter needs a bare filename, not an absolute path,
on Windows -- see the detailed explanation in this file's git history
/ earlier chat messages. We run ffmpeg with cwd set to the job folder
and pass ass_path.name, not str(ass_path).
--------------------------------------------------------------------
"""

import subprocess
from pathlib import Path
import ffmpeg

from config import (
    OUTPUT_WIDTH, OUTPUT_HEIGHT, OUTPUT_FPS, TOPFIVE_LETTERBOX_BLUR_SIGMA, TOPFIVE_LETTERBOX_DARKEN,
)
from workers import face_tracker


def _has_audio_stream(source_path: Path) -> bool:
    """Does this file carry an audio track at all?

    Asked because a source with no audio cannot be mapped with 0:a --
    ffmpeg treats an unmatched stream map as a fatal error rather than
    a no-op. Failing to probe is treated as "no audio", so the silence
    substitution runs and the render still succeeds; guessing "yes"
    would reintroduce the crash this exists to prevent.
    """
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(source_path)],
            capture_output=True, timeout=30,
        )
    except Exception:
        return False
    return result.returncode == 0 and b"audio" in result.stdout


def _build_blurred_letterbox_video(source_path: Path, start: float, duration: float,
                                    zoom: float = 1.0, focus_x_ratio: float = 0.5):
    """Full source frame, fit to width * zoom, blurred/darkened crop-fill
    copy behind it filling the empty top/bottom space. `zoom == 1.0`
    (the default, and the ONLY behavior before this parameter existed)
    means nothing is cropped -- the whole frame is visible. `zoom > 1.0`
    crops in on the sides, centered at `focus_x_ratio` (0.0-1.0, a
    fraction of frame width) -- see workers/zoom_agent.py for how that
    pair gets picked so it doesn't crop the actual subject out of
    frame."""
    stream = ffmpeg.input(str(source_path), ss=start, t=duration).video

    background = (
        stream
        .filter("scale", OUTPUT_WIDTH, OUTPUT_HEIGHT, force_original_aspect_ratio="increase")
        .filter("crop", OUTPUT_WIDTH, OUTPUT_HEIGHT)
        .filter("gblur", sigma=TOPFIVE_LETTERBOX_BLUR_SIGMA)
        .filter("eq", brightness=-TOPFIVE_LETTERBOX_DARKEN)
    )

    # Even width -- libx264 requires it, and this keeps zoom==1.0
    # producing the exact same scaled_w (== OUTPUT_WIDTH) as before.
    scaled_w = int(round(OUTPUT_WIDTH * zoom / 2) * 2)
    foreground = stream.filter("scale", scaled_w, -2)
    if zoom > 1.0:
        x_offset = int(focus_x_ratio * scaled_w - OUTPUT_WIDTH / 2)
        x_offset = max(0, min(x_offset, scaled_w - OUTPUT_WIDTH))
        foreground = foreground.filter("crop", OUTPUT_WIDTH, "ih", x_offset, 0)

    return ffmpeg.filter([background, foreground], "overlay", x=0, y="(H-h)/2")


def render_clip(source_path: Path, start: float, end: float,
                 ass_path: Path, output_path: Path, log,
                 blurred_letterbox: bool = False,
                 zoom: float = 1.0, focus_x_ratio: float = 0.5) -> Path:
    duration = end - start

    if blurred_letterbox:
        log(f"[render] fitting full frame {start:.0f}s-{end:.0f}s -> vertical 9:16 "
            f"(blurred letterbox, zoom={zoom:.2f})")
        video = _build_blurred_letterbox_video(source_path, start, duration, zoom, focus_x_ratio)
    else:
        log(f"[render] cropping+trimming {start:.0f}s-{end:.0f}s -> vertical 9:16")

        probe = ffmpeg.probe(str(source_path))
        video_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
        src_w, src_h = int(video_stream["width"]), int(video_stream["height"])

        target_w = int(src_h * OUTPUT_WIDTH / OUTPUT_HEIGHT)
        target_w = min(target_w, src_w)

        # --- Figure out where the face is through this clip, shot by shot ---
        shots = face_tracker.detect_shot_crops(source_path, start, end, log)

        # --- Build one cropped+scaled video segment per shot ---
        video_segments = []
        for shot in shots:
            shot_duration = shot["end"] - shot["start"]
            if shot_duration <= 0.05:  # skip degenerate zero-length shots
                continue

            # Convert the face's relative position (0.0-1.0 across the
            # FULL source frame) into a pixel crop x-offset, then clamp so
            # the crop box never runs off either edge of the frame.
            center_x_px = shot["center_x_ratio"] * src_w
            x_offset = int(center_x_px - target_w / 2)
            x_offset = max(0, min(x_offset, src_w - target_w))

            shot_input = ffmpeg.input(str(source_path), ss=shot["start"], t=shot_duration)
            shot_video = (
                shot_input.video
                .filter("crop", target_w, src_h, x_offset, 0)
                .filter("scale", OUTPUT_WIDTH, OUTPUT_HEIGHT)
            )
            video_segments.append(shot_video)

        # Single shot (the common case for a short talking-head clip with
        # no camera cuts, or the "no face detected" fallback) doesn't need
        # concatenation at all -- skip it rather than feeding a 1-input
        # concat filter, which is unnecessary complexity for no benefit.
        if len(video_segments) == 1:
            video = video_segments[0]
        else:
            video = ffmpeg.concat(*video_segments, v=1, a=0)

    # fontsdir="." -- see module docstring: without this, the custom
    # caption font from subtitles.py silently fails to load and libass
    # falls back to a system default instead.
    video = video.filter("subtitles", ass_path.name, fontsdir=".")

    # Audio spans the whole clip continuously -- see module docstring
    # for why it isn't split into per-shot pieces like the video is.
    #
    # SILENT SOURCES. Reddit posts frequently carry no audio track at
    # all. Mapping 0:a on one of those makes ffmpeg abort with
    # "Stream map '' matches no streams", which killed an entire job at
    # the second of three clips -- every download and render already
    # completed was thrown away because one source happened to be silent.
    #
    # Synthesised silence rather than a video-only output: everything
    # downstream (the concat, the Remotion compositor, the music mixer)
    # assumes a uniform stream layout, so a clip missing its audio
    # stream would only move the failure further along.
    if _has_audio_stream(source_path):
        audio = ffmpeg.input(str(source_path), ss=start, t=duration).audio
    else:
        log(f"[render] {source_path.name} has no audio track -- substituting silence")
        audio = ffmpeg.input(
            "anullsrc=channel_layout=stereo:sample_rate=44100", f="lavfi", t=duration
        ).audio

    output_stream = (
        ffmpeg
        .output(
            video, audio, str(output_path),
            vcodec="libx264",
            acodec="aac",
            preset="veryfast",
            crf=23,
            movflags="+faststart",
            # KEYFRAME DENSITY (g/keyint_min): libx264 defaults to a GOP
            # of 250 frames, and every clip this function produces is
            # shorter than that -- so each one ended up with exactly ONE
            # keyframe, at frame 0. Nothing downstream can then seek
            # inside a clip: the browser <Video> element snapped back to
            # the last decodable frame about once a second, and
            # Remotion's FFmpeg compositor failed outright with "No
            # frame found at position N" (see its
            # /troubleshooting/no-frame-found-at-position). A keyframe
            # roughly every 25 frames (~1s) makes these clips genuinely
            # seekable for any consumer, at a small size cost.
            # CONSTANT FRAME RATE at one fixed rate for every clip.
            # Since topfive_pipeline.py started sourcing each ranked
            # moment from a DIFFERENT video, clips arrived at whatever
            # rate their own source used (24, 25 and 29.97 fps all in
            # one job). A single composition cannot honour three rates
            # at once, and the resulting timestamp mismatch made
            # Remotion's compositor request frames that do not exist
            # ("No frame found at position N"). Forcing CFR here
            # normalises every clip to the same regular timebase before
            # anything downstream has to line them up.
            r=OUTPUT_FPS,
            vsync="cfr",
            # ALL-INTRA (g=1: every frame a keyframe). Not an
            # optimisation -- a correctness requirement for the Remotion
            # renderer, which seeks to an exact frame for every frame it
            # draws. A seek that lands between keyframes resolves to the
            # PRECEDING keyframe, so any GOP > 1 makes the picture jump
            # backwards at exactly the keyframe interval. That was
            # observable directly: g=250 (libx264's default, longer than
            # a whole clip) snapped back once a second-ish, and g=30
            # snapped back once per second precisely, because the
            # interval WAS one second. Only g=1 makes every frame
            # independently seekable. Costs file size on these short
            # intermediate clips, which never leave the machine.
            **{"g": 1, "keyint_min": 1, "sc_threshold": 0},
        )
        .overwrite_output()
    )

    job_dir = ass_path.parent
    cmd = ffmpeg.compile(output_stream, overwrite_output=True)

    log(f"[render] encoding final clip -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed while rendering {output_path.name}:\n{tail}")

    log(f"[render] wrote {output_path}")
    return output_path