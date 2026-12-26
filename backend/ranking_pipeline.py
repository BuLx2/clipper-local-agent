"""
ranking_pipeline.py
---------------------
The SEMI-AUTOMATED countdown pipeline: you supply the clips, it does
the assembly. A fourth content_jobs pipeline_type alongside "generate"
and "topfive", reusing every content-job route (list/get/pause/resume/
stop/publish/video) unmodified.

WHY THIS EXISTS SEPARATELY FROM topfive_pipeline.py
----------------------------------------------------
topfive is a DISCOVERY engine: give it a topic and it searches Reddit,
scores relevance, downloads, and hunts for moments inside long videos.
Two live runs of it produced, respectively, one clip of nothing, and a
burning building plus a volcano for the topic "skateboard fails".

Meanwhile the same person picking clips by eye published shorts that
did 12,787 and 14,674 views against a channel median of 1,172.

So the split here is deliberate and it is not a compromise: the machine
does what is MECHANICAL, the human does what needs TASTE.

  human   -- which clips, what order, what each one is called, which
             gag sound belongs on which moment
  machine -- find each clip's payoff, trim to it, crop, build the
             ladder, place the transition hits, mix the bed, encode

Everything in the first column is five decisions per video. Everything
in the second is identical every single time, and it is where the hours
go in a manual edit.

WHAT IS DELIBERATELY ABSENT: no Reddit sourcing, no relevance scoring,
no segment_picker, no trend detection. Every one of those is a place
the machine has been measured failing at a job the human does faster.

INPUT: `clips` is a list of file paths ALREADY in countdown order
(worst first, best last -- the same order topfive_pipeline builds via
_order_for_countdown). Each file is ONE moment; nothing is mined out of
a long video here.

STAGES: PREPARING (probe + locate each clip's payoff) -> RENDERING
(per clip: trim to its payoff window, crop to 9:16) -> composing (the
Remotion ladder/title/transition pass) -> MUSIC -> DONE.
"""

import asyncio
import shutil
import traceback
from pathlib import Path

import database
from ws_manager import manager
from job_control import job_control
from workers import (
    audio_energy, clipper, subtitles, music_mixer, sfx_library,
    remotion_renderer, end_card_trimmer, clip_uploader,
)
from config import (
    CONTENT_DATA_DIR, OUTPUT_WIDTH, OUTPUT_HEIGHT,
    RANKING_TOTAL_SECONDS, RANKING_FIRST_CLIP_SECONDS,
    RANKING_CLIP_TRIM_FLOOR_SECONDS, RANKING_BLOCK_REPEAT_UPLOADER,
    RANKING_SECOND_CLIP_RATIO,
    TOPFIVE_CLIP_MAX_SECONDS, TOPFIVE_CLIP_TRIM_FLOOR_SECONDS,
    TOPFIVE_MAX_TOTAL_SECONDS, TOPFIVE_PEAK_POSITION_RATIO,
    TOPFIVE_MUSIC_VIBE, ENABLE_END_CARD_TRIM,
    RANKING_INTRO_FADE_SECONDS, RANKING_SHOW_NAME_POP,
)


def _make_logger(job_id: str):
    def log(message: str):
        manager.broadcast_from_thread({"type": "log", "job_id": job_id, "message": message})
    return log


def _set_status(job_id: str, status: str, error: str | None = None):
    database.update_content_job_status(job_id, status, error)
    manager.broadcast_from_thread({"type": "status", "job_id": job_id, "status": status, "error": error})


def _checkpoint(job_id: str) -> bool:
    if job_control.is_stopped(job_id):
        return True
    job_control.wait_if_paused(job_id)
    return job_control.is_stopped(job_id)


def _probe_seconds(path: Path) -> float:
    import subprocess
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, timeout=30,
    )
    try:
        return float(result.stdout.decode().strip())
    except Exception:
        return 0.0


def _window_for_clip(clip_path, usable_end: float, log) -> tuple[float, float, float | None]:
    """The (start, end) slice to keep from a whole clip.

    Same rule as topfive_pipeline's version, and here for the same
    reason: taking the FIRST TOPFIVE_CLIP_MAX_SECONDS of a post ships
    pure setup with the payoff cut off. A supplied clip needs this even
    more than a mined one -- nothing has looked at it to decide where
    its moment sits.

    The payoff is placed TOPFIVE_PEAK_POSITION_RATIO through the kept
    window: lead-in before it, a beat of reaction after. Falls back to
    the head when there is no clear audio peak (a silent clip).
    """
    # Accepts a str or a Path. The pipeline passes a Path, but a helper
    # that crashes on a plain string is a trap for every future caller.
    name = Path(clip_path).name
    limit = float(TOPFIVE_CLIP_MAX_SECONDS)

    # The peak is found even when the clip is already short enough,
    # because _fit_budget_curve may shrink this window a long way later
    # and needs to know what to keep centred when it does.
    peak_at = audio_energy.find_transient_peak(clip_path, 0.0, usable_end, log)

    if usable_end <= limit:
        return 0.0, usable_end, peak_at

    if peak_at is None:
        log(f"[ranking] no clear peak in {name} ({usable_end:.0f}s) "
            f"-- keeping the first {limit:.0f}s")
        return 0.0, limit, None

    start = peak_at - limit * TOPFIVE_PEAK_POSITION_RATIO
    start = max(0.0, min(start, usable_end - limit))
    log(f"[ranking] {name}: {usable_end:.0f}s -> keeping "
        f"{start:.1f}s-{start + limit:.1f}s (payoff at {peak_at:.1f}s)")
    return start, start + limit, peak_at


def _reslice(seg: dict, target: float) -> None:
    """Resize a segment to `target` seconds, keeping its payoff in frame.

    RESIZE, NOT TRIM. The previous version moved `end` and left `start`
    alone, which is safe for a small shave and destructive for a large
    one: a 5.0s window is centred with its payoff at 70% (3.5s in), so
    cutting it to 1.8s by moving the end lands at 1.8s and throws the
    moment away entirely. Under the pacing curve most clips now shrink
    by more than half, so that path would have silently shipped five
    clips of pure setup.
    """
    usable = seg["usable_end"]
    target = max(0.1, min(target, usable))
    peak = seg.get("peak")

    if peak is None:
        # No transient to aim at -- keep the head, which is where
        # _window_for_clip already put this clip's window.
        start = min(seg["start"], max(0.0, usable - target))
    else:
        start = peak - target * TOPFIVE_PEAK_POSITION_RATIO
        start = max(0.0, min(start, usable - target))

    seg["start"] = start
    seg["end"] = start + target


def _fit_budget_curve(segments: list[dict], log) -> list[dict]:
    """Lay the clips out on the measured pacing curve.

    `segments` arrive in PLAYBACK order (worst rank first), so index 0
    is the opener and index 1 is the clip that decides the video.

    NOT A UNIFORM SCALE. The old version multiplied every clip by one
    ratio, which spends the budget evenly across a video whose audience
    leaves at wildly uneven rates -- 7-9%/s during clip 2 against
    1.4-2.5%/s after nine seconds (see config.py's pacing block for the
    per-clip measurements). Even spending buys the most expensive
    seconds at the same price as the cheapest.

    The curve instead pins the opener at RANKING_FIRST_CLIP_SECONDS and
    shares what's left among the rest in proportion to what each earned
    from its own audio peak, so the 1.9x spread that keeps an edit from
    reading as generated survives.
    """
    if not segments:
        return segments

    lengths = [s["end"] - s["start"] for s in segments]
    before = sum(lengths)

    targets = [min(lengths[0], float(RANKING_FIRST_CLIP_SECONDS))]
    tail = lengths[1:]
    if tail:
        # WEIGHTED, not just proportional. Sharing the remainder in
        # proportion to earned length alone gives five max-length clips
        # five identical targets, which is the flop's shape, not the
        # winner's -- the discount on clip 2 is the whole point of the
        # curve and has to survive the case where every clip earned the
        # same. Weight first, then scale to the budget.
        remaining = float(RANKING_TOTAL_SECONDS) - targets[0]
        tail_total = sum(tail)

        if tail_total <= remaining:
            # Already inside the budget. The curve is a CEILING on a
            # long edit, not a mandate to reshape a short one -- an
            # operator who supplied five 2s clips meant five 2s clips.
            targets.extend(tail)
        else:
            # Give Rank #1 (the final tail item) a 1.45x weight so #1 is
            # always the longest clip, matching Bilal's CapCut projects.
            weights = [
                1.45 if i == len(tail) - 1 else (RANKING_SECOND_CLIP_RATIO if i == 0 else 1.0)
                for i in range(len(tail))
            ]
            weighted = [length * w for length, w in zip(tail, weights)]
            ratio = remaining / sum(weighted)
            for length, w in zip(tail, weighted):
                targets.append(max(float(RANKING_CLIP_TRIM_FLOOR_SECONDS),
                                   min(length, w * ratio)))

    for seg, target in zip(segments, targets):
        _reslice(seg, target)

    after = sum(s["end"] - s["start"] for s in segments)
    shape = "  ".join(f"{s['end'] - s['start']:.2f}" for s in segments)
    log(f"[ranking] pacing curve: {before:.1f}s -> {after:.1f}s   [{shape}]")
    if len(segments) > 1:
        second = segments[1]["end"] - segments[1]["start"]
        log(f"[ranking] clip 2 is {second:.2f}s -- the winning edit ran 1.74s here, "
            f"the flop 3.80s")
    return segments


def _prepare_discord_join_intro(job_dir: Path, log) -> Path | None:
    """Trim sfx/Discord_Join.mp3 from 1.50s for 1.05s at vol 1.49 so 0:00 plays
    the exact Discord join pop from Bilal's CapCut drafts."""
    import subprocess
    from workers.capcut_draft_exporter import DISCORD_JOIN_PATH
    if not DISCORD_JOIN_PATH.exists():
        return None
    out_mp3 = job_dir / "discord_join_trimmed.mp3"
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-ss", "1.50", "-t", "1.05",
                "-i", str(DISCORD_JOIN_PATH),
                "-af", "volume=1.49",
                str(out_mp3),
            ],
            capture_output=True, timeout=20, check=True,
        )
        return out_mp3
    except Exception as e:
        log(f"[ranking] couldn't trim Discord_Join.mp3 ({e}) -- using raw file")
        return DISCORD_JOIN_PATH


def _run_pipeline_sync(job_id: str, banner: str, clip_paths: list[str],
                        labels: list[str], clip_sfx: list[str | None],
                        hook_text: str = "", hook_voice_path: str | None = None):
    log = _make_logger(job_id)
    job_dir = CONTENT_DATA_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    try:
        if _checkpoint(job_id):
            _set_status(job_id, "STOPPED")
            return

        _set_status(job_id, "PREPARING")

        missing = [p for p in clip_paths if not Path(p).exists()]
        if missing:
            _set_status(job_id, "ERROR", f"clip file(s) not found: {', '.join(missing)}")
            return

        # Repeat-uploader guard. Checked BEFORE any rendering: this is a
        # sourcing mistake, and the honest thing is to send the operator
        # back for another clip rather than burn four minutes of encode
        # producing a video that will do baseline numbers.
        repeats = clip_uploader.describe_duplicates(clip_paths)
        if repeats:
            if RANKING_BLOCK_REPEAT_UPLOADER:
                _set_status(job_id, "ERROR",
                            f"{repeats} -- two ranks from one account read as the same "
                            f"clip twice and the retention data shows viewers leaving "
                            f"at exactly that cut. Swap one out, or set "
                            f"RANKING_BLOCK_REPEAT_UPLOADER=False to override.")
                return
            log(f"[ranking] WARNING: {repeats}")

        # Ranks count DOWN in playback order: the first file supplied is
        # the worst of the set, the last is #1. That matches how the
        # countdown reads and how topfive_pipeline orders its own.
        count = len(clip_paths)
        ranks = list(range(count, 0, -1))

        segments = []
        for index, (rank, raw_path) in enumerate(zip(ranks, clip_paths)):
            if _checkpoint(job_id):
                _set_status(job_id, "STOPPED")
                return

            source = Path(raw_path)
            seconds = _probe_seconds(source)
            if seconds <= 0:
                _set_status(job_id, "ERROR", f"could not read a duration from {source.name}")
                return

            # Cut a branded outro before choosing the window -- these are
            # frequently TikTok reposts carrying an end card, and letting
            # one into the payoff search means the "peak" can land on the
            # outro sting rather than the moment.
            usable_end = seconds
            if ENABLE_END_CARD_TRIM:
                card_start = end_card_trimmer.detect_end_card_start(source, log)
                if card_start and card_start > TOPFIVE_CLIP_TRIM_FLOOR_SECONDS:
                    usable_end = card_start

            start, end, peak = _window_for_clip(source, usable_end, log)
            default_lvl = f"Lvl {index + 1}"
            raw_label = (labels[index].strip() if index < len(labels) and labels[index] else "")
            segments.append({
                "rank": rank,
                "source": source,
                "start": start,
                "end": end,
                "peak": peak,
                "usable_end": usable_end,
                "label": raw_label or default_lvl,
                "sfx": (clip_sfx[index] if index < len(clip_sfx) else None) or None,
            })

        segments = _fit_budget_curve(segments, log)

        if _checkpoint(job_id):
            _set_status(job_id, "STOPPED")
            return

        # --- Render each clip: trim to its window, crop to 9:16 ---
        _set_status(job_id, "RENDERING")
        for seg in segments:
            if _checkpoint(job_id):
                _set_status(job_id, "STOPPED")
                return

            # Empty subtitle track. These clips carry no dialogue worth
            # captioning and the reference has none -- the only text is
            # the banner, the ladder and the active label.
            ass_path = job_dir / f"clip_{seg['rank']}.ass"
            subtitles.generate_ass([], seg["start"], seg["end"], ass_path,
                                    width=OUTPUT_WIDTH, height=OUTPUT_HEIGHT, log=log)

            clip_path = job_dir / f"clip_{seg['rank']}.mp4"
            # blurred_letterbox=False: supplied clips are already
            # vertical, and letterboxing footage that already fills the
            # frame is the exact problem sourcing vertical clips solves.
            clipper.render_clip(
                seg["source"], seg["start"], seg["end"], ass_path, clip_path, log,
                blurred_letterbox=False,
            )
            seg["clip_path"] = clip_path

        if _checkpoint(job_id):
            _set_status(job_id, "STOPPED")
            return

        # --- Compose: ladder, title, transitions, intro ---
        _set_status(job_id, "COMPOSING")

        whoosh = sfx_library.pick_sfx("whoosh", log)
        discord_intro = _prepare_discord_join_intro(job_dir, log)
        intro_path = discord_intro
        if intro_path is None:
            intro = sfx_library.pick_sfx("intro", log)
            intro_path = intro["audio_path"] if intro else None

        # Parse optional Rank #2 mid-video hook (flash text + voice)
        import re
        from workers.capcut_draft_exporter import DEFAULT_HOOK_VOICE_PATH, parse_four_part_banner
        flash_chunks = []
        if (hook_text or "").strip():
            flash_chunks = [c.strip() for c in re.split(r"\||/", hook_text) if c.strip()]
            if len(flash_chunks) == 1:
                words = flash_chunks[0].split()
                if len(words) >= 3:
                    step = max(1, len(words) // 3)
                    flash_chunks = [
                        " ".join(words[:step]),
                        " ".join(words[step : step * 2]),
                        " ".join(words[step * 2 :]),
                    ]
        resolved_voice = (
            Path(hook_voice_path)
            if hook_voice_path
            else (DEFAULT_HOOK_VOICE_PATH if flash_chunks else None)
        )
        if resolved_voice and not resolved_voice.exists():
            resolved_voice = None

        prop_clips = []
        for seg in segments:
            length = seg["end"] - seg["start"]
            is_rank2_hook = (seg["rank"] == 2) and bool(flash_chunks or resolved_voice)
            prop_clips.append({
                "rank": seg["rank"],
                "path": seg["clip_path"],
                "seconds": length,
                "nickname": seg["label"],
                "emoji": "",
                # The window is already centred on the payoff, so the
                # gag sound belongs at the same place inside it.
                "sfx_path": seg["sfx"],
                "sfx_at": max(0.0, length * TOPFIVE_PEAK_POSITION_RATIO - 0.4),
                "hook_flash_chunks": flash_chunks if is_rank2_hook else [],
                "hook_voice_path": str(resolved_voice) if (is_rank2_hook and resolved_voice) else None,
                "video_volume": 0.54 if is_rank2_hook else 1.0,
            })

        framing_left, topic_red, topic_blue, framing_right = parse_four_part_banner(banner)
        composed = remotion_renderer.render_ranking(
            job_id, prop_clips, framing_left, topic_red, framing_right,
            job_dir / "composed.mp4", log,
            sfx_whoosh=whoosh["audio_path"] if whoosh else None,
            sfx_intro=intro_path,
            intro_fade_seconds=RANKING_INTRO_FADE_SECONDS,
            show_name_pop=RANKING_SHOW_NAME_POP,
            title_highlight2=topic_blue,
        )

        # --- Music bed (QKThr.mp3 from +0.87s offset, cutting off right when #1 starts!) ---
        _set_status(job_id, "MUSIC")
        rank1_start_sec = sum(c["seconds"] for c in prop_clips[:-1]) if len(prop_clips) > 1 else None
        final_path = music_mixer.apply_ranking_bgm(
            composed, job_dir / "final.mp4", job_dir, log,
            cutoff_at_seconds=rank1_start_sec,
        )

        database.update_content_job_metadata(job_id, banner, banner, [])
        database.set_content_job_output(job_id, str(final_path))
        _set_status(job_id, "DONE")
        log("[ranking] job complete")

    except Exception as e:
        log(f"[ranking] ERROR: {e}")
        log(traceback.format_exc())
        _set_status(job_id, "ERROR", str(e))
    finally:
        job_control.cleanup(job_id)


def _banner_parts(banner: str) -> tuple[str, str, str]:
    """Split the banner across the composition's three title slots.

    The composition renders line1 on its own row, then the highlighted
    word plus line2 on a second row. A one-line banner like "Parents
    Reflex Moments" -- which is what the reference uses -- is split so
    the first word leads and the second is accented, rather than being
    forced into the older "Ranking / Funniest / Moments" shape.
    """
    words = [w for w in (banner or "").split() if w]
    if not words:
        return ("Ranking", "Best", "Moments")
    if len(words) == 1:
        return (words[0], "", "")
    if len(words) == 2:
        return (words[0], words[1], "")
    return (words[0], words[1], " ".join(words[2:]))


async def run_content_job_in_background(job_id: str, banner: str, clip_paths: list[str],
                                         labels: list[str], clip_sfx: list[str | None],
                                         hook_text: str = "", hook_voice_path: str | None = None):
    await asyncio.to_thread(
        _run_pipeline_sync, job_id, banner, clip_paths, labels, clip_sfx, hook_text, hook_voice_path
    )
