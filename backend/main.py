"""
main.py
-------
The FastAPI app: the only piece that speaks HTTP/WebSocket.

Routes:
    POST   /jobs                              create a job, kick off the pipeline
    GET    /jobs                               list all jobs
    GET    /jobs/{id}                          get one job
    GET    /jobs/{id}/clips                    list rendered clips for a job
    POST   /jobs/{id}/pause                    pause a running job (resumable)
    POST   /jobs/{id}/resume                   resume a paused job
    POST   /jobs/{id}/stop                     stop a job permanently (NOT resumable)
    GET    /clips/{path}                       serve a rendered clip file
    POST   /jobs/{id}/clips/{clip_id}/enhance   composite user-provided footage inserts into a clip
    POST   /jobs/{id}/clips/{clip_id}/publish   publish a clip (resolves channel from tab selection)
    GET    /channels                           list authorized YouTube channels
    POST   /channels                           authorize a new channel (interactive OAuth)
    GET    /channels/selection                 get all three tabs' sticky channel selections
    POST   /channels/selection/{pipeline_type} set a tab's sticky channel selection
    GET    /autopublish/settings                get all three tabs' autopublish settings
    GET    /autopublish/settings/{type}        get one tab's autopublish settings
    POST   /autopublish/settings/{type}        update one tab's autopublish settings (independent switch)
    POST   /content-jobs/{id}/pause / resume / stop
    POST   /content-jobs/{id}/publish           publish a Content Engine video
    GET    /content-jobs/{id}/video
    WS     /ws/logs

PAUSE/STOP SEMANTICS: unchanged from the earlier pause/stop feature --
pause is resumable, stop is permanent (see job_control.py).

MULTI-CHANNEL / PER-TAB AUTOPUBLISH (this revision): a clip/content job's
publish destination is resolved from pipeline_channel_selection unless
the request body explicitly overrides it with channel_id. Autopublish
settings are now per pipeline_type -- there is no longer a single
global switch.
"""

import asyncio
import time
import uuid
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

import database
import niches
import agents as agents_module
from models import (
    CreateJobRequest, JobOut, ClipOut, PublishRequest, EnhanceClipRequest, PublishContentJobRequest,
    CreateContentJobRequest, ContentJobOut, AutopublishSettingsOut, AutopublishSettingsUpdate,
    ExportCapCutRequest,
    YoutubeChannelOut, CreateChannelRequest, ChannelSelectionOut, SetChannelSelectionRequest,
    ScoutChannelsRequest,
    ChannelUploadStatusOut,
    CreateTrendNicheRequest, TrendNicheOut, TrendSettingsOut, UpdateTrendSettingsRequest,
    TrendSuggestionOut, QueueTrendSuggestionRequest,
    PodcastWatchChannelOut,
    PodcastScoutSettingsOut, UpdatePodcastScoutSettingsRequest,
    SetPodcastScoutChannelNicheRequest, PodcastScoutChannelNicheOut,
    PodcastSuggestionOut, QueuePodcastSuggestionRequest,
    ChannelAnalysisOut, AnalyzeChannelRequest,
    ChannelWarmupOut, StartChannelWarmupRequest, ChannelWarmupReminderOut, ChannelWarmupDetectOut,
)
from ws_manager import manager
from job_control import job_control
from pipeline import run_job_in_background
from content_pipeline import run_content_job_in_background
import topfive_pipeline
import ranking_pipeline
import trends
import channel_replicator
import channel_warmup
import podcast_scout
from workers.tts_agent import list_available_voices
from workers import elevenlabs_tts, publish_metadata_agent, clip_enhancer
from workers import competitor_scout, clip_scout
import autopublish
import upload_watchdog
from publishing import youtube_uploader
from publishing.publisher import publish_clip
from config import DATA_DIR, CHANNEL_ALERT_THRESHOLD_HOURS

_TERMINAL_STATUSES = {"DONE", "ERROR", "STOPPED"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    manager.bind_loop(asyncio.get_running_loop())
    broadcaster_task = asyncio.create_task(manager.log_broadcaster())
    autopublish_task = asyncio.create_task(autopublish.autopublish_background_loop())
    trends_task = asyncio.create_task(trends.trends_background_loop())
    upload_watchdog_task = asyncio.create_task(upload_watchdog.upload_watchdog_loop())
    podcast_scout_task = asyncio.create_task(podcast_scout.podcast_scout_background_loop())
    yield
    broadcaster_task.cancel()
    trends_task.cancel()
    autopublish_task.cancel()
    upload_watchdog_task.cancel()
    podcast_scout_task.cancel()


app = FastAPI(title="Local AI Video Clipper", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _broadcast_control_event(job_id: str, event: str, status: str, paused: bool):
    manager.broadcast_from_thread({
        "type": "status",
        "job_id": job_id,
        "status": status,
        "paused": paused,
        "control_event": event,
    })


def _pipeline_type_for_job(job: dict) -> str:
    """Podcast and Movie share the `jobs` table, distinguished by
    job['mode'] -- same convention as App.jsx's client-side filter."""
    return "movie" if job["mode"] == "movie" else "podcast"


def _make_publish_logger(job_id: str):
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": job_id, "message": message})
    return log


def _make_channel_logger():
    """Channel authorization isn't tied to any one job, so it logs
    under a fixed pseudo-job-id -- same pattern as autopublish.py's
    AUTOPUBLISH_LOG_ID -- so the consent-flow progress still shows up
    in the live console instead of vanishing silently."""
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": "channel-setup", "message": message})
    return log


@app.get("/agents")
async def get_agents():
    return {"agents": agents_module.get_agent_statuses()}


@app.get("/published-video-ids")
async def get_published_video_ids():
    """Every real YouTube video ID this app has ever published -- lets
    Aquamarine's YouTube analyzer panel (a separate, read-only account
    system) mark which of a channel's own videos actually went out
    through here, purely by video ID."""
    return {"video_ids": database.list_all_published_video_ids()}


@app.post("/jobs", response_model=JobOut)
async def create_job(payload: CreateJobRequest):
    # Validated here, not just inside the pipeline thread, so a bad/unknown
    # niche fails fast as a 400 instead of creating a QUEUED job that's
    # guaranteed to immediately error out (see niches.get_niche_config).
    try:
        niches.get_niche_config(payload.niche)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    job_id = str(uuid.uuid4())
    database.create_job(job_id, str(payload.url), payload.mode, payload.niche)
    asyncio.create_task(run_job_in_background(job_id, str(payload.url), payload.mode, payload.niche))
    return database.get_job(job_id)


@app.get("/jobs", response_model=list[JobOut])
async def list_jobs():
    return database.list_jobs()


@app.get("/jobs/{job_id}", response_model=JobOut)
async def get_job(job_id: str):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@app.get("/jobs/{job_id}/clips", response_model=list[ClipOut])
async def list_clips(job_id: str):
    return database.list_clips_for_job(job_id)


@app.post("/jobs/{job_id}/pause", response_model=JobOut)
async def pause_job(job_id: str):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"cannot pause a job that is already {job['status']}")
    if job["paused"]:
        raise HTTPException(status_code=400, detail="job is already paused")
    job_control.pause(job_id)
    database.set_job_paused(job_id, True)
    _broadcast_control_event(job_id, "paused", job["status"], True)
    return database.get_job(job_id)


@app.post("/jobs/{job_id}/resume", response_model=JobOut)
async def resume_job(job_id: str):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"cannot resume a job that is already {job['status']}")
    if not job["paused"]:
        raise HTTPException(status_code=400, detail="job is not paused")
    job_control.resume(job_id)
    database.set_job_paused(job_id, False)
    _broadcast_control_event(job_id, "resumed", job["status"], False)
    return database.get_job(job_id)


@app.post("/jobs/{job_id}/stop", response_model=JobOut)
async def stop_job(job_id: str):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"job is already {job['status']}")
    job_control.stop(job_id)
    database.update_job_status(job_id, "STOPPED")
    database.set_job_paused(job_id, False)
    _broadcast_control_event(job_id, "stopped", "STOPPED", False)
    return database.get_job(job_id)


@app.post("/jobs/{job_id}/dismiss", response_model=JobOut)
async def dismiss_job(job_id: str):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job["status"] != "ERROR":
        raise HTTPException(status_code=400, detail="only an ERROR job can be dismissed")
    database.dismiss_job(job_id)
    return database.get_job(job_id)


@app.get("/clips/{job_id}/{filename}")
async def get_clip_file(job_id: str, filename: str):
    file_path = DATA_DIR / job_id / filename
    if not file_path.exists() or file_path.suffix != ".mp4":
        raise HTTPException(status_code=404, detail="clip not found")
    return FileResponse(file_path, media_type="video/mp4")


@app.post("/jobs/{job_id}/clips/{clip_id}/autofill-metadata")
async def autofill_clip_metadata(job_id: str, clip_id: str):
    """
    AUTOFILL for the movie/podcast/broll publish form -- same local-LLM
    generator the Content Engine/Top 5 autofill button uses
    (workers/publish_metadata_agent.py), fed the clip's OWN transcript
    (pipeline.py now stores this on the clip row at render time; it
    used to be computed transiently and thrown away) instead of a
    niche/topic string, since a clip doesn't have one of those. Doesn't
    persist anything -- clips have never had stored title/description/
    hashtags (unlike content_jobs), so this just returns fresh metadata
    for the form to fill in, same as clicking it again would.
    """
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    clips = database.list_clips_for_job(job_id)
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if not clip:
        raise HTTPException(status_code=404, detail="clip not found")

    transcript_excerpt = (clip.get("transcript_text") or "")[:400]
    topic = transcript_excerpt or job.get("url") or "this clip"

    log = _make_publish_logger(job_id)
    metadata = await asyncio.to_thread(
        publish_metadata_agent.generate_publish_metadata, topic, "", "", log,
    )
    return metadata


@app.post("/jobs/{job_id}/clips/{clip_id}/enhance")
async def enhance_clip(job_id: str, clip_id: str, payload: EnhanceClipRequest):
    """
    Composites your own footage inserts (each entry a URL or local file
    path YOU provide -- see workers/clip_enhancer.py) into this clip, one
    per [start_seconds, end_seconds] zone within the clip's own timeline.
    Always renders from the clip's pristine original_file_path, never a
    previous enhance's output, so repeat calls don't compound.
    """
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    clips = database.list_clips_for_job(job_id)
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if not clip or not clip["file_path"]:
        raise HTTPException(status_code=404, detail="clip not found")
    if clip["published_at"]:
        raise HTTPException(status_code=400, detail="this clip has already been published -- its live video can't be changed")
    if not payload.entries:
        raise HTTPException(status_code=400, detail="at least one entry is required")

    job_dir = DATA_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)  # real pipeline jobs always have this already; defensive for edge cases
    output_path = job_dir / f"enhanced_{clip_id}_{int(time.time())}.mp4"
    log = _make_publish_logger(job_id)

    entries = [e.model_dump() for e in payload.entries]
    result = await asyncio.to_thread(clip_enhancer.apply_enhancements, clip, entries, job_dir, output_path, log)

    if result.get("success"):
        database.mark_clip_enhanced(clip_id, result["file_path"])

    return result


@app.post("/jobs/{job_id}/clips/{clip_id}/publish")
async def publish(job_id: str, clip_id: str, payload: PublishRequest):
    job = database.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    clips = database.list_clips_for_job(job_id)
    clip = next((c for c in clips if c["id"] == clip_id), None)
    if not clip or not clip["file_path"]:
        raise HTTPException(status_code=404, detail="clip not found")
    if clip["published_at"]:
        raise HTTPException(status_code=400, detail="this clip has already been published")

    video_path = Path(clip["file_path"])
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="clip file missing on disk")

    pipeline_type = _pipeline_type_for_job(job)
    channel_id = payload.channel_id or database.get_pipeline_channel_selection(pipeline_type)
    if not channel_id:
        raise HTTPException(
            status_code=400,
            detail=f"no YouTube channel selected for the {pipeline_type} tab -- pick one in the channel switcher first",
        )

    log = _make_publish_logger(job_id)
    result = await publish_clip(video_path, payload.title, payload.description, payload.hashtags, channel_id, log)

    # Record the publish in the DB regardless of which route triggered
    # it -- this was previously ONLY done by autopublish.py, meaning a
    # manually-published clip could later get republished automatically.
    # With multiple channels now in play, that double-publish risk is
    # worth eliminating here.
    youtube_result = result.get("youtube", {})
    if youtube_result.get("success"):
        database.mark_clip_published(clip_id, youtube_result["id_or_url"], channel_id)

    return result


# --- YouTube channels: multi-account authorization + per-tab sticky selection ---

@app.get("/channels", response_model=list[YoutubeChannelOut])
async def list_channels():
    return database.list_youtube_channels()


@app.post("/channels", response_model=YoutubeChannelOut)
async def add_channel(payload: CreateChannelRequest):
    """
    Triggers the one-time interactive OAuth consent flow (opens a
    browser) for a NEW channel. This is a blocking call under the hood
    -- run via asyncio.to_thread so it doesn't freeze the event loop
    while waiting on the user to click Allow.
    """
    channel_id = str(uuid.uuid4())
    log = _make_channel_logger()
    try:
        await asyncio.to_thread(youtube_uploader.run_oauth_consent_flow, channel_id, log)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"channel authorization failed: {e}")

    token_filename = f"token_{channel_id}.json"
    channel_url = payload.channel_url.strip() if payload.channel_url and payload.channel_url.strip() else None
    database.create_youtube_channel(channel_id, payload.label, token_filename, channel_url)
    return database.get_youtube_channel(channel_id)


@app.delete("/channels/{channel_id}")
async def remove_channel(channel_id: str):
    channel = database.get_youtube_channel(channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    database.delete_youtube_channel(channel_id)
    # Best-effort: revoking the local OAuth token file isn't essential
    # (the DB row is what everything else here actually keys off of),
    # but leaving it around is just dead credential material sitting on
    # disk for a channel this app no longer knows about.
    token_path = youtube_uploader.CREDS_DIR / channel["token_filename"]
    try:
        token_path.unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True}


@app.get("/channels/selection", response_model=dict[str, str | None])
async def get_channel_selections():
    return database.list_pipeline_channel_selections()


@app.get("/channels/upload-status", response_model=list[ChannelUploadStatusOut])
async def get_channels_upload_status():
    """On-demand version of what upload_watchdog.py checks periodically
    -- lets Aquamarine's Publishing panel show "last uploaded Xh ago" for
    every channel any time it's open, not just when a new alert fires."""
    statuses = database.get_channel_upload_status()
    for s in statuses:
        hours = s["hours_since_last_upload"]
        s["is_stale"] = hours is None or hours >= CHANNEL_ALERT_THRESHOLD_HOURS
        s["threshold_hours"] = CHANNEL_ALERT_THRESHOLD_HOURS
    return statuses


@app.post("/channels/{channel_id}/warmup", response_model=ChannelWarmupOut)
async def start_channel_warmup(channel_id: str, payload: StartChannelWarmupRequest):
    channel = database.get_youtube_channel(channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    niche_prompt = payload.niche_prompt.strip()
    if not niche_prompt:
        raise HTTPException(status_code=400, detail="niche_prompt cannot be empty")
    log = _make_channel_logger()
    return await asyncio.to_thread(channel_warmup.start, channel_id, niche_prompt, payload.account_age_hint, log)


@app.get("/channels/{channel_id}/warmup", response_model=ChannelWarmupOut | None)
async def get_channel_warmup(channel_id: str):
    log = _make_channel_logger()
    return channel_warmup.get_status(channel_id, log)


@app.get("/channels/{channel_id}/warmup/detect", response_model=ChannelWarmupDetectOut)
async def detect_channel_warmup_inputs(channel_id: str):
    """Best-effort niche/account-age auto-fill for the start-warmup form
    -- see channel_warmup.detect's docstring. Read-only, never errors on
    a channel with nothing detectable, just returns nulls."""
    channel = database.get_youtube_channel(channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    log = _make_channel_logger()
    return await asyncio.to_thread(channel_warmup.detect, channel_id, log)


@app.post("/channels/{channel_id}/warmup/tasks/{task_index}/toggle", response_model=ChannelWarmupOut)
async def toggle_channel_warmup_task(channel_id: str, task_index: int):
    log = _make_channel_logger()
    try:
        return await asyncio.to_thread(channel_warmup.toggle_task, channel_id, task_index, log)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/channels/{channel_id}/warmup/regenerate", response_model=ChannelWarmupOut)
async def regenerate_channel_warmup_tasks(channel_id: str):
    log = _make_channel_logger()
    try:
        return await asyncio.to_thread(channel_warmup.regenerate_tasks, channel_id, log)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/channels/{channel_id}/warmup/assess", response_model=ChannelWarmupOut)
async def assess_channel_warmup(channel_id: str):
    log = _make_channel_logger()
    try:
        return await asyncio.to_thread(channel_warmup.assess, channel_id, log)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/channels/{channel_id}/warmup")
async def stop_channel_warmup(channel_id: str):
    channel_warmup.stop(channel_id)
    return {"ok": True}


@app.get("/channels/warmup-status", response_model=list[ChannelWarmupReminderOut])
async def get_channels_warmup_status():
    return channel_warmup.list_reminder_status()


# --------------------------------------------------------------------
# Topic scout -- subjects a reference channel covers that we do not
# --------------------------------------------------------------------

@app.get("/scout/suggestions")
async def get_scout_suggestions(refresh: bool = False):
    """Cached by default. `refresh=true` runs yt-dlp against every
    watched channel, which takes 10-20s EACH -- off the event loop so a
    render job in flight keeps streaming its log."""
    log = _make_channel_logger()
    # Past job banners count as "covered" alongside the published
    # titles. A YouTube title is frequently not the subject -- the
    # skateboard upload went out as "Why You Should Wear a Helmet" --
    # so matching on titles alone would recommend a topic the day after
    # making it.
    covered = []
    try:
        for job in database.list_content_jobs():
            topic = (job.get("niche_prompt") if isinstance(job, dict)
                     else getattr(job, "niche_prompt", None))
            if topic:
                covered.append(str(topic))
    except Exception:
        pass
    return await asyncio.to_thread(
        competitor_scout.suggestions, log, refresh, covered)


@app.get("/scout/channels")
async def get_scout_channels():
    return {"channels": competitor_scout.list_channels()}


@app.post("/scout/channels")
async def set_scout_channels(payload: ScoutChannelsRequest):
    return {"channels": competitor_scout.set_channels(payload.channels)}


@app.get("/scout/clips")
async def get_clip_scout(topic: str, refresh: bool = False):
    """Which clip to go find, read off the comments of already-viral
    ranking shorts on this topic. One yt-dlp request per search variant
    plus one per mined video, so 20-40s cold -- off the event loop."""
    log = _make_channel_logger()
    return await asyncio.to_thread(clip_scout.scout_topic, topic, log, refresh)


@app.post("/channels/selection/{pipeline_type}", response_model=ChannelSelectionOut)
async def set_channel_selection(pipeline_type: str, payload: SetChannelSelectionRequest):
    if pipeline_type not in database.PIPELINE_TYPES:
        raise HTTPException(status_code=400, detail=f"pipeline_type must be one of {database.PIPELINE_TYPES}")
    channel = database.get_youtube_channel(payload.channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    database.set_pipeline_channel_selection(pipeline_type, payload.channel_id)
    return {"pipeline_type": pipeline_type, "channel_id": payload.channel_id}


# --- Autopublish settings: one independent switch + two dials per pipeline_type ---

@app.get("/autopublish/settings", response_model=list[AutopublishSettingsOut])
async def get_all_autopublish_settings():
    return database.list_autopublish_settings()


@app.get("/autopublish/settings/{pipeline_type}", response_model=AutopublishSettingsOut)
async def get_autopublish_settings_for_type(pipeline_type: str):
    if pipeline_type not in database.PIPELINE_TYPES:
        raise HTTPException(status_code=400, detail=f"pipeline_type must be one of {database.PIPELINE_TYPES}")
    return database.get_autopublish_settings(pipeline_type)


@app.post("/autopublish/settings/{pipeline_type}", response_model=AutopublishSettingsOut)
async def update_autopublish_settings_for_type(pipeline_type: str, payload: AutopublishSettingsUpdate):
    if pipeline_type not in database.PIPELINE_TYPES:
        raise HTTPException(status_code=400, detail=f"pipeline_type must be one of {database.PIPELINE_TYPES}")
    database.update_autopublish_settings(pipeline_type, payload.enabled, payload.max_clips, payload.cooldown_seconds)
    return database.get_autopublish_settings(pipeline_type)


@app.get("/voices")
async def get_voices():
    # Listing ElevenLabs voices costs nothing on their end (only
    # synthesis does) -- safe to always fetch, even for jobs that'll
    # end up using Piper. Empty list if ELEVENLABS_API_KEY isn't set.
    return {
        "piper_voices": list_available_voices(),
        "elevenlabs_voices": elevenlabs_tts.list_available_voices(),
    }


@app.post("/ranking/export-capcut")
async def export_ranking_capcut(payload: ExportCapCutRequest):
    from workers import capcut_draft_exporter
    try:
        result = await asyncio.to_thread(
            capcut_draft_exporter.export_capcut_draft,
            payload.banner,
            payload.clips,
            payload.labels,
            payload.clip_sfx,
            payload.hook_text,
            payload.hook_voice_path,
            payload.use_discord_join,
            payload.use_qkthr_bgm,
            payload.natural_pacing,
        )
        return {"ok": True, **result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/content-jobs", response_model=ContentJobOut)
async def create_content_job(payload: CreateContentJobRequest):
    job_id = str(uuid.uuid4())
    if payload.pipeline_type == "ranking":
        # You supply the clips; this one only assembles them. No
        # sourcing, no relevance scoring, no segment picking -- see
        # ranking_pipeline.py's docstring for why that split is
        # deliberate rather than a limitation.
        if not payload.clips:
            raise HTTPException(status_code=400, detail="a ranking job needs at least one clip path")
        database.create_content_job(
            job_id, payload.niche_prompt or payload.banner, payload.voice_id,
            pipeline_type="ranking", voice_engine="none", initial_status="PREPARING",
        )
        asyncio.create_task(ranking_pipeline.run_content_job_in_background(
            job_id, payload.banner or payload.niche_prompt,
            payload.clips, payload.labels, payload.clip_sfx,
            payload.hook_text, payload.hook_voice_path,
        ))
    elif payload.pipeline_type == "topfive":
        # niche_prompt doubles as the topic string for this pipeline_type.
        database.create_content_job(
            job_id, payload.niche_prompt, payload.voice_id,
            pipeline_type="topfive", voice_engine=payload.voice_engine, initial_status="SEARCHING",
        )
        asyncio.create_task(topfive_pipeline.run_content_job_in_background(
            job_id, payload.niche_prompt, payload.voice_id, payload.voice_engine,
            payload.source_mode,
        ))
    else:
        database.create_content_job(job_id, payload.niche_prompt, payload.voice_id)
        asyncio.create_task(run_content_job_in_background(job_id, payload.niche_prompt, payload.voice_id))
    return database.get_content_job(job_id)


@app.get("/content-jobs", response_model=list[ContentJobOut])
async def list_content_jobs():
    return database.list_content_jobs()


@app.get("/content-jobs/{job_id}", response_model=ContentJobOut)
async def get_content_job(job_id: str):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    return job


@app.post("/content-jobs/{job_id}/pause", response_model=ContentJobOut)
async def pause_content_job(job_id: str):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"cannot pause a job that is already {job['status']}")
    if job["paused"]:
        raise HTTPException(status_code=400, detail="job is already paused")
    job_control.pause(job_id)
    database.set_content_job_paused(job_id, True)
    _broadcast_control_event(job_id, "paused", job["status"], True)
    return database.get_content_job(job_id)


@app.post("/content-jobs/{job_id}/resume", response_model=ContentJobOut)
async def resume_content_job(job_id: str):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"cannot resume a job that is already {job['status']}")
    if not job["paused"]:
        raise HTTPException(status_code=400, detail="job is not paused")
    job_control.resume(job_id)
    database.set_content_job_paused(job_id, False)
    _broadcast_control_event(job_id, "resumed", job["status"], False)
    return database.get_content_job(job_id)


@app.post("/content-jobs/{job_id}/stop", response_model=ContentJobOut)
async def stop_content_job(job_id: str):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    if job["status"] in _TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail=f"job is already {job['status']}")
    job_control.stop(job_id)
    database.update_content_job_status(job_id, "STOPPED")
    database.set_content_job_paused(job_id, False)
    _broadcast_control_event(job_id, "stopped", "STOPPED", False)
    return database.get_content_job(job_id)


@app.post("/content-jobs/{job_id}/dismiss", response_model=ContentJobOut)
async def dismiss_content_job(job_id: str):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    if job["status"] != "ERROR":
        raise HTTPException(status_code=400, detail="only an ERROR job can be dismissed")
    database.dismiss_content_job(job_id)
    return database.get_content_job(job_id)


@app.post("/content-jobs/{job_id}/autofill-metadata")
async def autofill_content_job_metadata(job_id: str):
    """
    "Autofill" button on the publish form: asks the local LLM for an
    optimized title (hashtags baked into the title text itself) +
    description + tag hashtags for this job, persists them onto the
    job row (same place script_agent.py's SCRIPTING-stage metadata
    lives for "generate" jobs), and returns the result so the form can
    populate its fields immediately without a second fetch.
    """
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")

    topic = job.get("niche_prompt") or job.get("title") or "this video"
    log = _make_publish_logger(job_id)
    metadata = await asyncio.to_thread(
        publish_metadata_agent.generate_publish_metadata,
        topic, job.get("title") or "", job.get("description") or "", log,
    )

    database.update_content_job_metadata(job_id, metadata["title"], metadata["description"], metadata["hashtags"])
    return metadata


@app.post("/content-jobs/{job_id}/publish")
async def publish_content_job(job_id: str, payload: PublishContentJobRequest):
    job = database.get_content_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="content job not found")
    if not job.get("output_path"):
        raise HTTPException(status_code=400, detail="video not ready")
    if job.get("published_at"):
        raise HTTPException(status_code=400, detail="this content job has already been published")

    video_path = Path(job["output_path"])
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="video file missing on disk")

    # job's own pipeline_type ("generate" or "topfive") -- NOT hardcoded
    # to "generate" -- each has its own independent sticky channel
    # selection (see database.PIPELINE_TYPES).
    job_pipeline_type = job.get("pipeline_type", "generate")
    channel_id = payload.channel_id or database.get_pipeline_channel_selection(job_pipeline_type)
    if not channel_id:
        raise HTTPException(
            status_code=400,
            detail=f"no YouTube channel selected for the {job_pipeline_type} tab -- pick one in the channel switcher first",
        )

    title = payload.title or job.get("title") or "Untitled"
    description = payload.description if payload.description is not None else (job.get("description") or "")
    hashtags = payload.hashtags if payload.hashtags is not None else job.get("hashtags", [])

    log = _make_publish_logger(job_id)
    result = await publish_clip(video_path, title, description, hashtags, channel_id, log)

    youtube_result = result.get("youtube", {})
    if youtube_result.get("success"):
        database.mark_content_job_published(job_id, youtube_result["id_or_url"], channel_id)

    return result


@app.get("/content-jobs/{job_id}/video")
async def get_content_job_video(job_id: str):
    job = database.get_content_job(job_id)
    if not job or not job.get("output_path"):
        raise HTTPException(status_code=404, detail="video not ready")
    video_path = Path(job["output_path"])
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="video file missing on disk")
    return FileResponse(video_path, media_type="video/mp4")


@app.get("/trends/niches", response_model=list[TrendNicheOut])
async def list_trend_niches():
    return database.list_trend_niches()


@app.post("/trends/niches", response_model=TrendNicheOut)
async def add_trend_niche(payload: CreateTrendNicheRequest):
    niche_prompt = payload.niche_prompt.strip()
    if not niche_prompt:
        raise HTTPException(status_code=400, detail="niche_prompt cannot be empty")
    existing = database.list_trend_niches()
    if any(n["niche_prompt"].lower() == niche_prompt.lower() for n in existing):
        raise HTTPException(status_code=400, detail="this niche is already being watched")

    niche_id = str(uuid.uuid4())
    database.create_trend_niche(niche_id, niche_prompt)
    return database.get_trend_niche(niche_id)


@app.delete("/trends/niches/{niche_id}")
async def remove_trend_niche(niche_id: str):
    database.delete_trend_niche(niche_id)
    return {"ok": True}


@app.get("/trends/settings", response_model=TrendSettingsOut)
async def get_trend_settings():
    return database.get_trend_settings()


@app.post("/trends/settings", response_model=TrendSettingsOut)
async def update_trend_settings(payload: UpdateTrendSettingsRequest):
    database.update_trend_settings(payload.auto_queue_enabled, payload.poll_interval_seconds)
    return database.get_trend_settings()


@app.get("/trends/suggestions", response_model=list[TrendSuggestionOut])
async def list_trend_suggestions():
    return database.list_trend_suggestions()


@app.post("/trends/suggestions/{suggestion_id}/queue", response_model=ContentJobOut)
async def queue_trend_suggestion(suggestion_id: str, payload: QueueTrendSuggestionRequest):
    """Manual one-click queue from a suggestion -- reuses the exact same
    create+dispatch shape as POST /content-jobs, just sourcing the
    topic/niche_prompt from the suggestion's own title instead of
    user-typed text. Works for either pipeline_type regardless of the
    trends bot's own auto-queue setting."""
    suggestion = database.get_trend_suggestion(suggestion_id)
    if not suggestion:
        raise HTTPException(status_code=404, detail="trend suggestion not found")

    job_id = str(uuid.uuid4())
    if payload.pipeline_type == "topfive":
        database.create_content_job(
            job_id, suggestion["title"], payload.voice_id,
            pipeline_type="topfive", voice_engine=payload.voice_engine, initial_status="SEARCHING",
        )
        asyncio.create_task(topfive_pipeline.run_content_job_in_background(
            job_id, suggestion["title"], payload.voice_id, payload.voice_engine,
        ))
    else:
        database.create_content_job(job_id, suggestion["title"], payload.voice_id)
        asyncio.create_task(run_content_job_in_background(job_id, suggestion["title"], payload.voice_id))

    database.mark_trend_suggestion_queued(suggestion_id)
    return database.get_content_job(job_id)


# --- Podcast Scout: per-destination-channel inferred source channels
# (or a one-time bootstrap niche when there's no publish history yet)
# + recommended-episode suggestions. "channels" here are AUTO-INFERRED,
# never user-typed -- see podcast_scout.py's docstring. ---

@app.get("/podcast-scout/channels", response_model=list[PodcastWatchChannelOut])
async def list_podcast_watch_channels(destination_channel_id: str | None = None):
    return database.list_podcast_watch_channels(destination_channel_id)


@app.delete("/podcast-scout/channels/{channel_id}")
async def remove_podcast_watch_channel(channel_id: str):
    """Excludes a wrongly-inferred (or no-longer-relevant) source --
    it'll be re-inferred fresh on the next poll cycle if the publish-
    history pattern that originally produced it is still there."""
    database.delete_podcast_watch_channel(channel_id)
    return {"ok": True}


@app.get("/podcast-scout/channels/{destination_channel_id}/niche", response_model=PodcastScoutChannelNicheOut | None)
async def get_podcast_scout_channel_niche(destination_channel_id: str):
    return database.get_podcast_scout_channel_niche(destination_channel_id)


@app.post("/podcast-scout/channels/{destination_channel_id}/niche", response_model=PodcastScoutChannelNicheOut)
async def set_podcast_scout_channel_niche(destination_channel_id: str, payload: SetPodcastScoutChannelNicheRequest):
    """One-time bootstrap niche for a destination channel with no
    publish history yet to infer a source from -- see
    podcast_scout.py's docstring. Ignored once real publish history
    exists (inference takes over), but harmless to leave set."""
    niche_prompt = payload.niche_prompt.strip()
    if not niche_prompt:
        raise HTTPException(status_code=400, detail="niche_prompt cannot be empty")
    channel = database.get_youtube_channel(destination_channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    database.set_podcast_scout_channel_niche(destination_channel_id, niche_prompt)
    return database.get_podcast_scout_channel_niche(destination_channel_id)


@app.delete("/podcast-scout/channels/{destination_channel_id}/niche")
async def delete_podcast_scout_channel_niche(destination_channel_id: str):
    database.delete_podcast_scout_channel_niche(destination_channel_id)
    return {"ok": True}


@app.post("/podcast-scout/channels/{destination_channel_id}/check-now")
async def check_podcast_scout_channel_now(destination_channel_id: str):
    """Manual trigger for one destination channel, independent of the
    background loop's own PODCAST_SCOUT_POLL_INTERVAL_SECONDS schedule
    -- e.g. right after setting a bootstrap niche, so you're not stuck
    waiting up to an hour (or restarting the backend) just to see it
    run once. Fires the exact same check the background loop itself
    runs; returns immediately, the check continues in the background
    (watch the live log / re-fetch suggestions after a few seconds)."""
    channel = database.get_youtube_channel(destination_channel_id)
    if not channel:
        raise HTTPException(status_code=404, detail="channel not found")
    asyncio.create_task(podcast_scout.check_one_destination_channel(channel))
    return {"ok": True}


@app.get("/podcast-scout/settings", response_model=PodcastScoutSettingsOut)
async def get_podcast_scout_settings():
    return database.get_podcast_scout_settings()


@app.post("/podcast-scout/settings", response_model=PodcastScoutSettingsOut)
async def update_podcast_scout_settings(payload: UpdatePodcastScoutSettingsRequest):
    database.update_podcast_scout_settings(payload.poll_interval_seconds)
    return database.get_podcast_scout_settings()


@app.get("/podcast-scout/suggestions", response_model=list[PodcastSuggestionOut])
async def list_podcast_suggestions():
    return database.list_podcast_suggestions()


@app.post("/podcast-scout/suggestions/{suggestion_id}/queue", response_model=JobOut)
async def queue_podcast_suggestion(suggestion_id: str, payload: QueuePodcastSuggestionRequest):
    """One-click queue from a Podcast Scout suggestion -- creates a
    regular clip job (same shape as POST /jobs) sourcing the URL from
    the suggestion instead of a pasted link."""
    suggestion = database.get_podcast_suggestion(suggestion_id)
    if not suggestion:
        raise HTTPException(status_code=404, detail="podcast suggestion not found")

    job_id = str(uuid.uuid4())
    database.create_job(job_id, suggestion["video_url"], payload.mode)
    asyncio.create_task(run_job_in_background(job_id, suggestion["video_url"], payload.mode))
    database.mark_podcast_suggestion_queued(suggestion_id)
    return database.get_job(job_id)


# --- channel_replicator.py: analyze any public channel's niche/formula ---

@app.get("/channel-analyzer/analyses", response_model=list[ChannelAnalysisOut])
async def list_channel_analyses():
    return database.list_channel_analyses()


@app.get("/channel-analyzer/analyses/{analysis_id}", response_model=ChannelAnalysisOut)
async def get_channel_analysis(analysis_id: str):
    analysis = database.get_channel_analysis(analysis_id)
    if not analysis:
        raise HTTPException(status_code=404, detail="channel analysis not found")
    return analysis


@app.post("/channel-analyzer/analyses", response_model=ChannelAnalysisOut)
async def create_channel_analysis(payload: AnalyzeChannelRequest):
    channel_input = payload.channel_input.strip()
    if not channel_input:
        raise HTTPException(status_code=400, detail="channel_input cannot be empty")

    analysis_id = str(uuid.uuid4())
    analysis = database.create_channel_analysis(analysis_id, channel_input)
    asyncio.create_task(channel_replicator.run_channel_analysis(analysis_id, channel_input))
    return analysis


@app.delete("/channel-analyzer/analyses/{analysis_id}")
async def remove_channel_analysis(analysis_id: str):
    database.delete_channel_analysis(analysis_id)
    return {"ok": True}


@app.websocket("/ws/logs")
async def websocket_logs(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)