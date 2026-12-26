"""
workers/segment_picker.py
---------------------------
Stage C: pick clip candidates using TWO combined signals -- speech
density (talking fast/a lot) and audio energy (loud moments: laughing,
reacting, yelling).

WHY COMBINE THEM RATHER THAN PICK ONE: they catch different things. A
rapid back-and-forth argument scores high on density but might not be
loud. A sudden scream or crowd reaction scores high on energy but might
have almost no words in it. Requiring (or rewarding) both increases the
odds a selected window is a real moment, not just an artifact of one
narrow signal's blind spot.

WHY ADAPTIVE COUNT: a candidate must clear a quality bar relative to
THIS video's own average combined score, so clip count adapts to how
many genuinely strong moments the source actually has, rather than a
fixed number.

MOVIE-MODE SCENE AWARENESS (pick_movie_segments): movie mode used to
call pick_segments() with min_seconds == max_seconds -- a fixed 60s
window and NO scene awareness at all (that fixed size was the original
workaround for the picker having no way to tell when a scene had
actually ended). pick_movie_segments() replaces that for movie mode:
it still uses the same density/energy scoring to find candidate START
points, and the same greedy non-overlapping selection (via
pick_segments() itself, just scanning within
MOVIE_SCENE_MIN_SECONDS..MOVIE_SCENE_MAX_SECONDS instead of a fixed
size) -- but then REFINES each selected clip's END using
scene_detector.py's pause/shot-cut signals plus scene_agent.py's LLM
judgment, snapping it to wherever the scene actually concludes within
that range, instead of an arbitrary density-driven cutoff.

Podcast mode is UNCHANGED -- still calls pick_segments() directly with
fixed-window growing, no scene refinement (this was an explicit scope
decision: scene-boundary refinement is movie-mode only for now).
"""

from pathlib import Path

from config import (
    CLIP_MIN_SECONDS, CLIP_MAX_SECONDS, SEGMENT_SCAN_STEP,
    MIN_SEGMENT_SCORE_RATIO, MAX_CLIPS_PER_JOB_SAFETY_CAP,
    DENSITY_WEIGHT, ENERGY_WEIGHT,
    TOPIC_DENSITY_WEIGHT, TOPIC_ENERGY_WEIGHT, TOPIC_WEIGHT,
    MOVIE_SCENE_MIN_SECONDS, MOVIE_SCENE_MAX_SECONDS, SCENE_BOUNDARY_MATCH_TOLERANCE,
    LLM_SCORING_MAX_CANDIDATES, SEGMENT_BOUNDARY_SNAP_SECONDS,
)
from workers import scene_detector, scene_agent, llm_segment_scorer


def _words_in_range(words: list[dict], start: float, end: float) -> list[dict]:
    return [w for w in words if w["start"] >= start and w["end"] <= end]


def _density(words: list[dict], start: float, end: float) -> float:
    duration = end - start
    if duration <= 0:
        return 0.0
    return len(_words_in_range(words, start, end)) / duration


def _avg_energy(energy_profile: list[tuple[float, float]], start: float, end: float) -> float:
    vals = [e for t, e in energy_profile if start <= t < end]
    return sum(vals) / len(vals) if vals else 0.0


def _topic_score(words: list[dict], start: float, end: float, topic_keywords: list[str]) -> int:
    """Counts how many topic keywords/phrases (see
    workers/topic_relevance_agent.py) appear in this window's own
    transcript text -- a simple containment count, not semantic
    similarity, matching the same "good enough, zero extra dependency"
    philosophy as the rest of this file's heuristics."""
    window_text = " ".join(w["word"] for w in _words_in_range(words, start, end)).lower()
    return sum(1 for kw in topic_keywords if kw in window_text)


def _normalize(values: list[float]) -> list[float]:
    """Min-max normalize to 0-1, relative to this specific video's own
    range -- same principle as the adaptive quality bar: we're always
    comparing a video against itself, never against a fixed absolute
    number, since "loud" or "dense" means different things for
    different source material."""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.5] * len(values)  # all equal -- no useful signal either way
    return [(v - lo) / (hi - lo) for v in values]


def _snap_to_speech_boundaries(clip: dict, pauses: list[tuple[float, float]], max_shift: float, log,
                                max_duration: float | None = None) -> dict:
    """
    Nudges a candidate clip's start/end to the nearest real speech pause
    (see scene_detector.detect_speech_pauses) within `max_shift` seconds,
    so it begins right after a pause instead of mid-sentence and ends
    right before one instead of trailing off mid-word. Candidates are
    picked on the SEGMENT_SCAN_STEP grid with no awareness of sentence
    boundaries otherwise -- if no pause is found within range for an
    edge, that edge is left exactly as picked rather than guessing at a
    boundary that isn't really there (same policy as movie mode's own
    scene-boundary refinement below).

    `max_duration`, when given, is a hard ceiling this function will
    never push the clip past -- the END snap only considers pauses that
    keep it within `max_duration` of the (possibly already snapped)
    START, and a final clamp backstops the rare case where even that
    isn't enough (e.g. the START snapped backward far enough that the
    ORIGINAL end is already over budget relative to it). Every caller
    that cares about a real total-runtime budget (e.g. topfive_pipeline,
    where TOPFIVE_CLIP_COUNT clips must sum to under
    TOPFIVE_MAX_TOTAL_SECONDS) needs this -- an unbounded snap can drift
    a clip up to `max_shift` seconds past its intended max length.
    """
    if not pauses:
        return clip

    # A pause's own timestamp is where speech STOPS (prev_word.end) --
    # already the right anchor for snapping an END. The matching
    # SENTENCE-START anchor is that same timestamp plus the gap length
    # (i.e. next_word.start), since detect_speech_pauses only reports
    # the gap, not the following word's own start time.
    sentence_ends = [t for t, _gap in pauses]
    sentence_starts = [t + gap for t, gap in pauses]

    def _nearest_within(target: float, candidates: list[float]) -> float | None:
        if not candidates:
            return None
        best = min(candidates, key=lambda c: abs(c - target))
        return best if abs(best - target) <= max_shift else None

    snapped = dict(clip)
    new_start = _nearest_within(clip["start"], sentence_starts)
    if new_start is not None:
        snapped["start"] = new_start

    end_candidates = sentence_ends
    if max_duration is not None:
        end_ceiling = snapped["start"] + max_duration
        end_candidates = [t for t in sentence_ends if t <= end_ceiling]
    new_end = _nearest_within(clip["end"], end_candidates)
    if new_end is not None and new_end > snapped["start"]:
        snapped["end"] = new_end

    if max_duration is not None:
        snapped["end"] = min(snapped["end"], snapped["start"] + max_duration)

    if snapped["start"] != clip["start"] or snapped["end"] != clip["end"]:
        log(f"[analyze] snapped clip {clip['start']:.0f}s-{clip['end']:.0f}s to speech "
            f"boundaries -> {snapped['start']:.0f}s-{snapped['end']:.0f}s")
    return snapped


def pick_segments(words: list[dict], energy_profile: list[tuple[float, float]], log,
                   min_seconds: int | None = None, max_seconds: int | None = None,
                   max_clips: int | None = None, topic_keywords: list[str] | None = None,
                   scoring_config: dict | None = None) -> list[dict]:
    """
    Returns candidate clips, sorted chronologically, non-overlapping:
        [{"start": 12.0, "end": 52.0, "score": 0.83,
          "density_score": 3.4, "energy_score": 0.71}, ...]
    `score` is the combined, weighted, normalized score used for
    selection; the raw component scores are kept alongside it for
    logging/debugging, so you can see WHY a window was picked.

    `max_clips` overrides MAX_CLIPS_PER_JOB_SAFETY_CAP for this call
    only -- e.g. the topfive pipeline asks for exactly 5 regardless of
    what a regular podcast/movie job would otherwise cap at.

    `topic_keywords` (see workers/topic_relevance_agent.py) adds a
    THIRD signal -- does this window's own transcript text actually
    mention what the source video is about -- using
    TOPIC_DENSITY_WEIGHT/TOPIC_ENERGY_WEIGHT/TOPIC_WEIGHT instead of the
    plain DENSITY_WEIGHT/ENERGY_WEIGHT split. Omitted or empty (movie
    mode, Top 5, local files, or a failed topic lookup) falls back to
    the original density+energy-only scoring, unchanged.

    `scoring_config` (a niche config dict, see niches/__init__.py, plus an
    optional "diarized_words" key) is None for every existing caller --
    behavior in that case is 100% unchanged from before this parameter
    existed. When scoring_config["scoring_mode"] == "llm", candidate
    windows are scored by workers/llm_segment_scorer.py instead of the
    density/energy/topic formula below; selected segments also carry a
    "topic_slug" in that case (used by workers/naming.py, None if the LLM
    call failed for that window's batch).
    """
    if not words:
        log("[analyze] no words in transcript, cannot pick segments")
        return []

    effective_min = min_seconds if min_seconds is not None else CLIP_MIN_SECONDS
    effective_max = max_seconds if max_seconds is not None else CLIP_MAX_SECONDS

    total_duration = words[-1]["end"]
    log(f"[analyze] scanning {total_duration:.0f}s for high-density AND high-energy windows")

    # Real speech pauses, computed once and reused below both to stop a
    # window's growth at the first natural break past the minimum length
    # (see the growth loop) and to snap final start/end onto one (see
    # _snap_to_speech_boundaries, applied to `selected` further down).
    pauses = scene_detector.detect_speech_pauses(words)

    # LLM-scored candidates cost a real batched Ollama call each; the
    # heuristic's plain arithmetic doesn't. Spacing LLM candidates by the
    # window's own minimum length (instead of the dense SEGMENT_SCAN_STEP
    # scan) keeps candidate count sane on long videos -- windows still
    # naturally overlap whenever growth below pushes one past the next
    # candidate's start, so this doesn't lose "overlapping windows."
    is_llm_scoring = bool(scoring_config and scoring_config.get("scoring_mode") == "llm")
    candidate_stride = effective_min if is_llm_scoring else SEGMENT_SCAN_STEP

    raw_candidates = []
    t = 0.0
    while t + effective_min <= total_duration:
        window_end = t + effective_min
        best_end = window_end
        best_density = _density(words, t, window_end)

        # The first real pause past the minimum window IS "the moment
        # actually over" -- stop growth there instead of continuing to
        # the density check below. Without this, growth almost never
        # stops on its own: one pause inside a growing multi-word window
        # only dilutes the AVERAGE density a little, rarely enough to
        # cross the 10%-drop line below, so in practice every candidate
        # just grew to effective_max regardless of content -- confirmed
        # against real output, every recent clip across several
        # different videos landed on exactly effective_max.
        next_pause = next((p for p, _gap in pauses if window_end <= p <= t + effective_max), None)

        grown_end = window_end
        while grown_end + SEGMENT_SCAN_STEP <= t + effective_max:
            grown_end += SEGMENT_SCAN_STEP
            if next_pause is not None and grown_end > next_pause:
                break
            grown_density = _density(words, t, grown_end)
            if grown_density >= best_density * 0.9:
                best_end = grown_end
                best_density = grown_density

        energy = _avg_energy(energy_profile, t, best_end)
        candidate = {"start": t, "end": best_end, "density_score": best_density, "energy_score": energy}
        if topic_keywords:
            candidate["topic_score"] = _topic_score(words, t, best_end, topic_keywords)
        raw_candidates.append(candidate)
        t += candidate_stride

    if not raw_candidates:
        return []

    # Hard ceiling regardless of video length -- a pathologically long
    # source (multi-hour stream) could still produce more candidates than
    # is practical to LLM-score even at the wider stride above. Evenly
    # subsampled (not just truncated to the first N) so coverage stays
    # spread across the whole video rather than only its first portion.
    if is_llm_scoring and len(raw_candidates) > LLM_SCORING_MAX_CANDIDATES:
        step = len(raw_candidates) / LLM_SCORING_MAX_CANDIDATES
        raw_candidates = [raw_candidates[int(i * step)] for i in range(LLM_SCORING_MAX_CANDIDATES)]
        log(f"[analyze] capped to {LLM_SCORING_MAX_CANDIDATES} evenly-spaced candidates for LLM scoring "
            f"(video too long to score every window individually)")

    # --- Combine the signals into one normalized score per candidate ---
    if scoring_config and scoring_config.get("scoring_mode") == "llm":
        raw_candidates = llm_segment_scorer.score_candidates(
            raw_candidates, words, scoring_config, scoring_config.get("diarized_words"), log,
        )
        norm_llm = _normalize([c["score"] for c in raw_candidates])
        for c, ns in zip(raw_candidates, norm_llm):
            c["score"] = ns
        log(f"[analyze] scoring via LLM ({scoring_config.get('id', 'unnamed niche')})")
    else:
        norm_density = _normalize([c["density_score"] for c in raw_candidates])
        norm_energy = _normalize([c["energy_score"] for c in raw_candidates])
        if topic_keywords:
            norm_topic = _normalize([c["topic_score"] for c in raw_candidates])
            for c, nd, ne, nt in zip(raw_candidates, norm_density, norm_energy, norm_topic):
                c["score"] = TOPIC_DENSITY_WEIGHT * nd + TOPIC_ENERGY_WEIGHT * ne + TOPIC_WEIGHT * nt
            log(f"[analyze] scoring with topic relevance active ({len(topic_keywords)} keyword(s))")
        else:
            for c, nd, ne in zip(raw_candidates, norm_density, norm_energy):
                c["score"] = DENSITY_WEIGHT * nd + ENERGY_WEIGHT * ne

    average_score = sum(c["score"] for c in raw_candidates) / len(raw_candidates)
    quality_bar = average_score * MIN_SEGMENT_SCORE_RATIO
    qualifying = [c for c in raw_candidates if c["score"] >= quality_bar]
    log(f"[analyze] {len(qualifying)}/{len(raw_candidates)} windows clear the combined quality bar")

    effective_max_clips = max_clips if max_clips is not None else MAX_CLIPS_PER_JOB_SAFETY_CAP

    qualifying.sort(key=lambda c: c["score"], reverse=True)
    selected: list[dict] = []
    for c in qualifying:
        overlaps = any(not (c["end"] <= s["start"] or c["start"] >= s["end"]) for s in selected)
        if not overlaps:
            selected.append(c)
        if len(selected) >= effective_max_clips:
            break

    selected.sort(key=lambda c: c["start"])
    selected = [
        _snap_to_speech_boundaries(c, pauses, SEGMENT_BOUNDARY_SNAP_SECONDS, log, max_duration=effective_max)
        for c in selected
    ]
    log(f"[analyze] agent chose to render {len(selected)} clip(s) from this video")
    for s in selected:
        topic_part = f", topic_hits={s['topic_score']}" if "topic_score" in s else ""
        slug_part = f", topic_slug=\"{s['topic_slug']}\"" if s.get("topic_slug") else ""
        log(f"[analyze] clip {s['start']:.0f}s-{s['end']:.0f}s "
            f"(combined={s['score']:.2f}, density={s['density_score']:.2f} words/s, energy={s['energy_score']:.0f}{topic_part}{slug_part})")

    return selected


def _merge_boundary_candidates(pause_points: list[tuple[float, float]], cut_points: list[float],
                                tolerance: float = SCENE_BOUNDARY_MATCH_TOLERANCE) -> list[dict]:
    """
    Merges pause timestamps and shot-cut timestamps into one sorted
    list of {"time", "confidence"} dicts. Two points from DIFFERENT
    signals within `tolerance` seconds of each other collapse into ONE
    "strong" candidate (both signals agree, averaged); everything else
    stays its own "weak" candidate (only one signal fired there).
    """
    tagged = [(t, "pause") for t, _gap in pause_points] + [(t, "cut") for t in cut_points]
    tagged.sort(key=lambda x: x[0])

    merged = []
    i = 0
    while i < len(tagged):
        t, source = tagged[i]
        j = i + 1
        matched = False
        while j < len(tagged) and tagged[j][0] - t <= tolerance:
            if tagged[j][1] != source:
                avg_time = (t + tagged[j][0]) / 2
                merged.append({"time": avg_time, "confidence": "strong"})
                matched = True
                tagged.pop(j)
                break
            j += 1
        if not matched:
            merged.append({"time": t, "confidence": "weak"})
        i += 1

    merged.sort(key=lambda c: c["time"])
    return merged


def _refine_scene_boundary(clip: dict, words: list[dict], source_path: Path, log) -> dict:
    """
    Given an already-selected clip (start/end from the initial
    density/energy scan), searches for a better END point within
    [start + MOVIE_SCENE_MIN_SECONDS, start + MOVIE_SCENE_MAX_SECONDS]
    using scene_detector's pause + shot-cut signals, then asks
    scene_agent to judge between whatever candidates are found. Returns
    a NEW clip dict with `end` possibly adjusted (start/score
    untouched); if no boundary candidates are found in range at all,
    returns the clip UNCHANGED rather than guessing at one.
    """
    search_start = clip["start"] + MOVIE_SCENE_MIN_SECONDS
    search_end = clip["start"] + MOVIE_SCENE_MAX_SECONDS

    pause_points = [
        (t, gap) for t, gap in scene_detector.detect_speech_pauses(words)
        if search_start <= t <= search_end
    ]
    cut_points = scene_detector.detect_shot_cuts(
        source_path, search_start, search_end - search_start, log
    )

    candidates = _merge_boundary_candidates(pause_points, cut_points)
    if not candidates:
        log(f"[analyze] no scene boundary candidates found for clip starting {clip['start']:.0f}s -- "
            f"keeping original end {clip['end']:.0f}s")
        return clip

    chosen = scene_agent.choose_scene_boundary(words, clip["start"], candidates, log)
    refined = dict(clip)
    refined["end"] = chosen["time"]
    log(f"[analyze] refined clip {clip['start']:.0f}s: end {clip['end']:.0f}s -> {refined['end']:.0f}s "
        f"(scene boundary, {chosen['confidence']} signal)")
    return refined


def pick_movie_segments(words: list[dict], energy_profile: list[tuple[float, float]],
                         source_path: Path, log) -> list[dict]:
    """
    Movie-mode entry point: same density/energy candidate selection as
    pick_segments(), scanning within
    MOVIE_SCENE_MIN_SECONDS..MOVIE_SCENE_MAX_SECONDS instead of a fixed
    window -- then refines each selected clip's END to the nearest
    genuine scene conclusion via scene_detector + scene_agent.
    """
    initial = pick_segments(
        words, energy_profile, log,
        min_seconds=MOVIE_SCENE_MIN_SECONDS, max_seconds=MOVIE_SCENE_MAX_SECONDS,
    )
    if not initial:
        return initial

    log(f"[analyze] refining {len(initial)} clip(s) to their actual scene boundaries...")
    refined = [_refine_scene_boundary(c, words, source_path, log) for c in initial]
    return refined