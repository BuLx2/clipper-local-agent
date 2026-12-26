"""
workers/audio_energy.py
--------------------------
Computes a volume-over-time profile for the source video, used as a
second signal (alongside speech density) for picking clip-worthy
moments.

Also locates the single strongest ONSET inside a window
(find_transient_peak) -- a different question from the profile above,
and the one the countdown pipeline needs. See that function's docstring.
"""

import subprocess
import tempfile
import uuid
import wave
from pathlib import Path

import numpy as np

from config import ENERGY_WINDOW_SECONDS, PEAK_WINDOW_SECONDS, PEAK_MIN_RISE_RATIO


def _extract_mono_wav(source_path: Path) -> Path:
    tmp_path = Path(tempfile.gettempdir()) / f"energy_{source_path.stem}.wav"
    cmd = ["ffmpeg", "-y", "-i", str(source_path), "-ac", "1", "-ar", "16000", "-vn", str(tmp_path)]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed extracting audio for energy analysis: {result.stderr.decode(errors='replace')[-500:]}")
    return tmp_path


def compute_energy_profile(source_path: Path, log) -> list[tuple[float, float]]:
    log("[analyze] extracting audio energy profile...")
    wav_path = _extract_mono_wav(source_path)
    try:
        with wave.open(str(wav_path), "rb") as wf:
            sample_rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())

        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        window_samples = int(sample_rate * ENERGY_WINDOW_SECONDS)

        profile = []
        for i in range(0, len(samples), window_samples):
            chunk = samples[i:i + window_samples]
            if len(chunk) == 0:
                continue
            rms = float(np.sqrt(np.mean(chunk ** 2)))
            timestamp = i / sample_rate
            profile.append((timestamp, rms))

        log(f"[analyze] energy profile: {len(profile)} samples")
        return profile
    finally:
        wav_path.unlink(missing_ok=True)


def _extract_window_wav(source_path: Path, start: float, duration: float) -> Path:
    """Just [start, start+duration) as mono 16k wav.

    -ss BEFORE -i is the fast-seek form: ffmpeg jumps in the container
    rather than decoding from zero. On the hour-long compilations the
    YouTube sourcing path produces, decoding from the top for every
    segment would dominate the whole job's runtime.

    The temp name carries a uuid, NOT the source stem like
    _extract_mono_wav does -- several segments routinely come from the
    SAME source file, and a stem-based name would have them all writing
    and unlinking one shared path.
    """
    tmp_path = Path(tempfile.gettempdir()) / f"peak_{uuid.uuid4().hex}.wav"
    cmd = [
        "ffmpeg", "-y", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
        "-i", str(source_path), "-ac", "1", "-ar", "16000", "-vn", str(tmp_path),
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0 or not tmp_path.exists():
        raise RuntimeError(
            f"ffmpeg failed extracting peak window: "
            f"{result.stderr.decode(errors='replace')[-300:]}"
        )
    return tmp_path


def find_transient_peak(source_path: Path, start: float, end: float, log) -> float | None:
    """Absolute timestamp of the strongest ONSET inside [start, end), or
    None if there isn't a clear one.

    WHY A RISE AND NOT A LEVEL: compute_energy_profile above answers
    "how loud is this stretch", which is the right question for podcast
    clipping -- a sustained loud passage is a lively passage. It is the
    wrong question for gag footage. In a fail/prank/challenge clip the
    payoff is an IMPACT: a crash, a scream, a slam. What marks it is the
    sudden jump in level, not the level itself. Scoring the level picks
    whatever stretch happens to be loudest on average, which is usually
    background music or a crowd, not the hit.

    So this differentiates the RMS envelope and takes the largest
    positive step. The returned timestamp is the bucket AFTER the jump
    -- i.e. where the sound has landed, not where it started rising.

    Returns None rather than raising on every failure path (no audio
    track, ffmpeg error, silence, no rise above the noise floor).
    Callers are expected to degrade, not abort -- a clip whose peak
    can't be found is still a usable clip.
    """
    duration = float(end) - float(start)
    if duration <= 0:
        return None

    try:
        wav_path = _extract_window_wav(source_path, float(start), duration)
    except Exception as e:
        log(f"[peak] no audio window for {source_path.name} @ {start:.1f}s ({e}) -- skipping peak")
        return None

    try:
        with wave.open(str(wav_path), "rb") as wf:
            sample_rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())

        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
        window_samples = max(1, int(sample_rate * PEAK_WINDOW_SECONDS))
        bucket_count = len(samples) // window_samples
        # Need at least three buckets for a first difference to mean
        # anything at all.
        if bucket_count < 3:
            return None

        usable = samples[:bucket_count * window_samples].reshape(bucket_count, window_samples)
        rms = np.sqrt(np.mean(usable ** 2, axis=1))

        rises = np.diff(rms)
        peak_index = int(np.argmax(rises))
        max_rise = float(rises[peak_index])
        if max_rise <= 0:
            return None

        # Scale-free noise floor: compare the biggest step against the
        # TYPICAL step in this same clip. An absolute threshold would
        # need re-tuning for every source's mastering level.
        noise_floor = float(np.median(np.abs(rises)))
        if noise_floor > 0 and max_rise < PEAK_MIN_RISE_RATIO * noise_floor:
            return None

        # +1 because rises[i] is the step from bucket i to bucket i+1;
        # the sound has landed at i+1.
        offset = (peak_index + 1) * PEAK_WINDOW_SECONDS
        # Guard the boundary: a peak in the final bucket must still be
        # inside the window callers will slice against.
        offset = min(offset, duration)
        return float(start) + offset
    except Exception as e:
        log(f"[peak] peak detection failed for {source_path.name} @ {start:.1f}s ({e})")
        return None
    finally:
        wav_path.unlink(missing_ok=True)