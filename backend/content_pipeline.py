"""
content_pipeline.py
----------------------
Orchestrates the content-generation pipeline (research -> script ->
voiceover -> visuals -> assemble), mirroring pipeline.py's structure
exactly on purpose: same "sync worker functions, one log() callback,
bridged into asyncio via asyncio.to_thread" pattern -- including the
same pause/stop checkpoint pattern (see pipeline.py's module docstring
for the full explanation of checkpoint placement and its scope limit
re: not interrupting an in-flight subprocess call).
"""

import asyncio
import traceback
from pathlib import Path

import database
from ws_manager import manager
from job_control import job_control
from workers import research_agent, script_agent, tts_agent, visual_agent, assembler
from config import CONTENT_DATA_DIR


def _make_logger(job_id: str):
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": job_id, "message": message})
    return log


def _set_status(job_id: str, status: str, error: str | None = None):
    database.update_content_job_status(job_id, status, error)
    manager.broadcast_from_thread({
        "type": "status", "job_id": job_id, "status": status, "error": error,
    })


def _checkpoint(job_id: str, log) -> bool:
    """Same contract as pipeline.py's _checkpoint(): blocks if paused,
    returns True if the job should stop now (checked before and after
    the pause wait)."""
    if job_control.is_stopped(job_id):
        return True
    job_control.wait_if_paused(job_id)
    return job_control.is_stopped(job_id)


def _run_pipeline_sync(job_id: str, niche_prompt: str, voice_id: str):
    log = _make_logger(job_id)
    job_dir = CONTENT_DATA_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        # --- checkpoint: before researching ---
        if _checkpoint(job_id, log):
            log("[pipeline] stop requested before starting -- halting")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 1: research trending topics ---
        _set_status(job_id, "RESEARCHING")
        candidates = research_agent.gather_trending_topics(niche_prompt, log)
        if not candidates:
            _set_status(job_id, "ERROR", "No trending topics found for this niche prompt")
            return

        # --- checkpoint: before scripting ---
        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after research")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 2: pick the best topic, write the script ---
        _set_status(job_id, "SCRIPTING")
        topic = script_agent.pick_best_topic(candidates, niche_prompt, log)
        content = script_agent.generate_script(topic, niche_prompt, log)
        database.update_content_job_metadata(
            job_id, content["title"], content["description"], content.get("hashtags", [])
        )

        # --- checkpoint: before voiceover ---
        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after scripting")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 3: text-to-speech voiceover ---
        _set_status(job_id, "VOICEOVER")
        voiceover_path = job_dir / "voiceover.wav"
        tts_agent.synthesize_voiceover(content["script"], voiceover_path, voice_id, log)

        # --- checkpoint: before sourcing visuals ---
        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after voiceover")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 4: source background footage ---
        _set_status(job_id, "SOURCING_VISUALS")
        import ffmpeg
        voice_duration = float(ffmpeg.probe(str(voiceover_path))["format"]["duration"])
        clips = visual_agent.fetch_background_clips(content["title"], voice_duration, job_dir, log)

        # --- checkpoint: before assembling ---
        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after sourcing visuals")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 5: assemble final video with synced captions ---
        _set_status(job_id, "ASSEMBLING")
        output_path = job_dir / "final.mp4"
        assembler.assemble_video(voiceover_path, clips, output_path, log)

        database.set_content_job_output(job_id, str(output_path))
        _set_status(job_id, "DONE")
        log("[pipeline] content job complete")

    except Exception as e:
        log(f"[pipeline] ERROR: {e}")
        log(traceback.format_exc())
        _set_status(job_id, "ERROR", str(e))
    finally:
        job_control.cleanup(job_id)


async def run_content_job_in_background(job_id: str, niche_prompt: str, voice_id: str):
    await asyncio.to_thread(_run_pipeline_sync, job_id, niche_prompt, voice_id)