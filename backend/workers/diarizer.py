"""
workers/diarizer.py
----------------------
Speaker diarization: figures out WHO is talking and WHEN.

AUDIO LOADING: soundfile can only read raw audio containers (WAV,
FLAC, OGG) -- it cannot read audio out of a video container like MP4,
even though soundfile itself has no torchcodec/FFmpeg dependency
issues (that's WHY it was chosen over torchcodec in the first place).
So the actual flow is: extract source.mp4's audio track to a
standalone .wav via ffmpeg (an audio-only, no-video extraction --
cheap and fast compared to any of this pipeline's real video encodes),
THEN load that .wav via soundfile, THEN hand it to pyannote as a
pre-loaded waveform dict. Three tools, three narrow jobs, no single
one asked to do something outside what it actually supports.
"""

import os
import subprocess
from pathlib import Path

_pipeline_cache = None


def _load_pipeline():
    global _pipeline_cache
    if _pipeline_cache is not None:
        return _pipeline_cache

    from pyannote.audio import Pipeline

    hf_token = os.environ.get("HF_TOKEN")
    if not hf_token:
        raise RuntimeError(
            "HF_TOKEN environment variable is not set. Diarization requires a "
            "HuggingFace access token -- see workers/diarizer.py's module docstring "
            "for the one-time setup steps (account, license acceptance, token)."
        )

    _pipeline_cache = Pipeline.from_pretrained(
        "pyannote/speaker-diarization-3.1", token=hf_token
    )
    return _pipeline_cache


def _extract_audio_to_wav(source_path: Path, job_dir: Path, log) -> Path:
    """
    Pulls just the audio track out of source_path into a standalone
    16kHz mono WAV -- soundfile can read this format directly, unlike
    the source's own MP4 container. 16kHz mono is also what pyannote's
    models are trained on internally, so this avoids any implicit
    resampling surprises later in the pipeline.
    """
    wav_path = job_dir / "diarize_audio.wav"
    if wav_path.exists():
        return wav_path  # reuse if a previous attempt already extracted it

    cmd = [
        "ffmpeg", "-y", "-i", str(source_path),
        "-vn", "-ac", "1", "-ar", "16000", "-f", "wav", str(wav_path),
    ]
    log("[diarize] extracting audio track for diarization...")
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-10:])
        raise RuntimeError(f"ffmpeg failed extracting audio for diarization:\n{tail}")

    return wav_path


def _load_waveform(wav_path: Path) -> dict:
    import numpy as np
    import soundfile as sf
    import torch

    audio_array, sample_rate = sf.read(str(wav_path), dtype="float32", always_2d=False)

    if audio_array.ndim == 1:
        waveform = torch.from_numpy(audio_array).unsqueeze(0)
    else:
        mono = np.mean(audio_array, axis=1)
        waveform = torch.from_numpy(mono).unsqueeze(0)

    return {"waveform": waveform, "sample_rate": sample_rate}


def diarize(source_path: Path, log) -> list[dict]:
    """
    Returns [{"start": float, "end": float, "speaker": str}, ...] in
    chronological order, covering the whole source video.
    """
    log("[diarize] loading speaker diarization model (first run may be slow)...")
    pipeline = _load_pipeline()

    job_dir = source_path.parent
    wav_path = _extract_audio_to_wav(source_path, job_dir, log)

    log("[diarize] loading extracted audio...")
    audio_input = _load_waveform(wav_path)

    log("[diarize] analyzing speaker turns across the full source audio -- this can take a while...")
    result = pipeline(audio_input)

    # Newer pyannote.audio versions wrap the result in a DiarizeOutput
    # dataclass, with the actual pyannote.core.Annotation (the object
    # with .itertracks()) nested inside as .speaker_diarization -- older
    # versions returned the Annotation directly. Handle both shapes
    # rather than assume one, since this API has clearly changed
    # between versions during this project's own troubleshooting.
    if hasattr(result, "itertracks"):
        annotation = result
    elif hasattr(result, "speaker_diarization"):
        annotation = result.speaker_diarization
    else:
        raise RuntimeError(
            f"Unrecognized pyannote result type ({type(result).__name__}) -- "
            "has neither .itertracks() nor .speaker_diarization. "
            "pyannote.audio's API may have changed again; check installed version."
        )

    segments = []
    for turn, _track, speaker in annotation.itertracks(yield_label=True):
        segments.append({"start": turn.start, "end": turn.end, "speaker": speaker})

    segments.sort(key=lambda s: s["start"])
    speaker_count = len(set(s["speaker"] for s in segments))
    log(f"[diarize] found {speaker_count} distinct speaker(s) across {len(segments)} segment(s)")
    return segments