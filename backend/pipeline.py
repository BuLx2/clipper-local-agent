"""
pipeline.py
-----------
Orchestrates one job through all four stages.

MODES:
  "podcast"       -- face-tracked vertical crop (clipper.py)
  "podcast_broll" -- speaker-turn-aware B-roll coverage. Fully gated
                     by config.ENABLE_BROLL -- when False, renders
                     identically to plain "podcast" mode.
  "movie"         -- letterboxed + titled, scene-aware clip boundaries

BACKGROUND MUSIC: after a Podcast or Broll clip's video is fully
rendered (including B-roll, if enabled), a final music mixing pass
runs via workers/music_mixer.py -- gated by config.ENABLE_BACKGROUND_
MUSIC. This is the LAST step before the clip is recorded in the
database, operating on `final_path` (base render or B-roll composite)
rather than being wired into either renderer individually.

VIBE-AWARE MUSIC (this revision): apply_background_music() now takes
the clip's own transcript text (joined from seg_words, the same word
list used for captions/title generation) so music_vibe_agent.py can
classify the clip's tone before picking a track from the matching mood
subfolder. Movie mode does NOT get background music -- it has its own
source audio that music would compete with.
"""

import asyncio
import uuid
import traceback
from pathlib import Path

import database
import niches
from ws_manager import manager
from job_control import job_control
from workers import (
    downloader, transcriber, segment_picker, subtitles, clipper, audio_energy,
    movie_renderer, title_agent, sentence_splitter, diarizer, speaker_turns,
    broll_agent, broll_compositor, music_mixer, topic_relevance_agent, naming,
)
from config import (
    DATA_DIR, MOVIE_MIN_BAR_FRACTION, OUTPUT_HEIGHT, ENABLE_BROLL, ENABLE_BACKGROUND_MUSIC,
    ENABLE_TOPIC_RELEVANCE,
)


def _make_logger(job_id: str):
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": job_id, "message": message})
    return log


def _set_status(job_id: str, status: str, error: str | None = None):
    database.update_job_status(job_id, status, error)
    manager.broadcast_from_thread({"type": "status", "job_id": job_id, "status": status, "error": error})


def _checkpoint(job_id: str, log) -> bool:
    if job_control.is_stopped(job_id):
        return True
    job_control.wait_if_paused(job_id)
    return job_control.is_stopped(job_id)


def _title_tuples_to_plain_text(tokens: list[tuple[str, bool]]) -> str:
    return " ".join(word for word, _is_highlighted in tokens)


def _render_broll_clip(source_path: Path, seg: dict, seg_words: list, turns: list,
                        ass_path: Path, output_path: Path, job_dir: Path, log) -> Path:
    """
    podcast_broll's full per-clip flow: render the base clip normally,
    split into sentences, annotate each with a face/broll zone from
    diarized turns, compute gap-free B-roll coverage spans + queries
    for every "broll" sentence, then composite continuous coverage
    over the base render. Returns the final file's path.

    Only ever called when ENABLE_BROLL is True -- the caller decides
    whether to call it at all.
    """
    clipper.render_clip(source_path, seg["start"], seg["end"], ass_path, output_path, log)

    sentences = sentence_splitter.split_into_sentences(seg_words)
    annotated = speaker_turns.annotate_sentences_with_zones(sentences, turns, log)

    has_broll_zone = any(s["zone"] == "broll" for s in annotated)
    if not has_broll_zone:
        log("[broll] no B-roll coverage zones in this clip (single unbroken speaker turn) -- "
            "using real footage throughout")
        return output_path

    spans_with_queries = broll_agent.assign_broll_queries(annotated, seg["end"], log)
    broll_output = job_dir / f"{output_path.stem}_broll.mp4"
    return broll_compositor.composite_broll_coverage(
        output_path, spans_with_queries, seg["start"], broll_output, job_dir, log
    )


def _run_pipeline_sync(job_id: str, url: str, mode: str = "podcast", niche: str = "default"):
    log = _make_logger(job_id)
    try:
        # Loaded once up front -- niches.get_niche_config already validated
        # at job-creation time (see main.py's POST /jobs), this re-raise
        # here is defense in depth, not the primary check. "default"
        # reproduces today's exact behavior (see niches/default.py), so an
        # un-niched job is byte-identical to before this parameter existed.
        niche_config = niches.get_niche_config(niche)
        log(f"[pipeline] using niche '{niche}'"
            + (f" (LLM-scored, diarization {'on' if niche_config['diarization_enabled'] else 'off'})"
               if niche != "default" else ""))

        if _checkpoint(job_id, log):
            log("[pipeline] stop requested before starting -- halting")
            _set_status(job_id, "STOPPED")
            return

        _set_status(job_id, "DOWNLOADING")
        clean_url = url.strip('"\'').strip()
        local_file = Path(clean_url)

        if local_file.is_file():
            log(f"[download] local file detected: {local_file} -- skipping yt-dlp")
            source_path = local_file
            # No yt-dlp metadata for a local file -- topic_relevance_agent
            # treats an empty title as "no topic signal," same as any
            # other failure to obtain one, so this just falls back to
            # today's density/energy-only scoring for local files.
            video_title, video_description = "", ""
        else:
            source_path, video_title, video_description = downloader.download_video(job_id, clean_url, log)

        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after download")
            _set_status(job_id, "STOPPED")
            return

        _set_status(job_id, "TRANSCRIBING")
        words = transcriber.transcribe(source_path, log, hotwords=niche_config["whisper_hotwords"])

        # Diarization runs for EITHER of two independent reasons: B-roll
        # needs turns to decide face-vs-broll zones (unchanged from
        # before), OR this niche wants diarization-aware LLM scoring
        # (niches/anime_debate.py, new). ENABLE_BROLL still separately
        # controls whether B-roll VISUALS get composited later -- it no
        # longer also gates whether diarization itself runs.
        turns = []
        diarized_words: list[dict] | None = None
        broll_wants_diarization = mode == "podcast_broll" and ENABLE_BROLL
        niche_wants_diarization = niche_config["diarization_enabled"]

        if broll_wants_diarization or niche_wants_diarization:
            if _checkpoint(job_id, log):
                log("[pipeline] stop requested -- halting after transcription")
                _set_status(job_id, "STOPPED")
                return
            try:
                diarization_segments = diarizer.diarize(source_path, log)
                turns = speaker_turns.merge_into_turns(diarization_segments)
                if niche_wants_diarization:
                    diarized_words = speaker_turns.attach_speaker_labels_to_words(words, turns)
            except Exception as e:
                log(f"[pipeline] WARNING: diarization failed ({e}) -- "
                    "all clips will default to real footage, and LLM scoring (if any) "
                    "proceeds without speaker labels")
                log(traceback.format_exc())
                turns = []
                diarized_words = None
        elif mode == "podcast_broll":
            log("[pipeline] B-roll is disabled (ENABLE_BROLL=False in config.py) -- "
                "rendering as a normal podcast clip")

        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting after transcription")
            _set_status(job_id, "STOPPED")
            return

        _set_status(job_id, "ANALYZING")
        energy_profile = audio_energy.compute_energy_profile(source_path, log)
        if mode == "movie":
            segments = segment_picker.pick_movie_segments(words, energy_profile, source_path, log)
        else:
            # Bias clip selection toward what the source is actually
            # titled/about, not just whichever moment is loudest/fastest
            # -- see topic_relevance_agent.py's docstring. Wrapped so an
            # LLM/network hiccup here degrades to today's plain
            # density+energy scoring rather than failing the whole job.
            topic_keywords = []
            if ENABLE_TOPIC_RELEVANCE and video_title:
                try:
                    topic_keywords = topic_relevance_agent.gather_topic_keywords(
                        video_title, video_description, log
                    )
                except Exception as e:
                    log(f"[pipeline] WARNING: topic relevance step failed ({e}) -- "
                        "scoring on density/energy only")
            # LLM scoring is strictly opt-in per niche (scoring_config is
            # None for "default", so this call is byte-identical to
            # before scoring_config existed). Niche min/max/max_clips
            # overrides fall back to the global CLIP_MIN/MAX_SECONDS /
            # MAX_CLIPS_PER_JOB_SAFETY_CAP defaults via pick_segments' own
            # `is not None` checks when a niche leaves them unset.
            scoring_config = None
            if niche_config["scoring_mode"] == "llm":
                scoring_config = {**niche_config, "diarized_words": diarized_words}
            segments = segment_picker.pick_segments(
                words, energy_profile, log, topic_keywords=topic_keywords,
                min_seconds=niche_config["clip_min_seconds"],
                max_seconds=niche_config["clip_max_seconds"],
                max_clips=niche_config["max_clips_per_job"],
                scoring_config=scoring_config,
            )
        if not segments:
            _set_status(job_id, "ERROR", "No viable segments found in transcript")
            return

        if _checkpoint(job_id, log):
            log("[pipeline] stop requested -- halting before rendering")
            _set_status(job_id, "STOPPED")
            return

        _set_status(job_id, "RENDERING")
        job_dir = DATA_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        for i, seg in enumerate(segments):
            if _checkpoint(job_id, log):
                log(f"[pipeline] stop requested -- halting after {i}/{len(segments)} clips")
                _set_status(job_id, "STOPPED")
                return

            clip_id = str(uuid.uuid4())
            ass_path = job_dir / f"clip_{i}.ass"
            output_path = job_dir / f"clip_{i}.mp4"
            seg_words = [w for w in words if w["start"] >= seg["start"] and w["end"] <= seg["end"]]
            # Stored on the clip row (transcript_text column) regardless
            # of mode -- previously only computed transiently for
            # podcast/broll's own music-vibe classification and thrown
            # away, which meant a clip's own spoken content was lost the
            # moment rendering finished. Now it survives so the publish
            # form's AUTOFILL button has real content to write a title
            # from later, for every mode including movie (which never
            # got this before at all).
            transcript_text = " ".join(w["word"] for w in seg_words)

            if mode == "movie":
                bar_height = int(OUTPUT_HEIGHT * MOVIE_MIN_BAR_FRACTION)
                subtitles.generate_ass(
                    words, seg["start"], seg["end"], ass_path,
                    width=1080, height=OUTPUT_HEIGHT, log=log,
                    margin_v_override=bar_height // 2,
                )
                title_tokens = title_agent.generate_short_title(seg_words, log)
                title = _title_tuples_to_plain_text(title_tokens)
                movie_renderer.render_movie_clip(source_path, seg["start"], seg["end"], ass_path, title, output_path, log)
                final_path = output_path
                # Movie mode does NOT get background music -- it has
                # its own source audio that music would compete with.
            else:
                subtitles.generate_ass(
                    words, seg["start"], seg["end"], ass_path,
                    width=1080, height=1920, log=log,
                )
                if mode == "podcast_broll" and ENABLE_BROLL:
                    final_path = _render_broll_clip(
                        source_path, seg, seg_words, turns, ass_path, output_path, job_dir, log
                    )
                else:
                    clipper.render_clip(source_path, seg["start"], seg["end"], ass_path, output_path, log)
                    final_path = output_path

                if ENABLE_BACKGROUND_MUSIC:
                    music_output = job_dir / f"{output_path.stem}_music.mp4"
                    final_path = music_mixer.apply_background_music(
                        final_path, transcript_text, music_output, job_dir, log
                    )

            # Descriptive final filename (workers/naming.py) -- applied
            # ONLY here, to the finished artifact, after every ffmpeg
            # stage has already finished reading/writing the old
            # clip_{i}.mp4 name. Internal working filenames are untouched;
            # see that module's docstring for why.
            descriptive_name = naming.build_clip_filename(
                video_title, seg.get("topic_slug"), seg["start"], i, niche_config["output_naming_template"],
            )
            descriptive_path = naming.resolve_unique_path(job_dir, descriptive_name)
            Path(final_path).rename(descriptive_path)
            final_path = descriptive_path

            database.add_clip(clip_id, job_id, seg["start"], seg["end"], seg["score"], str(final_path), transcript_text)
            log(f"[render] clip {i + 1}/{len(segments)} complete -> {final_path.name}")

        _set_status(job_id, "DONE")
        log("[pipeline] job complete")

    except Exception as e:
        log(f"[pipeline] ERROR: {e}")
        log(traceback.format_exc())
        _set_status(job_id, "ERROR", str(e))
    finally:
        job_control.cleanup(job_id)


async def run_job_in_background(job_id: str, url: str, mode: str = "podcast", niche: str = "default"):
    await asyncio.to_thread(_run_pipeline_sync, job_id, url, mode, niche)