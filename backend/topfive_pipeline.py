"""
topfive_pipeline.py
--------------------
Orchestrates the "Top 5" countdown pipeline: a topic string (e.g.
"fails") in, one vertical video out -- "Top 5 Fails Moments", counting
down from the weakest of the selected moments to the best, styled like
a real Top-5-format short: a persistent on-screen title + countdown
list burned over the actual footage the whole time (no separate title
cards), total runtime under config.TOPFIVE_MAX_TOTAL_SECONDS.

Mirrors content_pipeline.py's structure exactly on purpose: same "sync
worker functions, one log() callback, bridged into asyncio via
asyncio.to_thread" pattern, same pause/stop checkpoint placement. This
is a THIRD content_jobs pipeline_type (alongside "generate") -- it
reuses every content-job API route (list/get/pause/resume/stop/
publish/video) unmodified; only POST /content-jobs' create path
branches on pipeline_type to call this module instead of
content_pipeline.py.

STAGES: SEARCHING (resolve topic -> real source video via YouTube
search) -> DOWNLOADING -> TRANSCRIBING -> ANALYZING (pick up to
TOPFIVE_CLIP_COUNT best moments, each TOPFIVE_CLIP_MIN_SECONDS-
TOPFIVE_CLIP_MAX_SECONDS long, actual length picked per-moment by
segment_picker) ->
[NARRATING -> VOICEOVER, skipped entirely when voice_engine=="none"] ->
RENDERING (per moment: crop+caption via clipper.render_clip, then burn
the persistent HUD via countdown_renderer.overlay_countdown_hud,
optionally mixing in that moment's narration line) -> concat -> MUSIC
(one pass over the whole thing) -> DONE.

RANKING: segment_picker already scores "how strong a moment is" --
that score IS this pipeline's notion of "best". The up-to-5 highest-
scoring non-overlapping moments are re-sorted by score (best first),
then reversed for PLAYBACK order (weakest-of-the-five first, single
best moment last) -- the classic countdown structure.
"""

import asyncio
import traceback
from pathlib import Path

import database
from ws_manager import manager
from job_control import job_control
from workers import (
    youtube_search, downloader, transcriber, audio_energy, segment_picker,
    subtitles, clipper, tts_agent, elevenlabs_tts, countdown_agent, countdown_renderer,
    music_mixer, zoom_agent, remotion_renderer, sfx_library,
    reddit_source, topic_meaning_agent, end_card_trimmer, clip_dedupe, clip_sourcer,
)
from config import (
    CONTENT_DATA_DIR, OUTPUT_WIDTH, OUTPUT_HEIGHT,
    TOPFIVE_CLIP_COUNT, TOPFIVE_CLIP_MIN_SECONDS, TOPFIVE_CLIP_MAX_SECONDS,
    ELEVENLABS_DEFAULT_VOICE_ID, TOPFIVE_MUSIC_VIBE, TOPFIVE_USE_REMOTION,
    TOPFIVE_SOURCE_VIDEO_COUNT, TOPFIVE_MAX_CLIPS_PER_SOURCE,
    TOPFIVE_MAX_TOTAL_SECONDS, TOPFIVE_CLIP_TRIM_FLOOR_SECONDS, ENABLE_END_CARD_TRIM,
    TOPFIVE_PEAK_POSITION_RATIO, ENABLE_CLIP_DEDUPE, DEDUPE_LOOKBACK_SECONDS,
    DEDUPE_OVERFETCH,
)


def _make_logger(job_id: str):
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": job_id, "message": message})
    return log


def _set_status(job_id: str, status: str, error: str | None = None):
    database.update_content_job_status(job_id, status, error)
    manager.broadcast_from_thread({"type": "status", "job_id": job_id, "status": status, "error": error})


def _checkpoint(job_id: str, log) -> bool:
    if job_control.is_stopped(job_id):
        return True
    job_control.wait_if_paused(job_id)
    return job_control.is_stopped(job_id)


def _synthesize(text: str, base_name: str, job_dir: Path, voice_engine: str, voice_id: str, log) -> Path:
    """Routes to Piper (free, default) or ElevenLabs (paid, opt-in only) --
    see workers/elevenlabs_tts.py's docstring for why this must never
    run unless voice_engine explicitly says so. Never called at all
    when voice_engine == "none" -- see _run_pipeline_sync."""
    if voice_engine == "elevenlabs":
        output_path = job_dir / f"{base_name}.mp3"
        return elevenlabs_tts.synthesize_voiceover(text, output_path, voice_id or ELEVENLABS_DEFAULT_VOICE_ID, log)
    output_path = job_dir / f"{base_name}.wav"
    return tts_agent.synthesize_voiceover(text, output_path, voice_id, log)


def _title_parts(topic: str) -> tuple[str, str, str]:
    """Splits a topic into the ranking-channel title shape -- "Ranking" /
    "<HIGHLIGHT> <rest> Moments" -- where exactly ONE word gets the accent
    color (see docs/growth_video_notes.md Video 6: the successful channels
    analyzed all use a rigid "[Ranking] [Adjective] [Noun] [Moments]"
    template rather than coloring everything).

    "funniest cats moments" -> ("Ranking", "Funniest", "Cats Moments")
    """
    words = [w for w in topic.strip().split() if w]
    if not words:
        return ("Ranking", "Best", "Moments")
    highlight = words[0].capitalize()
    rest = " ".join(w.capitalize() for w in words[1:]) or "Moments"
    if not rest.lower().endswith("moments"):
        rest = f"{rest} Moments"
    return ("Ranking", highlight, rest)


def _render_with_remotion(job_id, job_dir, topic, ranks, countdown_order,
                          clip_paths, ranked_transcripts, out_path, log) -> Path:
    """Stage 7b: hand the rendered clips to the Remotion project, which
    owns the ladder/title/freeze-zoom/transition look. Everything it
    needs is derived here -- short ladder labels from the LLM, the
    freeze beat from each clip's own audio peak, SFX from the local
    licensed pack -- so no per-job hand-tuning is required."""
    nicknames = countdown_agent.generate_nicknames(topic, ranked_transcripts, log)
    nickname_by_rank = {item["rank"]: pair for item, pair in zip(ranked_transcripts, nicknames)}

    whoosh = sfx_library.pick_sfx("whoosh", log)
    pop = sfx_library.pick_sfx("impact", log)

    clips = []
    for rank, seg, path in zip(ranks, countdown_order, clip_paths):
        seconds = float(seg["end"] - seg["start"])
        clips.append({
            "rank": rank,
            "path": path,
            "seconds": seconds,
            "nickname": nickname_by_rank.get(rank, {}).get("label", ""),
            "emoji": nickname_by_rank.get(rank, {}).get("emoji", ""),
            "freeze_at": remotion_renderer.pick_freeze_second(path, seconds, log),
        })

    line1, highlight, line2 = _title_parts(topic)
    return remotion_renderer.render_ranking(
        job_id, clips, line1, highlight, line2, out_path, log,
        sfx_whoosh=whoosh["audio_path"] if whoosh else None,
        sfx_pop=pop["audio_path"] if pop else None,
    )


def _fit_total_budget(segments: list[dict], log) -> list[dict]:
    """Scale clip lengths so the whole video fits
    TOPFIVE_MAX_TOTAL_SECONDS, WITHOUT flattening them to a fixed length
    and WITHOUT cutting off the moment each clip exists for.

    TOPFIVE_MAX_TOTAL_SECONDS existed only as a comment before this --
    nothing enforced it, so five 15s moments produced a 75s "short",
    well past what the format wants.

    Every clip is scaled by the SAME ratio rather than each being capped
    at some maximum. A moment that earned 12s stays proportionally
    longer than one that earned 7s; the countdown just plays tighter.
    Capping instead would collapse the natural variation that makes the
    pacing feel edited rather than uniform.

    WHAT CHANGED, AND WHY IT HAD TO: this used to trim purely from the
    END (`seg["end"] = seg["start"] + new_length`). That is safe at a
    42s budget where clips lose a little tail, and actively destructive
    at 21s where they lose half. In gag footage the payoff is usually
    LATE in the clip -- the crash, the reveal, the reaction all land
    near the end -- so cutting the tail is precisely cutting the
    punchline, leaving a ranking entry of pure setup.

    So the window now SLIDES instead of shrinking from one side. Each
    clip's strongest onset (audio_energy.find_transient_peak) is located
    and the surviving window is positioned so that onset sits
    TOPFIVE_PEAK_POSITION_RATIO of the way through it -- lead-in kept,
    a short beat left after the hit.

    Degrades to the old end-trim whenever no clear peak exists (silent
    clip, no audio track, ffmpeg failure). A clip whose peak can't be
    found is still a usable clip.
    """
    total = sum(float(seg["end"] - seg["start"]) for seg in segments)
    if total <= TOPFIVE_MAX_TOTAL_SECONDS or total <= 0:
        return segments

    ratio = TOPFIVE_MAX_TOTAL_SECONDS / total
    slid = 0
    for seg in segments:
        original_start = float(seg["start"])
        original_end = float(seg["end"])
        length = original_end - original_start
        # Floor: below a couple of seconds a moment stops reading as a
        # moment, so a very long set trims toward this rather than past it.
        new_length = max(TOPFIVE_CLIP_TRIM_FLOOR_SECONDS, length * ratio)
        if new_length >= length:
            # The floor kept this one whole -- nothing to trim, and no
            # reason to pay for peak detection on it.
            continue

        peak_at = audio_energy.find_transient_peak(
            seg["source_path"], original_start, original_end, log,
        )
        if peak_at is None:
            seg["end"] = original_start + new_length
            continue

        # Place the window so the payoff lands late in it, then clamp so
        # it stays inside the moment segment_picker actually chose.
        lead_in = new_length * TOPFIVE_PEAK_POSITION_RATIO
        new_start = peak_at - lead_in
        new_start = max(original_start, min(new_start, original_end - new_length))
        seg["start"] = new_start
        seg["end"] = new_start + new_length
        slid += 1

        # Captions were captured against the ORIGINAL window. Anything
        # now outside the surviving one would be timed off the end of
        # the clip -- and these same words feed the Remotion ladder's
        # labels further down, which should describe what actually plays.
        if seg.get("words"):
            seg["words"] = [
                w for w in seg["words"]
                if w["start"] >= seg["start"] and w["end"] <= seg["end"]
            ]

    new_total = sum(float(seg["end"] - seg["start"]) for seg in segments)
    log(f"[topfive] trimming {total:.0f}s -> {new_total:.0f}s to fit the "
        f"{TOPFIVE_MAX_TOTAL_SECONDS}s budget (scaled, not capped; "
        f"{slid}/{len(segments)} window(s) centred on their peak)")
    return segments


def _window_for_clip(clip_path, usable_end: float, log) -> tuple[float, float]:
    """The (start, end) slice to keep from a whole downloaded clip.

    THE BUG THIS FIXES: this used to be `(0.0, min(usable_end, MAX))`
    -- the FIRST TOPFIVE_CLIP_MAX_SECONDS of the post. A live run took a
    33-second Reddit clip and shipped its first 9 seconds: all setup,
    payoff discarded, nine seconds of nothing.

    _fit_total_budget already solves this, and never got the chance:
    it returns early when the total is under
    TOPFIVE_MAX_TOTAL_SECONDS, and one 9s clip is comfortably under 21.
    So the peak-seeking logic existed on the trimming path while the
    ingestion path a few lines away still chopped from the head.

    A Reddit post is also the case that needs it MOST. A segment from
    the YouTube path was at least chosen by segment_picker for
    containing something; a whole post has had no such pass, so where
    its moment sits inside it is completely unknown.

    Same placement rule as the budget trim: the payoff lands
    TOPFIVE_PEAK_POSITION_RATIO through the kept window, lead-in before,
    a short beat after. Falls back to the head when no peak is found.
    """
    limit = float(TOPFIVE_CLIP_MAX_SECONDS)
    if usable_end <= limit:
        return 0.0, usable_end

    peak_at = audio_energy.find_transient_peak(clip_path, 0.0, usable_end, log)
    if peak_at is None:
        log(f"[topfive] no clear peak in a {usable_end:.0f}s clip -- keeping the first {limit:.0f}s")
        return 0.0, limit

    start = peak_at - limit * TOPFIVE_PEAK_POSITION_RATIO
    start = max(0.0, min(start, usable_end - limit))
    log(f"[topfive] {usable_end:.0f}s clip -> keeping {start:.1f}s-{start + limit:.1f}s "
        f"(payoff at {peak_at:.1f}s)")
    return start, start + limit


def _order_for_countdown(segments: list[dict], log, tiers: list[str] | None = None) -> list[dict]:
    """Strongest-first ordering of the ALREADY-SELECTED moments.

    WHY THIS IS SEPARATE FROM SELECTION: one `score` used to answer both
    "which candidates survive" and "which one goes last", and those are
    different questions. On the Reddit path `score` is LLM title
    relevance -- a good answer to "is this on-topic", a poor one to "is
    this the biggest payoff". The most on-topic clip is routinely not
    the funniest one.

    WHAT IS *NOT* USED HERE, deliberately: the audio-transient magnitude
    from audio_energy.find_transient_peak. That value is normalised
    against each clip's OWN noise floor (see PEAK_MIN_RISE_RATIO), which
    is exactly right for locating a payoff inside one clip and exactly
    wrong for comparing across clips -- sources differ in gain,
    mastering and normalisation, so ranking by raw transient ranks by
    how hot the uploader's audio was. The peak stays a trimming signal
    only.

    So ordering keys on popularity_rank: Reddit's own sort=top position,
    captured in reddit_source._collect before the relevance re-sort
    destroys it. Thousands of people voting on the exact clip beats any
    local heuristic available here.

    Falls back to `score` when no popularity signal exists (the YouTube
    compilation path has none -- a segment cut out of a compilation has
    no independent popularity of its own), which is the previous
    behaviour unchanged.
    """
    if all(s.get("popularity_rank") is not None for s in segments):
        # Lower rank index = higher on Reddit's own top ordering.
        ordered = sorted(segments, key=lambda s: s["popularity_rank"])
        log("[topfive] countdown ordered by source popularity: "
            + ", ".join(f"#{s['popularity_rank']}" for s in ordered))
        return ordered

    tiers_present = {s.get("source_tier") for s in segments}
    if len(tiers_present) > 1:
        # MIXED TIERS: `score` is not comparable across them (LLM
        # relevance vs density/energy), so sorting the whole set by it
        # would be the very mistake merge_by_tier avoids. Order by tier
        # priority first and only compare scores inside a tier.
        priority = {tier: i for i, tier in enumerate(tiers or [])}
        ordered = sorted(
            segments,
            key=lambda s: (priority.get(s.get("source_tier"), len(priority)),
                           -float(s.get("score") or 0.0)),
        )
        log("[topfive] mixed tiers -- countdown ordered by tier priority then "
            "within-tier score: " + ", ".join(str(s.get("source_tier")) for s in ordered))
        return ordered

    # Single tier, no popularity signal (the YouTube compilation path):
    # scores all come from segment_picker, so they ARE comparable.
    log("[topfive] no popularity signal -- ordering the countdown by selection score")
    return sorted(segments, key=lambda s: float(s.get("score") or 0.0), reverse=True)


def _source_from_reddit(job_id: str, topic: str, log) -> list[dict]:
    """Reddit sourcing path -- returns candidates in the same shape the
    YouTube path produces, or [] to fall back to it.

    STRUCTURALLY DIFFERENT from the YouTube path, not a drop-in swap:
    a Reddit post IS one moment, already vertical, already short. So
    there is nothing to transcribe and nothing to hunt for inside a long
    video -- no transcription pass, no segment_picker, no letterboxing
    from cropping 16:9 into 9:16. The post's own title becomes the
    ranking label, which is a human description of the moment rather
    than something inferred from speech these clips often don't have.
    """
    interpretation = topic_meaning_agent.interpret_topic(topic, log)
    suggested = topic_meaning_agent.suggest_subreddits(topic, interpretation, log)
    subreddits = reddit_source.resolve_subreddits(suggested, log)
    if not subreddits:
        return []

    # Reuse the SAME phrasings the YouTube path searches with -- the
    # genre's other names ("close call", "near miss") find the footage
    # that the literal topic string never would.
    queries = topic_meaning_agent.suggest_search_queries(topic, interpretation, log)
    # Over-fetch: clips rejected as duplicates below are only detectable
    # AFTER download, and asking for exactly TOPFIVE_CLIP_COUNT would
    # leave the countdown short every time one is dropped.
    want = TOPFIVE_CLIP_COUNT + (DEDUPE_OVERFETCH if ENABLE_CLIP_DEDUPE else 0)
    clips = reddit_source.find_clips(
        subreddits, want, log,
        topic=topic, interpretation=interpretation, queries=queries,
    )
    if not clips:
        log("[topfive] no usable Reddit clips for this topic")
        return []
    if len(clips) < TOPFIVE_CLIP_COUNT:
        # Return them anyway. This used to bail at fewer than two and
        # discard what it HAD found, handing the whole video to the
        # YouTube path -- so a topic with one perfect native-vertical
        # moment shipped zero of it. Lower tiers now top up instead of
        # taking over. See workers/clip_sourcer.py.
        log(f"[topfive] Reddit supplied {len(clips)} clip(s) of {TOPFIVE_CLIP_COUNT} "
            f"-- keeping them, a lower tier will fill the rest")

    # Loaded once for the whole job, not per clip -- the row count is
    # bounded by the lookback window and the comparison is in-process.
    known_signatures = (
        database.list_recent_clip_signatures(DEDUPE_LOOKBACK_SECONDS)
        if ENABLE_CLIP_DEDUPE else []
    )

    candidates: list[dict] = []
    for index, clip in enumerate(clips, start=1):
        if len(candidates) >= TOPFIVE_CLIP_COUNT:
            break
        try:
            path, _t, _d = downloader.download_video(f"{job_id}_reddit{index}", clip["url"], log)
        except Exception as e:
            log(f"[topfive] Reddit clip {index} failed to download ({e}) -- skipping")
            continue

        # The perceptual gate. The URL gate in reddit_source already
        # dropped literal repeats; this catches the same footage reposted
        # under a different URL, which is the common case and the one
        # that actually makes a re-run look like a farm.
        signature = None
        if ENABLE_CLIP_DEDUPE:
            signature = clip_dedupe.compute_signature(path, log)
            if signature and clip_dedupe.is_duplicate(signature, known_signatures, log):
                log(f"[topfive] Reddit clip {index} is a repost of footage already used -- skipping")
                continue
            # Guard against two copies of the same clip inside THIS job's
            # own candidate set, which the database can't know about yet.
            if signature:
                known_signatures = known_signatures + [{
                    "signature": signature, "title": clip["title"], "used_at": None,
                }]

        # Cut a branded outro (TikTok/Instagram end card) before
        # anything else. Reddit clips are frequently reposts that carry
        # one, and it only actually survives into the output on clips
        # SHORTER than TOPFIVE_CLIP_MAX_SECONDS -- a longer clip gets
        # truncated before the card anyway, which is why this looked
        # intermittent rather than constant.
        usable_end = float(clip["seconds"])
        if ENABLE_END_CARD_TRIM:
            card_start = end_card_trimmer.detect_end_card_start(path, log)
            if card_start and card_start > TOPFIVE_CLIP_TRIM_FLOOR_SECONDS:
                usable_end = card_start

        # The whole post is the moment; only trim if it runs long -- and
        # when it does, keep the part with the payoff in it rather than
        # the first N seconds. See _window_for_clip.
        start, end = _window_for_clip(path, usable_end, log)
        candidates.append({
            "start": start,
            "end": end,
            # SELECTION score -- "is this clip on-topic and worth using",
            # which is what find_clips' LLM title relevance answers.
            # This used to be overwritten with list position, throwing
            # the real score away; position now travels separately as
            # popularity_rank, because selection and countdown ORDER are
            # different questions. See _order_for_countdown.
            "score": float(clip.get("score") or 0.0),
            "popularity_rank": clip.get("popularity_rank"),
            "source_path": path,
            "source_title": clip["title"],
            "source_index": index,
            "is_vertical": True,
            "source_url": clip["url"],
            "signature": signature,
            # No speech to transcribe; the title carries the meaning.
            "words": [],
            "label_text": clip["title"],
        })
        log(f"[topfive] Reddit clip {index}/{len(clips)} ready "
            f"({end - start:.0f}s of {clip['seconds']:.0f}s) -- \"{clip['title'][:46]}\"")

    return candidates


def _run_pipeline_sync(job_id: str, topic: str, voice_engine: str, voice_id: str,
                        source_mode: str = "auto"):
    log = _make_logger(job_id)
    job_dir = CONTENT_DATA_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        if _checkpoint(job_id, log):
            log("[topfive] stop requested before starting -- halting")
            _set_status(job_id, "STOPPED")
            return

        # --- Stage 1: resolve the topic into SEVERAL real source videos ---
        # One source per ranked moment is the point: cutting all five
        # entries out of a single compilation makes every entry look
        # like a variation of the same clip (see
        # youtube_search.search_multiple_sources for the concrete case
        # this fixes).
        _set_status(job_id, "SEARCHING")

        # Tiers are tried in priority order and TOP UP rather than
        # replace each other -- whatever Reddit supplies is kept, and a
        # lower tier is only asked for the shortfall. See
        # workers/clip_sourcer.py for why merging is by tier rather than
        # by a shared score.
        tiers = clip_sourcer.plan_tiers(source_mode, log)
        if not tiers:
            _set_status(job_id, "ERROR", "No source tier is enabled for this job")
            return
        log(f"[topfive] source tiers, in order: {' -> '.join(tiers)}")

        by_tier: dict[str, list[dict]] = {}
        if clip_sourcer.TIER_REDDIT in tiers:
            by_tier[clip_sourcer.TIER_REDDIT] = _source_from_reddit(job_id, topic, log)
            if by_tier[clip_sourcer.TIER_REDDIT]:
                log(f"[topfive] sourced {len(by_tier[clip_sourcer.TIER_REDDIT])} "
                    f"vertical clip(s) from Reddit")
                database.update_content_job_metadata(
                    job_id, f"Top {TOPFIVE_CLIP_COUNT} {topic.title()} Moments",
                    f"The best {topic} moments, ranked.", [],
                )

        have = len(by_tier.get(clip_sourcer.TIER_REDDIT) or [])
        missing = clip_sourcer.shortfall(have, TOPFIVE_CLIP_COUNT)

        sources: list[tuple] = []
        if missing and clip_sourcer.TIER_YOUTUBE in tiers:
            # Only fetch as many compilations as the SHORTFALL needs.
            # Fetching the full TOPFIVE_SOURCE_VIDEO_COUNT to find one
            # remaining moment spent most of a job's runtime downloading
            # and transcribing hour-long videos that were then discarded.
            source_count = clip_sourcer.sources_needed(
                missing, TOPFIVE_MAX_CLIPS_PER_SOURCE, TOPFIVE_SOURCE_VIDEO_COUNT)
            log(f"[topfive] {missing} moment(s) short -- searching YouTube for "
                f"{source_count} compilation(s)")
            sources = youtube_search.search_multiple_sources(topic, source_count, log)
        elif missing and clip_sourcer.TIER_YOUTUBE not in tiers:
            if not have:
                # A pinned tier that produced nothing must fail loudly --
                # silently substituting another tier ignores the request.
                _set_status(job_id, "ERROR",
                            f"No usable clips found for this topic in tier(s): {', '.join(tiers)}")
                return
            log(f"[topfive] {missing} moment(s) short and no fallback tier permitted "
                f"-- proceeding as a Top {have}")

        display_title = f"Top {TOPFIVE_CLIP_COUNT} {topic.title()} Moments"
        source_names = ", ".join(f"\"{t}\"" for _u, t in sources[:3]) if sources else ""
        if sources and not have:
            database.update_content_job_metadata(
                job_id, display_title,
                f"The best {topic} moments, ranked. Sources: {source_names}"
                + (f" and {len(sources) - 3} more" if len(sources) > 3 else ""),
                [],
            )

        if _checkpoint(job_id, log):
            log("[topfive] stop requested -- halting after search")
            _set_status(job_id, "STOPPED")
            return

        # --- Stages 2-4 per source: download, transcribe, pick moments.
        # Every candidate carries the path of the video it came from, so
        # the render stage can cut each ranked moment from its OWN
        # source rather than assuming one shared file. ---
        for index, (video_url, video_title) in enumerate(sources, start=1):
            if _checkpoint(job_id, log):
                log("[topfive] stop requested -- halting during sourcing")
                _set_status(job_id, "STOPPED")
                return

            log(f"[topfive] source {index}/{len(sources)}: \"{video_title}\"")
            _set_status(job_id, "DOWNLOADING")
            try:
                # title/description are discarded -- this pipeline already
                # has the user's own `topic` string driving the search.
                source_path, _t, _d = downloader.download_video(f"{job_id}_src{index}", video_url, log)
            except Exception as e:
                # One bad source must not sink the job when others remain.
                log(f"[topfive] source {index} failed to download ({e}) -- skipping it")
                continue

            _set_status(job_id, "TRANSCRIBING")
            try:
                words = transcriber.transcribe(source_path, log)
                energy_profile = audio_energy.compute_energy_profile(source_path, log)
            except Exception as e:
                log(f"[topfive] source {index} failed to analyze ({e}) -- skipping it")
                continue

            _set_status(job_id, "ANALYZING")
            picked = segment_picker.pick_segments(
                words, energy_profile, log,
                min_seconds=TOPFIVE_CLIP_MIN_SECONDS, max_seconds=TOPFIVE_CLIP_MAX_SECONDS,
                max_clips=TOPFIVE_MAX_CLIPS_PER_SOURCE,
            )
            for seg in picked:
                seg["source_path"] = source_path
                seg["source_title"] = video_title
                seg["source_index"] = index
                seg["words"] = [
                    w for w in words if w["start"] >= seg["start"] and w["end"] <= seg["end"]
                ]
            by_tier.setdefault(clip_sourcer.TIER_YOUTUBE, []).extend(picked)
            log(f"[topfive] source {index} contributed {len(picked)} candidate moment(s)")

        if not any(by_tier.values()):
            _set_status(job_id, "ERROR", "No viable moments found in any source tier")
            return

        # --- Stage 4: pick up to TOPFIVE_CLIP_COUNT best moments, each
        # TOPFIVE_CLIP_MIN_SECONDS-TOPFIVE_CLIP_MAX_SECONDS long -- no
        # title cards eat into the runtime (see countdown_renderer's
        # persistent HUD), so the sum of these IS the whole video's
        # length, up to TOPFIVE_MAX_TOTAL_SECONDS worst case. Real length
        # varies per moment (source is most often a clip-compilation
        # video, where moments are naturally different lengths already)
        # -- segment_picker's density/energy scoring plus its pause-aware
        # growth stop and boundary snap (see workers/segment_picker.py)
        # decide each one's actual start/end, same as every other mode.
        # Best moments across ALL sources, not the first ones found --
        # per-source variety is already guaranteed upstream by capping
        # each source at TOPFIVE_MAX_CLIPS_PER_SOURCE picks.
        #
        # SELECTION only -- "which moments are worth using". Merging is
        # by TIER, never by a shared score: `score` means LLM title
        # relevance on the Reddit path and segment_picker's density/
        # energy product on the YouTube path, which are not the same
        # units and were never comparable. Ordering is a further separate
        # decision, made by _order_for_countdown below.
        selected = clip_sourcer.merge_by_tier(by_tier, TOPFIVE_CLIP_COUNT, tiers, log)
        if not selected:
            _set_status(job_id, "ERROR", "No viable moments survived tier selection")
            return
        ranked_best_first = _order_for_countdown(selected, log, tiers)
        ranked_best_first = _fit_total_budget(ranked_best_first, log)
        # (tier, index) -- source_index restarts at 1 per tier, so
        # counting it alone undercounts a mixed job's real variety.
        distinct_sources = len({(s.get("source_tier"), s["source_index"]) for s in ranked_best_first})
        log(f"[topfive] {len(ranked_best_first)} moment(s) chosen from {distinct_sources} distinct source video(s)")
        countdown_order = list(reversed(ranked_best_first))  # weakest-of-the-picked first, best last
        ranks = list(range(len(countdown_order), 0, -1))
        if len(countdown_order) < TOPFIVE_CLIP_COUNT:
            log(f"[topfive] only {len(countdown_order)} strong moment(s) found (wanted {TOPFIVE_CLIP_COUNT}) -- "
                f"proceeding as a Top {len(countdown_order)} instead")
        log(f"[topfive] counting down from #{ranks[0]} to #{ranks[-1]}")

        if _checkpoint(job_id, log):
            log("[topfive] stop requested -- halting before narration")
            _set_status(job_id, "STOPPED")
            return

        # Per-moment transcripts, built ONCE and used by two independent
        # consumers: narration (below, voice_engine-gated) and the
        # Remotion ladder's short labels (Stage 7, needed even when
        # voice_engine is "none") -- so this can't live inside the
        # narration branch anymore.
        ranked_transcripts = []
        for rank, seg in zip(ranks, countdown_order):
            # seg["words"] was captured against ITS OWN source's
            # transcript during sourcing -- there is no single shared
            # `words` list anymore.
            # Reddit clips carry no transcript (often no speech at all)
            # -- their post title IS the description of the moment, and
            # a better label source than an empty transcript.
            seg_words = seg.get("words", [])
            seg_text = " ".join(w["word"] for w in seg_words) or seg.get("label_text", "")
            ranked_transcripts.append({
                "rank": rank,
                "transcript": seg_text,
                "duration": round(seg["end"] - seg["start"]),
            })

        # --- Stage 5+6: narration -- entirely skipped when voice_engine
        # is "none", including the LLM call itself (nothing to spend it on) ---
        narration_audio_by_rank: dict[int, Path] = {}
        if voice_engine != "none":
            _set_status(job_id, "NARRATING")
            narration_lines = countdown_agent.generate_narration_lines(topic, ranked_transcripts, log)

            if _checkpoint(job_id, log):
                log("[topfive] stop requested -- halting after narration")
                _set_status(job_id, "STOPPED")
                return

            _set_status(job_id, "VOICEOVER")
            narration_audio_by_rank = {
                rank: _synthesize(line, f"narration_{rank}", job_dir, voice_engine, voice_id, log)
                for rank, line in zip(ranks, narration_lines)
            }

            if _checkpoint(job_id, log):
                log("[topfive] stop requested -- halting after voiceover")
                _set_status(job_id, "STOPPED")
                return
        else:
            log("[topfive] voice_engine is \"none\" -- skipping narration entirely, clips keep their own audio")

        # --- Stage 7: render each moment's footage, burn the persistent
        # HUD (title + countdown list) onto it, then concat ---
        _set_status(job_id, "RENDERING")
        segment_paths: list[Path] = []
        total_ranks = len(countdown_order)

        for i, (rank, seg) in enumerate(zip(ranks, countdown_order)):
            if _checkpoint(job_id, log):
                log(f"[topfive] stop requested -- halting after {i}/{total_ranks} moment(s) rendered")
                _set_status(job_id, "STOPPED")
                return

            ass_path = job_dir / f"clip_{rank}.ass"
            # This moment's OWN words -- there is no single shared
            # transcript once clips come from different sources, and
            # Reddit clips have none at all (empty -> no captions).
            subtitles.generate_ass(seg.get("words", []), seg["start"], seg["end"], ass_path,
                                    width=OUTPUT_WIDTH, height=OUTPUT_HEIGHT, log=log)
            clip_path = job_dir / f"clip_{rank}.mp4"
            # Each ranked moment is cut from the video IT came from.
            seg_source = seg["source_path"]
            if seg.get("is_vertical"):
                # Already 9:16 -- letterboxing it would add blurred bars
                # to footage that already fills the frame, which is the
                # exact problem sourcing vertical clips solves.
                clipper.render_clip(seg_source, seg["start"], seg["end"], ass_path, clip_path, log,
                                     blurred_letterbox=False)
            else:
                zoom, focus_x_ratio = zoom_agent.find_safe_zoom(seg_source, seg["start"], seg["end"], log)
                clipper.render_clip(seg_source, seg["start"], seg["end"], ass_path, clip_path, log,
                                     blurred_letterbox=True, zoom=zoom, focus_x_ratio=focus_x_ratio)

            if TOPFIVE_USE_REMOTION:
                # Remotion draws the ladder/title itself from props, so
                # the per-clip ffmpeg HUD burn-in is skipped entirely --
                # the raw clip IS the input to the final render.
                segment_paths.append(clip_path)
            else:
                hud_path = job_dir / f"hud_{rank}.mp4"
                countdown_renderer.overlay_countdown_hud(
                    clip_path, rank, total_ranks, topic,
                    narration_audio_by_rank.get(rank), hud_path, job_dir, log,
                )
                segment_paths.append(hud_path)

        if _checkpoint(job_id, log):
            log("[topfive] stop requested -- halting before final assembly")
            _set_status(job_id, "STOPPED")
            return

        concatenated_path = job_dir / "concatenated.mp4"
        if TOPFIVE_USE_REMOTION:
            concatenated_path = _render_with_remotion(
                job_id, job_dir, topic, ranks, countdown_order,
                segment_paths, ranked_transcripts, concatenated_path, log,
            )
        else:
            countdown_renderer.concat_countdown_segments(segment_paths, concatenated_path, job_dir, log)

        # --- Stage 8: background music, one pass over the whole video ---
        _set_status(job_id, "MUSIC")
        final_path = music_mixer.apply_background_music(
            concatenated_path, topic, job_dir / "final.mp4", job_dir, log,
            vibe_override=TOPFIVE_MUSIC_VIBE,
        )

        database.set_content_job_output(job_id, str(final_path))

        # Record what this video consumed, but ONLY now that it exists.
        # Recording at selection time would burn clips on every job that
        # later failed or was stopped, and those clips are not actually
        # spent -- nothing was ever published with them in it.
        if ENABLE_CLIP_DEDUPE:
            recorded = 0
            for seg in countdown_order:
                if seg.get("signature") and seg.get("source_url"):
                    database.record_used_clip(
                        seg["signature"], seg["source_url"], topic, job_id,
                        seg.get("source_title"),
                    )
                    recorded += 1
            if recorded:
                log(f"[topfive] recorded {recorded} clip(s) as used -- future runs of "
                    f"\"{topic}\" won't reuse them")

        _set_status(job_id, "DONE")
        log("[topfive] job complete")

    except Exception as e:
        log(f"[topfive] ERROR: {e}")
        log(traceback.format_exc())
        _set_status(job_id, "ERROR", str(e))
    finally:
        job_control.cleanup(job_id)


async def run_content_job_in_background(job_id: str, topic: str, voice_id: str, voice_engine: str = "piper",
                                         source_mode: str = "auto"):
    await asyncio.to_thread(_run_pipeline_sync, job_id, topic, voice_engine, voice_id, source_mode)
