"""
workers/face_tracker.py
--------------------------
Detects where the talking face is positioned horizontally through a
clip, and turns that into a list of "shots" -- contiguous stretches
where the crop stays at one fixed horizontal position, with a hard cut
to a new position when the face jumps (camera angle change, different
speaker, etc.) rather than a smooth pan.

WHY A HARD CUT, NOT SMOOTH FOLLOWING: this was explicit in the request --
the crop should jump when the shot changes, not visibly track/pan
across the frame. That's also just easier to get right: continuous
smooth tracking needs frame-by-frame smoothing to avoid a jittery,
seasick result, while "detect stable shots, cut between them" only
needs to answer one question per shot -- "where does the face sit
during this stretch" -- which is a much more forgiving problem.

WHY OPENCV'S BUILT-IN HAAR CASCADE: it ships inside opencv-python
itself (cv2.data.haarcascades) -- no separate model file to download,
no extra setup step, consistent with this whole project's bias toward
minimizing new installation friction. The honest tradeoff: it's an
older, weaker detector than modern alternatives (MediaPipe, RetinaFace)
-- it does noticeably worse on angled/profile faces and small/distant
faces. It's a reasonable default for "person facing camera, talking,"
which is the case actually described, not a general-purpose solution.

ALGORITHM:
1. Sample frames at FACE_SAMPLE_INTERVAL seconds through the clip's
   [start, end] range (sampling, not every frame, because face
   detection is too slow to run on every frame of a 30-60s clip).
2. For each sample, detect the largest face and record its horizontal
   center (as a fraction of frame width, 0.0-1.0).
3. Group consecutive samples into "shots": a new shot starts whenever
   the detected face position jumps by more than FACE_JUMP_THRESHOLD
   from the current shot's position -- this is what catches a camera
   cut. Small frame-to-frame wobble (natural head movement while
   talking) stays within one shot and does NOT trigger a cut.
4. Each shot's crop position is the MEDIAN of its samples' face
   positions (not the mean -- median is robust to a single bad/missed
   detection inside an otherwise-stable shot).
5. Samples where no face was found fall back to the previous shot's
   position rather than starting a new shot -- a brief missed
   detection shouldn't cause a spurious cut.
"""

import cv2
from pathlib import Path

from config import FACE_SAMPLE_INTERVAL, FACE_JUMP_THRESHOLD, MIN_SHOT_DURATION

_face_cascade = None


def _get_cascade() -> cv2.CascadeClassifier:
    """Loaded once and cached -- same pattern as the whisper/Piper model
    caches elsewhere in this codebase; loading a cascade file is cheap,
    but there's no reason to repeat it needlessly."""
    global _face_cascade
    if _face_cascade is None:
        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        _face_cascade = cv2.CascadeClassifier(cascade_path)
    return _face_cascade


def detect_largest_face(frame) -> tuple[float, float] | None:
    """Returns (center_x_ratio, half_width_ratio) for the largest
    detected face, both as fractions of frame width (0.0-1.0), or None
    if no face was found in this frame. Not underscore-prefixed --
    reused as-is by workers/zoom_agent.py, which needs the face's width
    too (to know how much crop margin is actually safe), not just its
    center like detect_shot_crops below does."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    faces = _get_cascade().detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60))
    if len(faces) == 0:
        return None

    # If multiple faces are detected, assume the largest one (closest
    # to camera) is the person actually talking -- a real but
    # imperfect assumption, see module docstring.
    largest = max(faces, key=lambda f: f[2] * f[3])  # f = (x, y, w, h)
    x, _, w, _ = largest
    frame_width = frame.shape[1]
    return (x + w / 2) / frame_width, (w / 2) / frame_width


def _detect_face_center_x(frame) -> float | None:
    """Returns the horizontal center of the largest detected face, as a
    fraction of frame width (0.0 = left edge, 1.0 = right edge), or
    None if no face was found in this frame."""
    result = detect_largest_face(frame)
    return result[0] if result else None


def detect_shot_crops(video_path: Path, clip_start: float, clip_end: float, log) -> list[dict]:
    """
    Returns a list of shots covering [clip_start, clip_end]:
        [{"start": 5.0, "end": 22.0, "center_x_ratio": 0.42}, ...]

    PERFORMANCE NOTE: this reads frames SEQUENTIALLY with a single seek
    to clip_start, rather than calling cap.set(POS_FRAMES, ...) before
    every sample. Repeated random seeks are a well-known OpenCV
    performance trap on compressed video -- the decoder can't jump to
    an arbitrary frame directly, it has to decode forward from the
    nearest keyframe every time, so doing that once per sample (dozens
    of times per clip) is dramatically slower than seeking ONCE and
    reading forward. We still only run the (relatively expensive) face
    detector on frames that land on the sample interval -- skipped
    frames are decoded (unavoidable when reading sequentially) but not
    analyzed.
    """
    log("[face_track] sampling frames to locate the talking face...")
    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30

    cap.set(cv2.CAP_PROP_POS_FRAMES, int(clip_start * fps))

    samples: list[tuple[float, float | None]] = []
    next_sample_time = clip_start
    frame_index = int(clip_start * fps)

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        current_time = frame_index / fps
        if current_time > clip_end:
            break

        if current_time >= next_sample_time:
            samples.append((current_time, _detect_face_center_x(frame)))
            next_sample_time += FACE_SAMPLE_INTERVAL

        frame_index += 1

    cap.release()

    detected_count = sum(1 for _, x in samples if x is not None)
    log(f"[face_track] found a face in {detected_count}/{len(samples)} sampled frames")

    if detected_count == 0:
        log("[face_track] no faces detected -- falling back to center crop for the whole clip")
        return [{"start": clip_start, "end": clip_end, "center_x_ratio": 0.5}]

    # --- Group samples into shots, cutting when the face position jumps ---
    shots: list[dict] = []
    current_shot_samples: list[float] = []
    current_shot_start = clip_start
    last_known_x = next(x for _, x in samples if x is not None)

    def _close_shot(end_time: float):
        if current_shot_samples:
            sorted_samples = sorted(current_shot_samples)
            median_x = sorted_samples[len(sorted_samples) // 2]
        else:
            median_x = last_known_x
        shots.append({"start": current_shot_start, "end": end_time, "center_x_ratio": median_x})

    for timestamp, x in samples:
        if x is None:
            continue

        shot_duration_so_far = timestamp - current_shot_start
        jumped = current_shot_samples and abs(x - last_known_x) > FACE_JUMP_THRESHOLD

        # Require a MINIMUM shot duration before allowing another cut --
        # this is what stops a single noisy/borderline detection from
        # triggering a rapid-fire sequence of cuts every couple of
        # samples (which is what produced 28 shots in a 60s clip: real
        # camera cuts are rare; head movement while talking is
        # constant, and without a minimum duration, ordinary movement
        # kept re-triggering the jump threshold).
        if jumped and shot_duration_so_far >= MIN_SHOT_DURATION:
            _close_shot(timestamp)
            current_shot_start = timestamp
            current_shot_samples = []

        current_shot_samples.append(x)
        last_known_x = x

    _close_shot(clip_end)

    log(f"[face_track] identified {len(shots)} shot(s) -- crop will hard-cut between them")
    return shots