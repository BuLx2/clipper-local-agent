"""
database.py
-----------
SQLite is the durable source of truth for job state.

AUTOPUBLISH WATERMARK: `autopublish_settings.watermark_at` is the
timestamp at which each pipeline_type's switch was last turned ON. The
background loop (autopublish.py) only considers clips/content jobs
CREATED AFTER this watermark -- flipping the switch on never reaches
back into a backlog of already-finished, unpublished items. This is a
deliberate choice: a backlogged clip may exist unpublished for a
reason (quality wasn't good enough, you just haven't gotten to it),
and turning on the switch for NEW output shouldn't silently sweep up
old items you never explicitly approved. Manual publish remains the
way to deal with backlog.

Threading note: sqlite3 connections aren't safe to share across threads
by default. Because our pipeline work runs in a background thread
(see pipeline.py), every function here opens a short-lived connection,
does its work, and closes it -- rather than holding one connection open
for the app's lifetime. This trades a little performance for correctness
and simplicity.

REMINDER (per this project's established pattern): CREATE TABLE IF NOT
EXISTS does NOT add new columns to an already-existing jobs.db file.
Delete the existing data/jobs.db before restarting the app after this
change, exactly like every prior column addition in this project.
"""

import sqlite3
import json
import time
import uuid
from contextlib import contextmanager

from config import DB_PATH

PIPELINE_TYPES = ("podcast", "movie", "generate", "topfive", "ranking")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'vertical',
                niche TEXT NOT NULL DEFAULT 'default',
                status TEXT NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS clips (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                start_seconds REAL NOT NULL,
                end_seconds REAL NOT NULL,
                score REAL NOT NULL,
                file_path TEXT,
                original_file_path TEXT,
                enhanced_at REAL,
                published_at REAL,
                youtube_video_id TEXT,
                channel_id TEXT,
                transcript_text TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY (job_id) REFERENCES jobs (id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS content_jobs (
                id TEXT PRIMARY KEY,
                niche_prompt TEXT NOT NULL,
                voice_id TEXT NOT NULL,
                pipeline_type TEXT NOT NULL DEFAULT 'generate',
                voice_engine TEXT NOT NULL DEFAULT 'piper',
                status TEXT NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                title TEXT,
                description TEXT,
                hashtags TEXT,
                output_path TEXT,
                published_at REAL,
                youtube_video_id TEXT,
                channel_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        # CREATE TABLE IF NOT EXISTS above doesn't retroactively add
        # columns to an already-existing content_jobs/clips table (this
        # project's usual answer is "delete jobs.db" -- not appropriate
        # here since a real jobs.db can hold actual YouTube channel
        # authorizations and job history someone doesn't want to lose).
        # ALTER TABLE ADD COLUMN is the non-destructive equivalent for
        # these new columns; safe to run every startup. channel_id here
        # is what upload_watchdog.py's "last upload per real channel"
        # query depends on -- without it, a published clip/job only ever
        # recorded THAT it published, never WHICH channel it went to.
        for column_def in ("pipeline_type TEXT NOT NULL DEFAULT 'generate'",
                            "voice_engine TEXT NOT NULL DEFAULT 'piper'",
                            "channel_id TEXT", "dismissed_at REAL"):
            try:
                conn.execute(f"ALTER TABLE content_jobs ADD COLUMN {column_def}")
            except sqlite3.OperationalError:
                pass  # already has this column from a previous run
        for column_def in ("channel_id TEXT", "transcript_text TEXT",
                            "original_file_path TEXT", "enhanced_at REAL"):
            try:
                conn.execute(f"ALTER TABLE clips ADD COLUMN {column_def}")
            except sqlite3.OperationalError:
                pass  # already has this column from a previous run
        # dismissed_at: lets a resolved/stale ERROR job stop permanently
        # tripping Warden's "any_error" check (see agents.py) -- without
        # this, a single failure from weeks ago keeps Warden red forever
        # since jobs/content_jobs rows are never deleted.
        for column_def in ("niche TEXT NOT NULL DEFAULT 'default'", "dismissed_at REAL"):
            try:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {column_def}")
            except sqlite3.OperationalError:
                pass  # already has this column from a previous run
        conn.execute("""
            CREATE TABLE IF NOT EXISTS youtube_channels (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                token_filename TEXT NOT NULL UNIQUE,
                created_at REAL NOT NULL
            )
        """)
        # channel_url: OPTIONAL real YouTube channel URL, self-reported at
        # add-channel time -- the upload-only OAuth flow this table backs
        # never learns the real channel identity (channel_id above is just
        # a locally-generated uuid, see youtube_uploader.py), so there's
        # nothing to auto-populate this from. When present, it's what lets
        # channel_scraper.fetch_channel_joined_date auto-detect account age
        # for channel_warmup instead of the owner typing it in.
        for column_def in ("channel_url TEXT",):
            try:
                conn.execute(f"ALTER TABLE youtube_channels ADD COLUMN {column_def}")
            except sqlite3.OperationalError:
                pass  # already has this column from a previous run
        # channel_warmup.py: a daily engagement-checklist tracker for a
        # channel with no history behind it yet -- tasks is the CURRENT
        # checklist (JSON list of strings), regenerated on demand, not
        # daily; channel_warmup_days is the actual day-by-day completion
        # log that assess_warmup_progress reads to judge readiness.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS channel_warmup (
                channel_id TEXT PRIMARY KEY,
                niche_prompt TEXT NOT NULL,
                account_age_hint TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                tasks TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'warming',
                last_assessment_reasoning TEXT,
                last_assessment_suggestion TEXT,
                last_assessed_at REAL,
                started_at REAL NOT NULL,
                FOREIGN KEY (channel_id) REFERENCES youtube_channels (id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS channel_warmup_days (
                id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                date TEXT NOT NULL,
                tasks_done TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (channel_id, date),
                FOREIGN KEY (channel_id) REFERENCES channel_warmup (channel_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pipeline_channel_selection (
                pipeline_type TEXT PRIMARY KEY,
                channel_id TEXT,
                FOREIGN KEY (channel_id) REFERENCES youtube_channels (id)
            )
        """)
        for pt in PIPELINE_TYPES:
            conn.execute(
                "INSERT OR IGNORE INTO pipeline_channel_selection (pipeline_type, channel_id) VALUES (?, NULL)",
                (pt,),
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS autopublish_settings (
                pipeline_type TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0,
                max_clips INTEGER NOT NULL DEFAULT 3,
                cooldown_seconds INTEGER NOT NULL DEFAULT 300,
                watermark_at REAL          -- NULL until first ever enabled
            )
        """)
        for pt in PIPELINE_TYPES:
            conn.execute(
                "INSERT OR IGNORE INTO autopublish_settings "
                "(pipeline_type, enabled, max_clips, cooldown_seconds, watermark_at) "
                "VALUES (?, 0, 3, 300, NULL)",
                (pt,),
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trend_niches (
                id TEXT PRIMARY KEY,
                niche_prompt TEXT NOT NULL UNIQUE,
                created_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trend_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                auto_queue_enabled INTEGER NOT NULL DEFAULT 0,
                poll_interval_seconds INTEGER NOT NULL DEFAULT 3600
            )
        """)
        # Singleton row, auto_queue_enabled defaults OFF -- same "never
        # silently spend/act without opt-in" rule as the ElevenLabs
        # voice_engine switch elsewhere in this project.
        conn.execute(
            "INSERT OR IGNORE INTO trend_settings (id, auto_queue_enabled, poll_interval_seconds) "
            "VALUES (1, 0, 3600)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trend_suggestions (
                id TEXT PRIMARY KEY,
                niche_prompt TEXT NOT NULL,
                title TEXT NOT NULL,
                source TEXT NOT NULL,
                link TEXT,
                summary TEXT,
                discovered_at REAL NOT NULL,
                queued INTEGER NOT NULL DEFAULT 0
            )
        """)
        # podcast_watch_channels rows are now AUTO-INFERRED (or, for a
        # brand-new destination channel with no publish history yet,
        # discovered from a one-time bootstrap niche) -- never typed in
        # directly. destination_channel_id/source are ALTER-added below
        # for the same non-destructive-migration reason as content_jobs'
        # columns above (an existing jobs.db may have rows from the
        # earlier manual-watchlist design).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS podcast_watch_channels (
                id TEXT PRIMARY KEY,
                channel_url TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        for column_def in ("destination_channel_id TEXT", "source TEXT NOT NULL DEFAULT 'inferred'"):
            try:
                conn.execute(f"ALTER TABLE podcast_watch_channels ADD COLUMN {column_def}")
            except sqlite3.OperationalError:
                pass  # already has this column from a previous run
        conn.execute("""
            CREATE TABLE IF NOT EXISTS podcast_scout_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                poll_interval_seconds INTEGER NOT NULL DEFAULT 3600
            )
        """)
        conn.execute(
            "INSERT OR IGNORE INTO podcast_scout_settings (id, poll_interval_seconds) VALUES (1, 3600)"
        )
        # One-time bootstrap niche for a destination channel that has no
        # publish history yet to infer a source from -- see
        # podcast_scout.py's docstring. Once that channel has real
        # publish history, inference takes over and this stops being
        # read (but stays around, harmless, in case it's ever cleared).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS podcast_scout_channel_niche (
                destination_channel_id TEXT PRIMARY KEY,
                niche_prompt TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        # Caches which real YouTube channel a given clip JOB's source
        # video came from -- resolved once via yt-dlp, not re-resolved
        # every podcast_scout poll cycle for the same historical clips.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS job_source_channel_cache (
                job_id TEXT PRIMARY KEY,
                source_channel_url TEXT NOT NULL,
                source_channel_label TEXT,
                resolved_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS podcast_suggestions (
                id TEXT PRIMARY KEY,
                watch_channel_id TEXT NOT NULL,
                destination_channel_id TEXT,
                video_url TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                views INTEGER,
                uploaded_at REAL,
                recency_score REAL,
                velocity_score REAL,
                topic_score REAL,
                combined_score REAL,
                discovered_at REAL NOT NULL,
                queued INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (watch_channel_id) REFERENCES podcast_watch_channels (id)
            )
        """)
        try:
            conn.execute("ALTER TABLE podcast_suggestions ADD COLUMN destination_channel_id TEXT")
        except sqlite3.OperationalError:
            pass  # already has this column from a previous run

        # channel_replicator.py: a saved report for "analyze this public
        # YouTube channel's niche/formula" -- content_pillars/
        # replication_playbook/sample_videos are JSON-encoded lists (same
        # pattern as content_jobs.hashtags below), everything else is a
        # plain scalar filled in once the background analysis finishes
        # (NULL/'PENDING' until then).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS channel_analyses (
                id TEXT PRIMARY KEY,
                channel_input TEXT NOT NULL,
                channel_url TEXT,
                channel_label TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING',
                error TEXT,
                niche_summary TEXT,
                content_pillars TEXT,
                title_patterns TEXT,
                cadence_notes TEXT,
                replication_playbook TEXT,
                sample_videos TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        # Every clip this pipeline has already shipped, keyed by
        # perceptual signature (workers/clip_dedupe.py) and also carrying
        # its source URL. Two keys because the same footage is reposted
        # under many URLs while the same URL can also come back from a
        # later search -- each catches what the other misses, at very
        # different cost.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS used_clips (
                signature TEXT PRIMARY KEY,
                source_url TEXT NOT NULL,
                format_slug TEXT,
                job_id TEXT,
                title TEXT,
                used_at REAL NOT NULL
            )
        """)
        # The URL gate runs before every download, so it must not be a
        # table scan.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_used_clips_url ON used_clips (source_url)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_used_clips_used_at ON used_clips (used_at)"
        )


# --- clip dedupe (workers/clip_dedupe.py, topfive_pipeline.py) ---

def clip_urls_already_used(urls: list[str]) -> set[str]:
    """Which of these source URLs have already been shipped.

    Batched deliberately: the caller is filtering a whole candidate pool
    at once, and one query beats N round-trips even against SQLite.
    """
    if not urls:
        return set()
    with get_conn() as conn:
        placeholders = ",".join("?" * len(urls))
        rows = conn.execute(
            f"SELECT source_url FROM used_clips WHERE source_url IN ({placeholders})",
            list(urls),
        ).fetchall()
        return {r["source_url"] for r in rows}


def list_recent_clip_signatures(max_age_seconds: float) -> list[dict]:
    """Signatures used within the window, newest first.

    Returned whole rather than compared in SQL because the comparison is
    a Hamming distance over 2048 bits -- SQLite has no cheap way to
    express that, and the row count here is small (one row per published
    clip, bounded by the lookback window).
    """
    cutoff = time.time() - float(max_age_seconds)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM used_clips WHERE used_at >= ? ORDER BY used_at DESC",
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]


def record_used_clip(signature: str, source_url: str, format_slug: str | None,
                     job_id: str | None, title: str | None):
    """INSERT OR REPLACE: re-recording a signature refreshes its
    used_at, which is what the lookback window should see -- a clip used
    again today is recent, whatever its first use was."""
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO used_clips "
            "(signature, source_url, format_slug, job_id, title, used_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (signature, source_url, format_slug, job_id, title, time.time()),
        )


def create_job(job_id: str, url: str, mode: str = "vertical", niche: str = "default"):
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO jobs (id, url, mode, niche, status, paused, error, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'QUEUED', 0, NULL, ?, ?)",
            (job_id, url, mode, niche, now, now),
        )


def update_job_status(job_id: str, status: str, error: str | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error, time.time(), job_id),
        )


def set_job_paused(job_id: str, paused: bool):
    with get_conn() as conn:
        conn.execute(
            "UPDATE jobs SET paused = ?, updated_at = ? WHERE id = ?",
            (1 if paused else 0, time.time(), job_id),
        )


def dismiss_job(job_id: str):
    """Acknowledges an ERROR job so it stops counting toward Warden's
    village-wide error status (see agents.py) -- the row itself is left
    in place, same as every other terminal job, this just marks it as
    "already seen/handled" rather than deleting history."""
    with get_conn() as conn:
        conn.execute("UPDATE jobs SET dismissed_at = ? WHERE id = ?", (time.time(), job_id))


def list_jobs():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]


def get_job(job_id: str):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(row) if row else None


def add_clip(clip_id: str, job_id: str, start: float, end: float, score: float, file_path: str,
              transcript_text: str = ""):
    # original_file_path is set ONCE here, to the same value as file_path,
    # and never touched again (see mark_clip_enhanced) -- Enhance always
    # renders from this pristine reference so repeat Enhance runs with a
    # different entry list don't compound edits on top of a previous pass.
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO clips (id, job_id, start_seconds, end_seconds, score, file_path, original_file_path, transcript_text, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (clip_id, job_id, start, end, score, file_path, file_path, transcript_text, time.time()),
        )


def list_clips_for_job(job_id: str):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM clips WHERE job_id = ? ORDER BY score DESC", (job_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def mark_clip_published(clip_id: str, youtube_video_id: str, channel_id: str | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE clips SET published_at = ?, youtube_video_id = ?, channel_id = ? WHERE id = ?",
            (time.time(), youtube_video_id, channel_id, clip_id),
        )


def mark_clip_enhanced(clip_id: str, file_path: str):
    # original_file_path is deliberately NOT touched here -- see add_clip's
    # comment. Only the served/playable file_path advances.
    with get_conn() as conn:
        conn.execute(
            "UPDATE clips SET file_path = ?, enhanced_at = ? WHERE id = ?",
            (file_path, time.time(), clip_id),
        )


def list_unpublished_clips(pipeline_type: str, created_after: float | None = None):
    """
    Every clip belonging to a DONE job of the given pipeline_type that
    hasn't been published yet. When `created_after` is given (the
    tab's autopublish watermark), only clips whose OWN created_at is
    strictly after that timestamp are included -- this is what stops
    Autopublish from reaching back into a pre-existing backlog when the
    switch is turned on; manual publish is unaffected by this filter.
    """
    mode_clause = "jobs.mode = 'movie'" if pipeline_type == "movie" else "jobs.mode != 'movie'"
    query = f"""
        SELECT clips.* FROM clips
        JOIN jobs ON clips.job_id = jobs.id
        WHERE jobs.status = 'DONE' AND clips.published_at IS NULL AND {mode_clause}
    """
    params = []
    if created_after is not None:
        query += " AND clips.created_at > ?"
        params.append(created_after)
    query += " ORDER BY clips.created_at ASC"

    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


# --- content_jobs: the research -> script -> voiceover -> visuals -> assemble pipeline ---

def create_content_job(job_id: str, niche_prompt: str, voice_id: str,
                        pipeline_type: str = "generate", voice_engine: str = "piper",
                        initial_status: str = "RESEARCHING"):
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO content_jobs (id, niche_prompt, voice_id, pipeline_type, voice_engine, status, "
            "paused, error, title, description, hashtags, output_path, published_at, youtube_video_id, "
            "created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, ?, ?)",
            (job_id, niche_prompt, voice_id, pipeline_type, voice_engine, initial_status, now, now),
        )


def update_content_job_status(job_id: str, status: str, error: str | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE content_jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error, time.time(), job_id),
        )


def dismiss_content_job(job_id: str):
    """Content-job counterpart of dismiss_job() -- see its docstring."""
    with get_conn() as conn:
        conn.execute("UPDATE content_jobs SET dismissed_at = ? WHERE id = ?", (time.time(), job_id))


def set_content_job_paused(job_id: str, paused: bool):
    with get_conn() as conn:
        conn.execute(
            "UPDATE content_jobs SET paused = ?, updated_at = ? WHERE id = ?",
            (1 if paused else 0, time.time(), job_id),
        )


def update_content_job_metadata(job_id: str, title: str, description: str, hashtags: list[str]):
    with get_conn() as conn:
        conn.execute(
            "UPDATE content_jobs SET title = ?, description = ?, hashtags = ?, updated_at = ? WHERE id = ?",
            (title, description, json.dumps(hashtags), time.time(), job_id),
        )


def set_content_job_output(job_id: str, output_path: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE content_jobs SET output_path = ?, updated_at = ? WHERE id = ?",
            (output_path, time.time(), job_id),
        )


def mark_content_job_published(job_id: str, youtube_video_id: str, channel_id: str | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE content_jobs SET published_at = ?, youtube_video_id = ?, channel_id = ? WHERE id = ?",
            (time.time(), youtube_video_id, channel_id, job_id),
        )


def list_all_published_video_ids() -> list[str]:
    """Every real YouTube video ID this app has ever published, across
    both clips and content_jobs -- lets the (separate, read-only)
    YouTube analyzer account system cross-reference "was this video of
    mine actually published through Aquamarine" purely by video ID, with
    no need to unify it with the upload-side youtube_channels identity
    system at all."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT youtube_video_id FROM clips WHERE youtube_video_id IS NOT NULL
            UNION
            SELECT youtube_video_id FROM content_jobs WHERE youtube_video_id IS NOT NULL
        """).fetchall()
        return [r["youtube_video_id"] for r in rows]


def list_unpublished_content_jobs(created_after: float | None = None, pipeline_type: str | None = None):
    """Content Engine equivalent of list_unpublished_clips() -- same
    watermark filtering via `created_after`. `pipeline_type` scopes
    this to just "generate" or just "topfive" jobs -- both live in this
    same table now, and autopublish must never cross-contaminate the
    two independent tabs' batches."""
    query = """
        SELECT * FROM content_jobs
        WHERE status = 'DONE' AND published_at IS NULL AND output_path IS NOT NULL
    """
    params = []
    if created_after is not None:
        query += " AND created_at > ?"
        params.append(created_after)
    if pipeline_type is not None:
        query += " AND pipeline_type = ?"
        params.append(pipeline_type)
    query += " ORDER BY created_at ASC"

    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [_deserialize_content_job(dict(r)) for r in rows]


def list_content_jobs():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM content_jobs ORDER BY created_at DESC").fetchall()
        return [_deserialize_content_job(dict(r)) for r in rows]


def get_content_job(job_id: str):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM content_jobs WHERE id = ?", (job_id,)).fetchone()
        return _deserialize_content_job(dict(row)) if row else None


def _deserialize_content_job(row: dict) -> dict:
    row["hashtags"] = json.loads(row["hashtags"]) if row.get("hashtags") else []
    return row


# --- youtube_channels: authorized accounts, and which tab has which selected ---

def create_youtube_channel(channel_id: str, label: str, token_filename: str, channel_url: str | None = None):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO youtube_channels (id, label, token_filename, created_at, channel_url) VALUES (?, ?, ?, ?, ?)",
            (channel_id, label, token_filename, time.time(), channel_url),
        )


def set_youtube_channel_url(channel_id: str, channel_url: str | None):
    with get_conn() as conn:
        conn.execute("UPDATE youtube_channels SET channel_url = ? WHERE id = ?", (channel_url, channel_id))


def list_youtube_channels():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM youtube_channels ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]


def get_youtube_channel(channel_id: str):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM youtube_channels WHERE id = ?", (channel_id,)).fetchone()
        return dict(row) if row else None


def get_recent_niche_for_channel(channel_id: str) -> str | None:
    """Best-effort niche auto-detect for channel_warmup.detect(): reuses
    whatever niche this channel already has REAL publish history under,
    so a channel that's already been posting through the app doesn't
    need its niche typed in twice. content_jobs.niche_prompt is
    free-text and the better source when available; clips->jobs.niche is
    just a short config slug (e.g. "anime_debate", "default") -- only
    used as a fallback, and skipped entirely if it's still the
    unconfigured default."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT niche_prompt FROM content_jobs WHERE channel_id = ? "
            "ORDER BY COALESCE(published_at, created_at) DESC LIMIT 1",
            (channel_id,),
        ).fetchone()
        if row and row["niche_prompt"]:
            return row["niche_prompt"]

        row = conn.execute(
            "SELECT jobs.niche AS niche FROM clips "
            "JOIN jobs ON jobs.id = clips.job_id "
            "WHERE clips.channel_id = ? "
            "ORDER BY COALESCE(clips.published_at, clips.created_at) DESC LIMIT 1",
            (channel_id,),
        ).fetchone()
        if row and row["niche"] and row["niche"] != "default":
            return row["niche"]
        return None


def delete_youtube_channel(channel_id: str):
    """Removing a channel un-selects it anywhere it was the active
    publish target (pipeline_channel_selection falls back to NULL, same
    state a fresh install starts in) -- clips/content_jobs that already
    published through it keep their channel_id as a historical record,
    same reasoning as delete_podcast_watch_channel never touching past
    activity, just the forward-looking registration."""
    with get_conn() as conn:
        conn.execute("UPDATE pipeline_channel_selection SET channel_id = NULL WHERE channel_id = ?", (channel_id,))
        conn.execute("DELETE FROM youtube_channels WHERE id = ?", (channel_id,))


def get_channel_upload_status() -> list[dict]:
    """
    For every authorized channel: the most recent published_at across
    BOTH clips and content_jobs (a real channel doesn't care which
    pipeline produced a video -- see upload_watchdog.py's docstring for
    why this is deliberately per-channel, not per-pipeline-type), plus
    hours_since_last_upload (None if the channel has never published
    anything at all).
    """
    with get_conn() as conn:
        channels = [dict(r) for r in conn.execute("SELECT * FROM youtube_channels ORDER BY created_at ASC").fetchall()]
        rows = conn.execute("""
            SELECT channel_id, MAX(published_at) AS last_published_at FROM (
                SELECT channel_id, published_at FROM clips WHERE channel_id IS NOT NULL AND published_at IS NOT NULL
                UNION ALL
                SELECT channel_id, published_at FROM content_jobs WHERE channel_id IS NOT NULL AND published_at IS NOT NULL
            )
            GROUP BY channel_id
        """).fetchall()
        last_by_channel = {r["channel_id"]: r["last_published_at"] for r in rows}

    now = time.time()
    result = []
    for ch in channels:
        last_at = last_by_channel.get(ch["id"])
        hours_since = ((now - last_at) / 3600.0) if last_at is not None else None
        result.append({
            "channel_id": ch["id"],
            "label": ch["label"],
            "last_published_at": last_at,
            "hours_since_last_upload": hours_since,
        })
    return result


def get_pipeline_channel_selection(pipeline_type: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT channel_id FROM pipeline_channel_selection WHERE pipeline_type = ?", (pipeline_type,)
        ).fetchone()
        return row["channel_id"] if row else None


def list_pipeline_channel_selections() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM pipeline_channel_selection").fetchall()
        return {r["pipeline_type"]: r["channel_id"] for r in rows}


def set_pipeline_channel_selection(pipeline_type: str, channel_id: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE pipeline_channel_selection SET channel_id = ? WHERE pipeline_type = ?",
            (channel_id, pipeline_type),
        )


# --- autopublish_settings: one independent switch + two dials + a
# watermark PER pipeline_type ---

def get_autopublish_settings(pipeline_type: str) -> dict:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM autopublish_settings WHERE pipeline_type = ?", (pipeline_type,)
        ).fetchone()
        return dict(row)


def list_autopublish_settings() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM autopublish_settings").fetchall()
        return [dict(r) for r in rows]


def update_autopublish_settings(pipeline_type: str, enabled: bool, max_clips: int, cooldown_seconds: int):
    """
    WATERMARK BEHAVIOR: if this call is turning the switch from OFF to
    ON, watermark_at is stamped to NOW -- this is what makes "turning
    autopublish on" mean "only NEW items from this point forward," not
    "sweep the existing backlog." Toggling settings while ALREADY on
    (e.g. just changing max_clips) does NOT touch the watermark. Turning
    it off and back on again DOES re-stamp it (each new "on" period
    only reaches back to when THAT period started).
    """
    with get_conn() as conn:
        current = conn.execute(
            "SELECT enabled FROM autopublish_settings WHERE pipeline_type = ?", (pipeline_type,)
        ).fetchone()
        was_enabled = bool(current["enabled"]) if current else False
        turning_on = enabled and not was_enabled

        if turning_on:
            conn.execute(
                "UPDATE autopublish_settings SET enabled = ?, max_clips = ?, cooldown_seconds = ?, watermark_at = ? "
                "WHERE pipeline_type = ?",
                (1 if enabled else 0, max_clips, cooldown_seconds, time.time(), pipeline_type),
            )
        else:
            conn.execute(
                "UPDATE autopublish_settings SET enabled = ?, max_clips = ?, cooldown_seconds = ? "
                "WHERE pipeline_type = ?",
                (1 if enabled else 0, max_clips, cooldown_seconds, pipeline_type),
            )


# --- trends.py: watched niches, its one settings row, and discovered
# suggestions ---

def create_trend_niche(niche_id: str, niche_prompt: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO trend_niches (id, niche_prompt, created_at) VALUES (?, ?, ?)",
            (niche_id, niche_prompt, time.time()),
        )


def get_trend_niche(niche_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trend_niches WHERE id = ?", (niche_id,)).fetchone()
        return dict(row) if row else None


def list_trend_niches() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM trend_niches ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]


def delete_trend_niche(niche_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM trend_niches WHERE id = ?", (niche_id,))


def get_trend_settings() -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trend_settings WHERE id = 1").fetchone()
        return dict(row)


def update_trend_settings(auto_queue_enabled: bool, poll_interval_seconds: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE trend_settings SET auto_queue_enabled = ?, poll_interval_seconds = ? WHERE id = 1",
            (1 if auto_queue_enabled else 0, poll_interval_seconds),
        )


def upsert_trend_suggestion(suggestion_id: str, niche_prompt: str, title: str,
                             source: str, link: str | None, summary: str | None) -> bool:
    """Returns True if this was a genuinely new suggestion (inserted),
    False if a suggestion with this (niche_prompt, title) was already
    known -- same title-based dedup convention research_agent.py itself
    already uses. Callers use the True/False split to know whether
    there's anything fresh to possibly auto-queue."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM trend_suggestions WHERE niche_prompt = ? AND title = ?",
            (niche_prompt, title),
        ).fetchone()
        if existing:
            return False
        conn.execute(
            "INSERT INTO trend_suggestions (id, niche_prompt, title, source, link, summary, discovered_at, queued) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
            (suggestion_id, niche_prompt, title, source, link, summary, time.time()),
        )
        return True


def list_trend_suggestions(niche_prompt: str | None = None) -> list[dict]:
    query = "SELECT * FROM trend_suggestions"
    params = []
    if niche_prompt is not None:
        query += " WHERE niche_prompt = ?"
        params.append(niche_prompt)
    query += " ORDER BY discovered_at DESC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def get_trend_suggestion(suggestion_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM trend_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
        return dict(row) if row else None


def list_unqueued_trend_suggestions(niche_prompt: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM trend_suggestions WHERE niche_prompt = ? AND queued = 0 ORDER BY discovered_at ASC",
            (niche_prompt,),
        ).fetchall()
        return [dict(r) for r in rows]


def mark_trend_suggestion_queued(suggestion_id: str):
    with get_conn() as conn:
        conn.execute("UPDATE trend_suggestions SET queued = 1 WHERE id = ?", (suggestion_id,))


# --- podcast_scout.py: per-destination-channel inferred (or
# bootstrap-niche-discovered) source channels, its one settings row,
# and the resulting episode suggestions ---

def upsert_podcast_watch_channel(channel_url: str, label: str, destination_channel_id: str, source: str) -> str:
    """Auto-managed, not user-typed -- see podcast_scout.py's docstring.
    channel_url is globally UNIQUE (a schema carried over from the old
    manual-watchlist design); if this source is already tracked for
    ANY destination, that existing row is reused as-is rather than
    creating a duplicate or reassigning it to a new destination -- a
    real-world source channel recurring across two of your destination
    channels is an edge case not worth a schema change for. Returns the
    row's id either way."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM podcast_watch_channels WHERE channel_url = ?", (channel_url,)
        ).fetchone()
        if existing:
            return existing["id"]
        channel_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO podcast_watch_channels "
            "(id, channel_url, label, created_at, destination_channel_id, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (channel_id, channel_url, label, time.time(), destination_channel_id, source),
        )
        return channel_id


def list_podcast_watch_channels(destination_channel_id: str | None = None) -> list[dict]:
    query = "SELECT * FROM podcast_watch_channels"
    params = []
    if destination_channel_id is not None:
        query += " WHERE destination_channel_id = ?"
        params.append(destination_channel_id)
    query += " ORDER BY created_at ASC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


def delete_podcast_watch_channel(channel_id: str):
    """Lets you exclude a wrongly-inferred source -- it'll simply get
    re-inferred on the next poll cycle if the publish-history pattern
    that produced it is still there, same as any other cache-like
    derived data."""
    with get_conn() as conn:
        conn.execute("DELETE FROM podcast_watch_channels WHERE id = ?", (channel_id,))


def get_podcast_scout_settings() -> dict:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM podcast_scout_settings WHERE id = 1").fetchone()
        return dict(row)


def update_podcast_scout_settings(poll_interval_seconds: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE podcast_scout_settings SET poll_interval_seconds = ? WHERE id = 1",
            (poll_interval_seconds,),
        )


def set_podcast_scout_channel_niche(destination_channel_id: str, niche_prompt: str):
    """One-time bootstrap niche for a destination channel with no
    publish history yet -- INSERT OR REPLACE since there's exactly one
    per destination channel (the PRIMARY KEY)."""
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO podcast_scout_channel_niche "
            "(destination_channel_id, niche_prompt, created_at) VALUES (?, ?, ?)",
            (destination_channel_id, niche_prompt, time.time()),
        )


def get_podcast_scout_channel_niche(destination_channel_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM podcast_scout_channel_niche WHERE destination_channel_id = ?",
            (destination_channel_id,),
        ).fetchone()
        return dict(row) if row else None


def delete_podcast_scout_channel_niche(destination_channel_id: str):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM podcast_scout_channel_niche WHERE destination_channel_id = ?",
            (destination_channel_id,),
        )


def get_cached_job_source_channel(job_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM job_source_channel_cache WHERE job_id = ?", (job_id,)
        ).fetchone()
        return dict(row) if row else None


def cache_job_source_channel(job_id: str, source_channel_url: str, source_channel_label: str | None):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO job_source_channel_cache "
            "(job_id, source_channel_url, source_channel_label, resolved_at) VALUES (?, ?, ?, ?)",
            (job_id, source_channel_url, source_channel_label, time.time()),
        )


def list_recent_published_clip_sources(channel_id: str, limit: int) -> list[dict]:
    """The `jobs.url` (source video URL) + job_id for each of this
    destination channel's most recently PUBLISHED clips -- what
    podcast_scout.py traces back to a source channel to infer the
    channel's niche from what's actually already worked for it."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT clips.job_id AS job_id, jobs.url AS url FROM clips "
            "JOIN jobs ON clips.job_id = jobs.id "
            "WHERE clips.channel_id = ? AND clips.published_at IS NOT NULL "
            "ORDER BY clips.published_at DESC LIMIT ?",
            (channel_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_podcast_suggestion(suggestion_id: str, watch_channel_id: str, destination_channel_id: str,
                               video_url: str, title: str,
                               views: int | None, uploaded_at: float | None,
                               recency_score: float, velocity_score: float, topic_score: float,
                               combined_score: float) -> bool:
    """Returns True if this was a genuinely new suggestion (inserted),
    False if this video_url was already known (video_url is UNIQUE --
    the same episode showing up on a re-check shouldn't duplicate)."""
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM podcast_suggestions WHERE video_url = ?", (video_url,)
        ).fetchone()
        if existing:
            return False
        conn.execute(
            "INSERT INTO podcast_suggestions "
            "(id, watch_channel_id, destination_channel_id, video_url, title, views, uploaded_at, "
            "recency_score, velocity_score, topic_score, combined_score, discovered_at, queued) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (suggestion_id, watch_channel_id, destination_channel_id, video_url, title, views, uploaded_at,
             recency_score, velocity_score, topic_score, combined_score, time.time()),
        )
        return True


def list_podcast_suggestions() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM podcast_suggestions ORDER BY combined_score DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_podcast_suggestion(suggestion_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM podcast_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
        return dict(row) if row else None


def mark_podcast_suggestion_queued(suggestion_id: str):
    with get_conn() as conn:
        conn.execute("UPDATE podcast_suggestions SET queued = 1 WHERE id = ?", (suggestion_id,))


# --- channel_replicator.py: saved "analyze this channel" reports ---

def _deserialize_channel_analysis(row: dict) -> dict:
    row["content_pillars"] = json.loads(row["content_pillars"]) if row.get("content_pillars") else []
    row["replication_playbook"] = json.loads(row["replication_playbook"]) if row.get("replication_playbook") else []
    row["sample_videos"] = json.loads(row["sample_videos"]) if row.get("sample_videos") else []
    return row


def create_channel_analysis(analysis_id: str, channel_input: str) -> dict:
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO channel_analyses (id, channel_input, status, created_at, updated_at) "
            "VALUES (?, ?, 'PENDING', ?, ?)",
            (analysis_id, channel_input, now, now),
        )
    return get_channel_analysis(analysis_id)


def update_channel_analysis_result(analysis_id: str, *, status: str, error: str | None = None,
                                    channel_url: str | None = None, channel_label: str | None = None,
                                    niche_summary: str | None = None, content_pillars: list[str] | None = None,
                                    title_patterns: str | None = None, cadence_notes: str | None = None,
                                    replication_playbook: list[str] | None = None,
                                    sample_videos: list[dict] | None = None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE channel_analyses SET status = ?, error = ?, channel_url = ?, channel_label = ?, "
            "niche_summary = ?, content_pillars = ?, title_patterns = ?, cadence_notes = ?, "
            "replication_playbook = ?, sample_videos = ?, updated_at = ? WHERE id = ?",
            (status, error, channel_url, channel_label, niche_summary,
             json.dumps(content_pillars) if content_pillars is not None else None,
             title_patterns, cadence_notes,
             json.dumps(replication_playbook) if replication_playbook is not None else None,
             json.dumps(sample_videos) if sample_videos is not None else None,
             time.time(), analysis_id),
        )


def list_channel_analyses() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM channel_analyses ORDER BY created_at DESC").fetchall()
        return [_deserialize_channel_analysis(dict(r)) for r in rows]


def get_channel_analysis(analysis_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM channel_analyses WHERE id = ?", (analysis_id,)).fetchone()
        return _deserialize_channel_analysis(dict(row)) if row else None


def delete_channel_analysis(analysis_id: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM channel_analyses WHERE id = ?", (analysis_id,))


# --- channel_warmup.py: daily engagement-checklist tracking for a
# channel with no history behind it yet ---

def _deserialize_channel_warmup(row: dict) -> dict:
    row["tasks"] = json.loads(row["tasks"]) if row.get("tasks") else []
    row["active"] = bool(row["active"])
    return row


def start_channel_warmup(channel_id: str, niche_prompt: str, account_age_hint: str | None, tasks: list[str]) -> dict:
    """(Re)starts warmup tracking for this channel -- INSERT OR REPLACE
    since there's exactly one row per channel (the PRIMARY KEY), same
    idiom database.set_podcast_scout_channel_niche already uses.
    Resets any previous assessment -- a fresh niche/task list means the
    old verdict no longer applies."""
    now = time.time()
    with get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO channel_warmup "
            "(channel_id, niche_prompt, account_age_hint, active, tasks, status, "
            "last_assessment_reasoning, last_assessment_suggestion, last_assessed_at, started_at) "
            "VALUES (?, ?, ?, 1, ?, 'warming', NULL, NULL, NULL, ?)",
            (channel_id, niche_prompt, account_age_hint, json.dumps(tasks), now),
        )
    return get_channel_warmup(channel_id)


def get_channel_warmup(channel_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM channel_warmup WHERE channel_id = ?", (channel_id,)).fetchone()
        return _deserialize_channel_warmup(dict(row)) if row else None


def update_channel_warmup_tasks(channel_id: str, tasks: list[str]):
    with get_conn() as conn:
        conn.execute("UPDATE channel_warmup SET tasks = ? WHERE channel_id = ?", (json.dumps(tasks), channel_id))


def update_channel_warmup_assessment(channel_id: str, status: str, reasoning: str | None, suggestion: str | None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE channel_warmup SET status = ?, last_assessment_reasoning = ?, "
            "last_assessment_suggestion = ?, last_assessed_at = ? WHERE channel_id = ?",
            (status, reasoning, suggestion, time.time(), channel_id),
        )


def stop_channel_warmup(channel_id: str):
    """Soft stop -- active=0, row (and its full channel_warmup_days
    history) stays in place, same reasoning as delete_youtube_channel
    never touching historical publish records."""
    with get_conn() as conn:
        conn.execute("UPDATE channel_warmup SET active = 0 WHERE channel_id = ?", (channel_id,))


def list_active_channel_warmups() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM channel_warmup WHERE active = 1").fetchall()
        return [_deserialize_channel_warmup(dict(r)) for r in rows]


def get_or_create_warmup_day(channel_id: str, date: str, task_count: int) -> dict:
    """Returns `date`'s completion row for this channel, creating a
    fresh all-not-done one if this is the first read/write for that
    date -- THIS is the day-rollover mechanism; no background job
    needed, a new day's row just doesn't exist yet until something
    touches it."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM channel_warmup_days WHERE channel_id = ? AND date = ?", (channel_id, date)
        ).fetchone()
        if row:
            result = dict(row)
            result["tasks_done"] = json.loads(result["tasks_done"])
            return result
        tasks_done = [False] * task_count
        day_id = str(uuid.uuid4())
        now = time.time()
        conn.execute(
            "INSERT INTO channel_warmup_days (id, channel_id, date, tasks_done, created_at) VALUES (?, ?, ?, ?, ?)",
            (day_id, channel_id, date, json.dumps(tasks_done), now),
        )
        return {"id": day_id, "channel_id": channel_id, "date": date, "tasks_done": tasks_done, "created_at": now}


def set_warmup_task_done(channel_id: str, date: str, task_index: int, done: bool, task_count: int) -> list[bool]:
    day = get_or_create_warmup_day(channel_id, date, task_count)
    tasks_done = day["tasks_done"]
    if not (0 <= task_index < len(tasks_done)):
        raise ValueError(f"task_index {task_index} out of range for {len(tasks_done)} task(s)")
    tasks_done[task_index] = done
    with get_conn() as conn:
        conn.execute(
            "UPDATE channel_warmup_days SET tasks_done = ? WHERE channel_id = ? AND date = ?",
            (json.dumps(tasks_done), channel_id, date),
        )
    return tasks_done


def delete_warmup_day(channel_id: str, date: str):
    """Used when regenerating today's task list mid-day -- the OLD
    day row's tasks_done positionally matched the OLD task list, so it
    no longer means anything against the new one; deleting it lets the
    next get_or_create_warmup_day call create a fresh one sized to the
    new task count instead of throwing a bounds error on toggle."""
    with get_conn() as conn:
        conn.execute("DELETE FROM channel_warmup_days WHERE channel_id = ? AND date = ?", (channel_id, date))


def list_warmup_days(channel_id: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM channel_warmup_days WHERE channel_id = ? ORDER BY date ASC", (channel_id,)
        ).fetchall()
        results = []
        for r in rows:
            d = dict(r)
            d["tasks_done"] = json.loads(d["tasks_done"])
            results.append(d)
        return results