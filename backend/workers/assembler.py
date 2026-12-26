"""
workers/assembler.py
-----------------------
Stage 5 (final): combine background stock clips + the TTS voiceover +
synced burned-in captions into one finished vertical video.

THE CLEVER REUSE HERE: to caption the voiceover, we need to know when
each word is spoken. We already have a tool that produces exactly
that -- faster-whisper, from the ORIGINAL clipping pipeline (see
workers/transcriber.py). We run it on the voiceover WAV we just
generated. It's slightly circular (transcribing speech that came from
text) but it's the simplest way to get accurate word-level timestamps
without writing new code, and workers/subtitles.py works unmodified.

VIDEO ASSEMBLY APPROACH: each background clip is trimmed to an equal
share of the voiceover's total duration, cropped/scaled to vertical
9:16, and concatenated in sequence.
"""

import subprocess
from pathlib import Path
import ffmpeg

from config import OUTPUT_WIDTH, OUTPUT_HEIGHT
from workers import transcriber
from workers.subtitles import generate_ass


def _crop_and_scale_to_vertical(input_stream, probe_path: Path):
    probe = ffmpeg.probe(str(probe_path))
    video_stream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    src_w, src_h = int(video_stream["width"]), int(video_stream["height"])

    target_w = int(src_h * OUTPUT_WIDTH / OUTPUT_HEIGHT)
    target_w = min(target_w, src_w)
    x_offset = (src_w - target_w) // 2

    return (
        input_stream.video
        .filter("crop", target_w, src_h, x_offset, 0)
        .filter("scale", OUTPUT_WIDTH, OUTPUT_HEIGHT)
    )


def assemble_video(voiceover_path: Path, background_clips: list[Path],
                    output_path: Path, log) -> Path:
    job_dir = voiceover_path.parent

    voice_probe = ffmpeg.probe(str(voiceover_path))
    voice_duration = float(voice_probe["format"]["duration"])
    log(f"[assemble] voiceover is {voice_duration:.1f}s, assembling background from {len(background_clips)} clips")

    words = transcriber.transcribe(voiceover_path, log)

    ass_path = job_dir / "captions.ass"
    generate_ass(words, clip_start=0, clip_end=voice_duration, output_path=ass_path,
                 width=OUTPUT_WIDTH, height=OUTPUT_HEIGHT)

    per_clip_duration = voice_duration / len(background_clips)
    video_segments = []
    for clip_path in background_clips:
        trimmed = ffmpeg.input(str(clip_path), t=per_clip_duration)
        video_segments.append(_crop_and_scale_to_vertical(trimmed, clip_path))

    concatenated_video = ffmpeg.concat(*video_segments, v=1, a=0)
    captioned_video = concatenated_video.filter("subtitles", ass_path.name)
    voiceover_audio = ffmpeg.input(str(voiceover_path)).audio

    output_stream = (
        ffmpeg
        .output(
            captioned_video, voiceover_audio, str(output_path),
            vcodec="libx264",
            acodec="aac",
            preset="veryfast",
            crf=23,
            shortest=None,
            movflags="+faststart",
        )
        .overwrite_output()
    )

    cmd = ffmpeg.compile(output_stream, overwrite_output=True)

    log(f"[assemble] encoding final video -> {output_path.name}")
    result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

    if result.returncode != 0:
        stderr_text = result.stderr.decode(errors="replace")
        tail = "\n".join(stderr_text.strip().splitlines()[-20:])
        raise RuntimeError(f"ffmpeg failed while assembling {output_path.name}:\n{tail}")

    log(f"[assemble] wrote {output_path}")
    return output_path