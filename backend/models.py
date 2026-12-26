"""
models.py
---------
Pydantic models define the *shape* of data crossing the HTTP boundary.
"""

from pydantic import BaseModel


class CreateJobRequest(BaseModel):
    url: str
    mode: str = "podcast"
    # Selects a per-niche config profile (scoring prompt, Whisper
    # hotwords, output naming, diarization default) layered on top of
    # `mode` -- see niches/__init__.py. "default" reproduces the exact
    # behavior every job had before this field existed.
    niche: str = "default"


class ClipOut(BaseModel):
    id: str
    start_seconds: float
    end_seconds: float
    score: float
    file_path: str | None = None
    published_at: float | None = None
    youtube_video_id: str | None = None
    enhanced_at: float | None = None


class EnhanceEntry(BaseModel):
    # URL (http/https -- downloaded via yt-dlp) or a local file path
    # already on disk -- see workers/clip_enhancer.py's resolve_source().
    source: str
    start_seconds: float
    end_seconds: float
    scale: float = 1.0     # 0-1 -- full-frame cover fraction (split=="none"), or the INSERT's height fraction when split
    zoom: float = 1.0      # >=1, crop-in tightness on the source itself
    focus_x: float = 50    # 0-100, crop window's horizontal position (0=left, 50=center, 100=right)
    focus_y: float = 50    # 0-100, crop window's vertical position (0=top, 50=center, 100=bottom)
    # "none" (default) = today's cover/inset behavior. "top"/"bottom" =
    # true half-screen split -- the CLIP's own footage fills the other
    # half (visible, not covered), for a reaction-short format (e.g.
    # talking-head clip + the actual scene being discussed).
    split: str = "none"
    # Optional title card, straddling the split seam (or frame-centered
    # when split=="none") -- you type the exact text; see
    # workers/clip_enhancer.py's _apply_title_card().
    title_line1: str = ""      # e.g. show/topic name
    title_line2: str = ""      # e.g. the highlighted phrase/theory
    title_citation: str = ""   # e.g. "(EPISODE 261) 1:40:25-1:46:51"


class EnhanceClipRequest(BaseModel):
    entries: list[EnhanceEntry]


class PublishRequest(BaseModel):
    # Deliberately NOT auto-filled from the source video's own metadata --
    # this should be YOUR campaign brief's required title/caption/hashtags.
    title: str
    description: str
    hashtags: list[str] = []
    # Optional override: if omitted, the publish route resolves the
    # channel from this job's pipeline_type's sticky selection (see
    # pipeline_channel_selection in database.py). Passing this lets a
    # single publish target a different channel than the tab default
    # without changing the tab's sticky selection.
    channel_id: str | None = None


class PublishContentJobRequest(BaseModel):
    # All optional -- content_jobs already has title/description/hashtags
    # generated during SCRIPTING; these override that stored metadata
    # for this specific publish if provided.
    title: str | None = None
    description: str | None = None
    hashtags: list[str] | None = None
    channel_id: str | None = None


class JobOut(BaseModel):
    id: str
    url: str
    mode: str
    niche: str = "default"
    status: str
    paused: bool = False
    error: str | None = None
    created_at: float
    updated_at: float
    dismissed_at: float | None = None


class AutopublishSettingsOut(BaseModel):
    pipeline_type: str
    enabled: bool
    max_clips: int
    cooldown_seconds: int
    # NULL until the switch has been turned on at least once. Once set,
    # Autopublish only considers clips/content jobs created AFTER this
    # timestamp -- it never reaches back into a pre-existing backlog
    # (see database.py's update_autopublish_settings() docstring).
    watermark_at: float | None = None


class AutopublishSettingsUpdate(BaseModel):
    # pipeline_type comes from the URL path, not the body -- see
    # POST /autopublish/settings/{pipeline_type} in main.py.
    enabled: bool
    max_clips: int
    cooldown_seconds: int


class YoutubeChannelOut(BaseModel):
    id: str
    label: str
    created_at: float
    channel_url: str | None = None


class CreateChannelRequest(BaseModel):
    label: str  # your own name for this channel, e.g. "Main channel"
    # Optional real YouTube channel URL/handle -- the OAuth flow this
    # endpoint runs is upload-only and never learns the real channel
    # identity (channel_id below is a locally-generated uuid), so this is
    # the only way the app finds out. Powers channel_warmup's account-age
    # auto-detect (see workers/channel_scraper.fetch_channel_joined_date).
    channel_url: str | None = None


class ChannelSelectionOut(BaseModel):
    pipeline_type: str
    channel_id: str | None = None


class ChannelUploadStatusOut(BaseModel):
    channel_id: str
    label: str
    last_published_at: float | None = None
    hours_since_last_upload: float | None = None
    is_stale: bool
    threshold_hours: float


# --- channel_warmup.py: daily engagement-checklist tracking ---

class ChannelWarmupOut(BaseModel):
    channel_id: str
    niche_prompt: str
    account_age_hint: str | None = None
    active: bool
    tasks: list[str]
    today_date: str
    today_tasks_done: list[bool]
    streak: int
    days_tracked: int
    status: str  # "warming" | "ready"
    last_assessment_reasoning: str | None = None
    last_assessment_suggestion: str | None = None
    last_assessed_at: float | None = None
    started_at: float


class StartChannelWarmupRequest(BaseModel):
    niche_prompt: str
    account_age_hint: str | None = None


class ChannelWarmupDetectOut(BaseModel):
    niche_prompt: str | None = None
    niche_source: str | None = None  # "publish_history" | "channel_videos" | None
    account_age_hint: str | None = None
    age_source: str | None = None  # "channel_scrape" | None


class ChannelWarmupReminderOut(BaseModel):
    channel_id: str
    label: str
    today_done: bool
    status: str


class SetChannelSelectionRequest(BaseModel):
    channel_id: str


class ScoutChannelsRequest(BaseModel):
    """Reference channels the topic scout mines for subjects.

    Accepts whatever the operator pastes -- "@AuraShorts67", a bare
    name, or a full youtube.com URL. competitor_scout.set_channels
    normalises; validating here would only mean two places to fix when
    YouTube changes a URL shape.
    """
    channels: list[str] = []


class CreateContentJobRequest(BaseModel):
    niche_prompt: str
    voice_id: str
    # "generate" (default, existing niche-prompt pipeline) or "topfive"
    # (topfive_pipeline.py -- niche_prompt doubles as the topic string).
    pipeline_type: str = "generate"
    # "piper" (free, local, default) or "elevenlabs" (paid, opt-in only
    # -- see workers/elevenlabs_tts.py). Only topfive jobs currently
    # read this; "generate" always uses Piper regardless.
    voice_engine: str = "piper"
    # topfive only. "auto" tries Reddit (native vertical, one moment per
    # post) and falls back to YouTube; "reddit"/"youtube" force one.
    source_mode: str = "auto"

    # --- "ranking" only: you supply the clips, it does the assembly ---
    # Absolute paths to the clip files, ALREADY in countdown order
    # (worst first, best last). Each file is one moment -- nothing is
    # mined out of a long video on this path.
    clips: list[str] = []
    # One short label per clip, same order. These are jokes, not
    # descriptions -- "Max Verstappen" for a toddler in a toy car.
    labels: list[str] = []
    # Optional gag SFX per clip, same order, "" or null for none. Not
    # every clip should get one: in the reference two carry a sound, one
    # carries two, and one carries none at all.
    clip_sfx: list[str | None] = []
    # The on-screen banner. Distinct from niche_prompt, which stays the
    # job's own name in the queue.
    banner: str = ""
    # Optional mid-video hook at Rank #2 (3-chunk 0.43s flash text + voice MP3)
    hook_text: str = ""
    hook_voice_path: str | None = None


class ExportCapCutRequest(BaseModel):
    banner: str
    clips: list[str]
    labels: list[str] = []
    clip_sfx: list[str | None] = []
    hook_text: str = ""
    hook_voice_path: str | None = None
    use_discord_join: bool = True
    use_qkthr_bgm: bool = True
    natural_pacing: bool = True


class ContentJobOut(BaseModel):
    id: str
    niche_prompt: str
    voice_id: str
    pipeline_type: str = "generate"
    voice_engine: str = "piper"
    status: str
    paused: bool = False
    error: str | None = None
    title: str | None = None
    description: str | None = None
    hashtags: list[str] = []
    output_path: str | None = None
    published_at: float | None = None
    youtube_video_id: str | None = None
    created_at: float
    updated_at: float
    dismissed_at: float | None = None


# --- trends.py: watched niches, its settings, and discovered suggestions ---

class CreateTrendNicheRequest(BaseModel):
    niche_prompt: str


class TrendNicheOut(BaseModel):
    id: str
    niche_prompt: str
    created_at: float


class TrendSettingsOut(BaseModel):
    auto_queue_enabled: bool
    poll_interval_seconds: int


class UpdateTrendSettingsRequest(BaseModel):
    auto_queue_enabled: bool
    poll_interval_seconds: int


class TrendSuggestionOut(BaseModel):
    id: str
    niche_prompt: str
    title: str
    source: str
    link: str | None = None
    summary: str | None = None
    discovered_at: float
    queued: bool = False


class QueueTrendSuggestionRequest(BaseModel):
    pipeline_type: str = "topfive"
    voice_id: str
    voice_engine: str = "piper"


class PodcastWatchChannelOut(BaseModel):
    id: str
    channel_url: str
    label: str
    created_at: float
    destination_channel_id: str | None = None
    source: str = "inferred"  # "inferred" (from publish history) or "bootstrap" (from a one-time typed niche)


class PodcastScoutSettingsOut(BaseModel):
    poll_interval_seconds: int


class UpdatePodcastScoutSettingsRequest(BaseModel):
    poll_interval_seconds: int


class SetPodcastScoutChannelNicheRequest(BaseModel):
    niche_prompt: str


class PodcastScoutChannelNicheOut(BaseModel):
    destination_channel_id: str
    niche_prompt: str
    created_at: float


class PodcastSuggestionOut(BaseModel):
    id: str
    watch_channel_id: str
    destination_channel_id: str | None = None
    video_url: str
    title: str
    views: int | None = None
    uploaded_at: float | None = None
    recency_score: float | None = None
    velocity_score: float | None = None
    topic_score: float | None = None
    combined_score: float | None = None
    discovered_at: float
    queued: bool = False


class QueuePodcastSuggestionRequest(BaseModel):
    mode: str = "podcast"


# --- channel_replicator.py: saved "analyze this channel" reports ---

class ChannelAnalysisOut(BaseModel):
    id: str
    channel_input: str
    channel_url: str | None = None
    channel_label: str | None = None
    status: str  # "PENDING" | "DONE" | "ERROR"
    error: str | None = None
    niche_summary: str | None = None
    content_pillars: list[str] = []
    title_patterns: str | None = None
    cadence_notes: str | None = None
    replication_playbook: list[str] = []
    sample_videos: list[dict] = []
    created_at: float
    updated_at: float


class AnalyzeChannelRequest(BaseModel):
    channel_input: str  # a full channel URL, an @handle, or plain search text