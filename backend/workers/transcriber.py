"""
workers/transcriber.py
------------------------
Stage B: local speech-to-text with word-level timestamps.

WHY faster-whisper specifically: it's a CTranslate2 reimplementation of
OpenAI's Whisper model that (a) runs entirely on your own CPU/GPU with
no API key and no per-minute cost, and (b) is 2-4x faster than the
original openai-whisper package at equivalent accuracy, because
CTranslate2 uses quantized, optimized inference kernels instead of raw
PyTorch. For a "$0, local" requirement this is the only real option --
cloud STT APIs (Deepgram, AssemblyAI, Whisper API) all cost money and
require network access.

WHY word-level timestamps matter for THIS pipeline specifically: we use
them twice downstream -- once to compute speech-density for segment
picking (words spoken per second in a window), and once to generate
accurately-timed burned-in subtitles (each word highlighted/shown at
the moment it's actually spoken, not just per-sentence blocks).

The model is loaded once per process (module-level cache) because
loading model weights from disk is the slow part (~seconds) -- you do
not want to reload it for every job.
"""

from pathlib import Path
from faster_whisper import WhisperModel

from config import WHISPER_MODEL_SIZE, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE

_model_cache: WhisperModel | None = None


def _get_model() -> WhisperModel:
    global _model_cache
    if _model_cache is None:
        _model_cache = WhisperModel(
            WHISPER_MODEL_SIZE,
            device=WHISPER_DEVICE,
            compute_type=WHISPER_COMPUTE_TYPE,
        )
    return _model_cache


def transcribe(video_path: Path, log, hotwords: list[str] | None = None) -> list[dict]:
    """
    Returns a flat list of word dicts:
        [{"word": "hello", "start": 1.02, "end": 1.31}, ...]

    This flat, word-level structure (rather than nested
    sentence -> word) is deliberate: both downstream consumers
    (segment_picker and subtitles) operate on a sliding window of
    words, so a flat list is the natural shape to slide over.

    `hotwords` (a niche's whisper_hotwords, see niches/*.py) biases
    recognition toward specific proper nouns -- recurring character/show
    names that would otherwise transcribe as a phonetic near-miss.
    faster-whisper's `hotwords` param (distinct from `initial_prompt`,
    which biases overall transcript style/context) is the one actually
    meant for this. Empty/None -- every existing niche, "default" included
    -- behaves exactly as before this parameter existed.
    """
    log(f"[transcribe] loading whisper model ({WHISPER_MODEL_SIZE}, {WHISPER_DEVICE}/{WHISPER_COMPUTE_TYPE})")
    model = _get_model()

    log("[transcribe] running speech-to-text (this is the slowest stage)...")
    segments, info = model.transcribe(
        str(video_path),
        word_timestamps=True,   # the whole reason we chose this library
        vad_filter=True,        # skip silence instead of hallucinating words into it
        hotwords=" ".join(hotwords) if hotwords else None,
    )

    words: list[dict] = []
    segment_count = 0
    for segment in segments:
        segment_count += 1
        if segment.words:
            for w in segment.words:
                words.append({
                    "word": w.word.strip(),
                    "start": w.start,
                    "end": w.end,
                })
        if segment_count % 5 == 0:
            log(f"[transcribe] processed {segment_count} segments, {len(words)} words so far...")

    log(f"[transcribe] done: {len(words)} words, detected language={info.language}")
    return words
