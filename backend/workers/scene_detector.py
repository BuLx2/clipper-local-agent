"""
workers/scene_detector.py
----------------------------
Raw scene-boundary SIGNALS for movie-mode clip picking -- no judgment,
just detection. Two independent signals, combined by segment_picker.py
(with scene_agent.py's LLM as the final judge) to answer "where does
this scene actually end":

1. SPEECH PAUSES -- a sustained gap between spoken words, computed
   directly from the whisper word timestamps we already have. Cheap
   (pure Python, no new subprocess), but crude on its own: an action
   beat with no dialogue looks identical to genuine silence.

2. VISUAL SHOT CUTS -- ffmpeg's built-in `scene` frame-difference
   filter, which scores how different each frame is from the previous
   one; a score above SCENE_CUT_THRESHOLD usually means a hard edit
   (new shot, likely new scene). More expensive (decodes video), so
   this is SCOPED to a specific [start, end] window rather than run
   over a whole movie -- segment_picker.py only calls this for the
   handful of already-selected clip candidates' end-search windows,
   not every scanned window from the density/energy pass, and not the
   whole film.

Neither signal is treated as ground truth by itself -- see
segment_picker.py's _refine_scene_boundary() for how they're combined
and handed to scene_agent.py for the final call.
"""

import re
import subprocess
from pathlib import Path

from config import SCENE_CUT_THRESHOLD, SCENE_PAUSE_MIN_GAP


def detect_speech_pauses(words: list[dict], min_gap: float = SCENE_PAUSE_MIN_GAP) -> list[tuple[float, float]]:
    """
    Returns [(timestamp, gap_seconds), ...] for every gap between two
    consecutive words that's at least `min_gap` seconds long.
    `timestamp` is the END of the word BEFORE the gap -- the moment
    speech actually stops, which is what we want as a candidate
    "scene ended here" point.
    """
    pauses = []
    for prev_word, next_word in zip(words, words[1:]):
        gap = next_word["start"] - prev_word["end"]
        if gap >= min_gap:
            pauses.append((prev_word["end"], gap))
    return pauses


def detect_shot_cuts(source_path: Path, window_start: float, window_duration: float,
                      log, threshold: float = SCENE_CUT_THRESHOLD) -> list[float]:
    """
    Runs ffmpeg's scene-change detection over [window_start,
    window_start + window_duration] ONLY -- not the whole file, which
    would be a second full decode pass on top of transcription and far
    too slow to run per-candidate. Returns absolute timestamps
    (relative to the SOURCE video, same coordinate space as
    word["start"]/word["end"]) where a hard visual cut was detected.

    HOW IT WORKS: `select='gt(scene,threshold)'` passes through only
    frames whose scene-change score exceeds the threshold; chaining
    `showinfo` after it prints each PASSED frame's pts_time to stderr,
    which is what we parse. Frames that don't clear the threshold are
    dropped by `select` and never reach `showinfo` -- every printed
    pts_time IS a detected cut, nothing else needs filtering out.
    """
    cmd = [
        "ffmpeg", "-ss", str(window_start), "-i", str(source_path), "-t", str(window_duration),
        "-vf", f"select='gt(scene,{threshold})',showinfo", "-f", "null", "-",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)

    matches = re.findall(r"pts_time:(\d+\.?\d*)", result.stderr)
    if not matches:
        log(f"[scene] no visual shot cuts detected in {window_start:.0f}s-{window_start + window_duration:.0f}s")
        return []

    # pts_time in ffmpeg's output is relative to the -ss seek point,
    # NOT the original file -- add window_start back to get timestamps
    # in the same coordinate space as word["start"]/word["end"].
    cuts = [window_start + float(t) for t in matches]
    log(f"[scene] detected {len(cuts)} visual shot cut(s) in {window_start:.0f}s-{window_start + window_duration:.0f}s")
    return cuts