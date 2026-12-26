"""
workers/music_mixer.py
-------------------------
Adds a background music track under an ALREADY-RENDERED clip's
existing audio, as a final pass.

VIBE CLASSIFICATION (this revision): apply_background_music() now
takes the clip's transcript text and runs it through
music_vibe_agent.classify_vibe() BEFORE picking a track, so the chosen
music actually matches the clip's tone (Story/Emotional/Energetic/
etc.) instead of picking randomly across the whole library.

VIBE OVERRIDE (NEW): pass `vibe_override` to skip classification
entirely and go straight to that vibe/folder -- used by
topfive_pipeline.py, which wants a fixed soundtrack style
(config.TOPFIVE_MUSIC_VIBE) for every Top 5 video rather than a
per-clip vibe match.

MIXING APPROACH: unchanged -- amix with the music turned down via a
fixed `volume` attenuation, faded in/out.

GRACEFUL DEGRADATION: unchanged -- any failure anywhere in this chain
(classification, folder lookup, ffmpeg) returns the ORIGINAL video
path, never raises.
"""

import subprocess
from pathlib import Path
import ffmpeg

from config import MUSIC_VOLUME_DB, MUSIC_FADE_SECONDS
from workers import music_library, music_vibe_agent


def _probe_duration(path: Path) -> float:
    try:
        probe = ffmpeg.probe(str(path))
        return float(probe["format"]["duration"])
    except Exception:
        return 0.0


def apply_background_music(video_path: Path, transcript_text: str,
                            output_path: Path, job_dir: Path, log,
                            vibe_override: str | None = None) -> Path:
    """
    Returns `output_path` on success, or the ORIGINAL `video_path`
    unchanged if music couldn't be added for any reason.

    `transcript_text` is the clip's own spoken words (plain text,
    joined) -- used to classify the vibe before picking a track, UNLESS
    `vibe_override` is given, in which case classification is skipped
    entirely and that vibe/folder is used directly.
    """
    if vibe_override:
        log(f"[music] using fixed vibe \"{vibe_override}\" (classification skipped)")
        vibe = vibe_override
    else:
        vibe = music_vibe_agent.classify_vibe(transcript_text, log)
    track = music_library.pick_local_track(vibe, log)
    if track is None:
        return video_path

    music_path = track["audio_path"]

    video_duration = _probe_duration(video_path)
    if video_duration <= 0:
        log("[music] couldn't determine video duration -- skipping music")
        return video_path

    try:
        video_input = ffmpeg.input(str(video_path))

        music_stream = (
            ffmpeg.input(str(music_path), stream_loop=-1)
            .audio
            .filter("atrim", duration=video_duration)
            .filter("asetpts", "PTS-STARTPTS")
            .filter("volume", f"{MUSIC_VOLUME_DB}dB")
            .filter("afade", type="in", start_time=0, duration=MUSIC_FADE_SECONDS)
            .filter("afade", type="out",
                    start_time=max(video_duration - MUSIC_FADE_SECONDS, 0),
                    duration=MUSIC_FADE_SECONDS)
        )

        mixed_audio = ffmpeg.filter(
            [video_input.audio, music_stream], "amix",
            inputs=2, duration="first", dropout_transition=0,
        )

        output_stream = (
            ffmpeg
            .output(
                video_input.video, mixed_audio, str(output_path),
                vcodec="copy", acodec="aac", movflags="+faststart",
            )
            .overwrite_output()
        )

        cmd = ffmpeg.compile(output_stream, overwrite_output=True)
        log(f"[music] mixing \"{track['name']}\" ({track['vibe']}) under the clip's audio...")
        result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)

        if result.returncode != 0:
            stderr_text = result.stderr.decode(errors="replace")
            tail = "\n".join(stderr_text.strip().splitlines()[-15:])
            log(f"[music] WARNING: ffmpeg failed mixing music, using clip without music:\n{tail}")
            return video_path

        log(f"[music] wrote {output_path}")
        return output_path

    except Exception as e:
        log(f"[music] WARNING: mixing failed ({e}), using clip without music")
        return video_path



def apply_ranking_bgm(
    video_path: Path,
    output_path: Path,
    job_dir: Path,
    log,
    cutoff_at_seconds: float | None = None,
) -> Path:
    """Mixes `sfx/QKThr.mp3` (trimmed from 0.87s offset) under a Ranking Short,
    automatically cutting the music off at `cutoff_at_seconds` (when Rank #1 starts)
    so the #1 climax plays with clean focus, matching Bilal's CapCut projects.
    """
    from config import BASE_DIR
    qkthr_path = BASE_DIR / "backend" / "sfx" / "QKThr.mp3"
    if not qkthr_path.exists():
        log(f"[music] QKThr.mp3 not found at {qkthr_path} -- falling back to library BGM")
        return apply_background_music(video_path, "ranking", output_path, job_dir, log, vibe_override="Energetic")

    video_duration = _probe_duration(video_path)
    if video_duration <= 0:
        return video_path

    bgm_duration = (
        min(float(cutoff_at_seconds), video_duration)
        if (cutoff_at_seconds and cutoff_at_seconds > 1.0)
        else video_duration
    )

    try:
        video_input = ffmpeg.input(str(video_path))
        music_stream = (
            ffmpeg.input(str(qkthr_path), stream_loop=-1)
            .audio
            .filter("atrim", start=0.87, duration=bgm_duration)
            .filter("asetpts", "PTS-STARTPTS")
            .filter("volume", 0.65)
            .filter("apad", whole_dur=video_duration)
        )

        mixed_audio = ffmpeg.filter(
            [video_input.audio, music_stream],
            "amix",
            inputs=2,
            duration="first",
            dropout_transition=0,
            normalize=0,
        )

        output_stream = (
            ffmpeg.output(
                video_input.video,
                mixed_audio,
                str(output_path),
                vcodec="copy",
                acodec="aac",
                movflags="+faststart",
            )
            .overwrite_output()
        )
        cmd = ffmpeg.compile(output_stream, overwrite_output=True)
        log(f"[music] mixing QKThr.mp3 (+0.87s offset, cutoff at {bgm_duration:.2f}s for #1)...")
        result = subprocess.run(cmd, cwd=str(job_dir), capture_output=True)
        if result.returncode != 0:
            tail = "\n".join(result.stderr.decode(errors="replace").strip().splitlines()[-15:])
            log(f"[music] WARNING: QKThr mix failed, keeping original:\n{tail}")
            return video_path
        return output_path
    except Exception as e:
        log(f"[music] WARNING: QKThr mix error ({e}), keeping original")
        return video_path
