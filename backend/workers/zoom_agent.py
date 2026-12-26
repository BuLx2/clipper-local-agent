"""
workers/zoom_agent.py
-------------------------
Topfive-pipeline-only: decides how much to zoom in on a clip's
blurred-letterbox render (workers/clipper.py's _build_blurred_letterbox_
video) without cropping the talking face out of frame.

WHY THIS EXISTS: that render mode deliberately showed the FULL source
frame (zoom=1, nothing cropped) -- safe, but visually flat next to a
real Top-5-style short where the subject fills more of the frame.
Zooming in helps, but a FIXED zoom amount risks cropping the actual
face out of frame entirely on any clip where they're not perfectly
centered -- unwatchable is worse than flat. find_safe_zoom() picks the
largest zoom, from config.TOPFIVE_ZOOM_CANDIDATES (capped at
TOPFIVE_ZOOM_MAX), that keeps every SAMPLED moment's detected face
fully inside the crop (plus TOPFIVE_ZOOM_FACE_MARGIN of clearance) --
checked across the whole clip, not just its first frame, since a face
that's safe at t=0 can easily drift toward an edge by t=12.

REUSES face_tracker's own face detector (same Haar cascade, same
"sample sequentially, don't seek per-sample" performance reasoning --
see that module's docstring) instead of duplicating it.
"""

import cv2
import numpy as np
from pathlib import Path

from config import (
    FACE_SAMPLE_INTERVAL, TOPFIVE_ZOOM_CANDIDATES, TOPFIVE_ZOOM_FACE_MARGIN,
    TOPFIVE_MIN_SUBJECT_FACE_RATIO, TOPFIVE_MOTION_KEEP_RATIO,
)
from workers.face_tracker import detect_largest_face


def _sample_faces(video_path: Path, start: float, end: float, log) -> list[tuple[float, float]]:
    """Returns [(center_x_ratio, half_width_ratio), ...] for every
    sampled frame where a face was found -- same sampling cadence and
    sequential-seek-once-then-read approach as face_tracker.
    detect_shot_crops, for the same performance reason."""
    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start * fps))

    faces: list[tuple[float, float]] = []
    next_sample_time = start
    frame_index = int(start * fps)

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        current_time = frame_index / fps
        if current_time > end:
            break

        if current_time >= next_sample_time:
            detected = detect_largest_face(frame)
            if detected is not None:
                faces.append(detected)
            next_sample_time += FACE_SAMPLE_INTERVAL

        frame_index += 1

    cap.release()
    return faces


def _sample_motion(video_path: Path, start: float, end: float, log) -> tuple[float, float] | None:
    """
    Where the ACTION is, for footage with no subject-sized face -- the
    case face detection simply has no answer for (a crash, an animal, a
    goal, gameplay). Returns (focus_x_ratio, half_width_ratio) covering
    TOPFIVE_MOTION_KEEP_RATIO of all detected motion, or None if the
    clip is essentially static (a locked-off shot gives no signal, so
    there's nothing to frame toward).

    Method: absolute difference between consecutive sampled frames,
    summed per COLUMN, giving a 1-D "how much movement happened at this
    horizontal position" profile over the whole clip. The focus is that
    profile's centroid; the half-width is the narrowest span around it
    still containing the required share of the motion. Deliberately
    column-only -- the crop this feeds is horizontal-only (see
    clipper._build_blurred_letterbox_video), so vertical motion is not
    a decision this function gets to make.
    """
    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start * fps))

    column_motion = None
    prev_small = None
    next_sample_time = start
    frame_index = int(start * fps)

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        current_time = frame_index / fps
        if current_time > end:
            break

        if current_time >= next_sample_time:
            # Downscale before differencing -- this is a coarse "where"
            # question, and full-res diffing every sample is pure cost.
            small = cv2.cvtColor(cv2.resize(frame, (240, 135)), cv2.COLOR_BGR2GRAY)
            if prev_small is not None:
                diff = cv2.absdiff(small, prev_small).sum(axis=0).astype(np.float64)
                column_motion = diff if column_motion is None else column_motion + diff
            prev_small = small
            next_sample_time += FACE_SAMPLE_INTERVAL

        frame_index += 1

    cap.release()

    if column_motion is None or column_motion.sum() <= 0:
        return None

    total = column_motion.sum()
    positions = (np.arange(len(column_motion)) + 0.5) / len(column_motion)
    focus_x = float((column_motion * positions).sum() / total)

    # Grow a window outward from the centroid until it holds the
    # required share of the motion -- this is what stops the zoom from
    # cropping half the action out when the movement is spread wide.
    order = np.argsort(np.abs(positions - focus_x))
    kept = 0.0
    half_width = 0.0
    for idx in order:
        kept += column_motion[idx]
        half_width = max(half_width, abs(positions[idx] - focus_x))
        if kept >= total * TOPFIVE_MOTION_KEEP_RATIO:
            break

    return focus_x, float(half_width)


def _window_for_zoom(zoom: float, focus_x: float) -> tuple[float, float]:
    """The visible crop window, in SOURCE-frame-width fractions (0-1),
    for a given zoom centered on `focus_x` -- clamped to stay within
    the frame, same edge-clamping logic as face_tracker.detect_shot_
    crops uses in pixel space, just expressed in ratio terms here."""
    half_width = 1.0 / (2.0 * zoom)
    left = max(0.0, min(focus_x - half_width, 1.0 - 2 * half_width))
    return left, left + 2 * half_width


def find_safe_zoom(video_path: Path, start: float, end: float, log) -> tuple[float, float]:
    """
    Returns (zoom, focus_x_ratio):
      zoom          -- 1.0 (today's unchanged behavior) up to
                        config.TOPFIVE_ZOOM_MAX, the largest candidate
                        that keeps every sampled face safely in frame.
      focus_x_ratio -- horizontal crop center (0-1), the MEDIAN of every
                        sampled face's own center -- robust to one bad
                        detection the same way face_tracker's shot crop
                        position is (see its docstring).

    Falls back to (1.0, 0.5) -- no zoom, dead center, i.e. exactly what
    _build_blurred_letterbox_video already did before this existed --
    whenever no face was reliably found across the clip, since there's
    nothing to safely zoom toward.
    """
    all_faces = _sample_faces(video_path, start, end, log)
    # Background faces are NOISE here, not signal -- see
    # config.TOPFIVE_MIN_SUBJECT_FACE_RATIO. Keeping them would both
    # drag focus_x toward whoever happens to be standing at the edge
    # AND block every zoom candidate (a crowd spans the full width, so
    # "keep every face in frame" resolves to "never zoom").
    faces = [(c, hw) for c, hw in all_faces if hw >= TOPFIVE_MIN_SUBJECT_FACE_RATIO]
    ignored = len(all_faces) - len(faces)
    if ignored:
        log(f"[zoom] ignoring {ignored} background-sized face(s) (< {TOPFIVE_MIN_SUBJECT_FACE_RATIO:.0%} of frame width)")

    if faces:
        centers = sorted(c for c, _hw in faces)
        focus_x = centers[len(centers) // 2]
        constraints = [
            (c - hw - TOPFIVE_ZOOM_FACE_MARGIN, c + hw + TOPFIVE_ZOOM_FACE_MARGIN)
            for c, hw in faces
        ]
        basis = f"{len(faces)} subject face sample(s)"
    else:
        motion = _sample_motion(video_path, start, end, log)
        if motion is None:
            log("[zoom] no subject face and no usable motion -- leaving it at zoom=1.0 (unchanged)")
            return 1.0, 0.5
        focus_x, half_width = motion
        constraints = [(focus_x - half_width, focus_x + half_width)]
        basis = f"motion (spread +/-{half_width:.2f})"

    safe_zoom = 1.0
    for zoom in sorted(TOPFIVE_ZOOM_CANDIDATES):
        left, right = _window_for_zoom(zoom, focus_x)
        if all(lo >= left and hi <= right for lo, hi in constraints):
            safe_zoom = zoom
        else:
            break  # candidates are ascending -- anything larger is only tighter, never safe again

    log(f"[zoom] {basis}, focus_x={focus_x:.2f} -- chosen zoom={safe_zoom:.2f}")
    return safe_zoom, focus_x
