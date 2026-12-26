"""
workers/elevenlabs_tts.py
-----------------------------
Optional paid alternative to workers/tts_agent.py's local Piper
engine, for the topfive pipeline's voice_engine="elevenlabs" switch.

WHY RAW requests, NOT THE `elevenlabs` SDK: ElevenLabs' REST API is a
couple of plain HTTP calls -- same "no SDK, just requests" choice
visual_agent.py already made for Pexels, avoiding a dependency for
something this small.

COST: unlike every other worker in this project, this one costs real
money per character synthesized once past ElevenLabs' free tier. It
must never run unless a job explicitly opted into voice_engine=
"elevenlabs" -- see topfive_pipeline.py's engine dispatch.
"""

import requests
from pathlib import Path

from config import ELEVENLABS_API_KEY

_VOICES_URL = "https://api.elevenlabs.io/v1/voices"
_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"


def list_available_voices(log=None) -> list[dict]:
    """
    Returns [{"voice_id": ..., "name": ...}, ...]. Returns an empty
    list (not an error) if no API key is configured -- same "just
    unavailable" graceful degradation as a blank PIXABAY_API_KEY
    elsewhere in this project, since this is only ever an optional
    second engine, never the only path.
    """
    if not ELEVENLABS_API_KEY:
        return []

    try:
        response = requests.get(
            _VOICES_URL,
            headers={"xi-api-key": ELEVENLABS_API_KEY},
            timeout=15,
        )
        response.raise_for_status()
        voices = response.json().get("voices", [])
        return [{"voice_id": v["voice_id"], "name": v.get("name", v["voice_id"])} for v in voices]
    except Exception as e:
        if log:
            log(f"[elevenlabs] WARNING: couldn't list voices ({e})")
        return []


def synthesize_voiceover(text: str, output_path: Path, voice_id: str, log) -> Path:
    if not ELEVENLABS_API_KEY:
        raise RuntimeError(
            "ELEVENLABS_API_KEY is not set. Add your own key (from elevenlabs.io) "
            "as an environment variable before running a job with voice_engine=\"elevenlabs\" "
            "-- or switch that job to the free local Piper engine instead."
        )

    log(f"[voiceover] synthesizing speech via ElevenLabs (voice '{voice_id}')...")

    response = requests.post(
        _TTS_URL.format(voice_id=voice_id),
        headers={
            "xi-api-key": ELEVENLABS_API_KEY,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        json={
            "text": text,
            "model_id": "eleven_multilingual_v2",
        },
        timeout=60,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"ElevenLabs TTS failed ({response.status_code}): {response.text[:300]}")

    output_path.write_bytes(response.content)

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("ElevenLabs returned no audio data.")

    log(f"[voiceover] wrote {output_path.name}")
    return output_path
