"""
workers/tts_agent.py
-----------------------
Stage 3: script text -> voiceover audio file, entirely locally, $0,
using Piper's neural TTS models (a real quality step up from pyttsx3's
robotic OS-level voices).

WHY VOICE IS A PARAMETER, NOT HARDCODED: this is what lets the
dashboard offer a voice dropdown, and it's also the natural seam for
the "AI picks the voice based on the script's tone" upgrade mentioned
in chat -- that's just a smarter function computing which voice_path
to pass in here, nothing about this function needs to change to
support that later.

Voice models live in backend/voices/ as pairs of files:
  en_US-lessac-medium.onnx       (the model itself)
  en_US-lessac-medium.onnx.json  (its config -- must sit next to it)
Add more voices by downloading more pairs into that folder; main.py's
GET /voices route lists whatever's actually present, so new voices
show up in the dashboard automatically without a code change.
"""

import wave
from pathlib import Path
from piper import PiperVoice

from config import VOICES_DIR

# Loaded voice models are cached by filename so repeated jobs using the
# same voice don't reload the model (a real cost -- model loading is
# the slow part, similar to why transcriber.py caches the whisper model).
_voice_cache: dict[str, PiperVoice] = {}


def list_available_voices() -> list[str]:
    """Returns voice IDs (filename stem) for every .onnx model present
    in backend/voices/ -- this is what powers the dashboard's dropdown."""
    return sorted(p.stem for p in VOICES_DIR.glob("*.onnx"))


def _get_voice(voice_id: str) -> PiperVoice:
    if voice_id not in _voice_cache:
        model_path = VOICES_DIR / f"{voice_id}.onnx"
        if not model_path.exists():
            raise RuntimeError(
                f"Voice model '{voice_id}' not found in {VOICES_DIR}. "
                f"Available voices: {list_available_voices()}"
            )
        _voice_cache[voice_id] = PiperVoice.load(str(model_path))
    return _voice_cache[voice_id]


def synthesize_voiceover(script_text: str, output_path: Path, voice_id: str, log) -> Path:
    log(f"[voiceover] synthesizing speech with voice '{voice_id}'...")

    voice = _get_voice(voice_id)

    with wave.open(str(output_path), "wb") as wav_file:
        voice.synthesize_wav(script_text, wav_file)

    if not output_path.exists():
        raise RuntimeError("Piper did not produce an output file.")

    log(f"[voiceover] wrote {output_path.name}")
    return output_path