"""
workers/end_card_trimmer.py
-------------------------------
Finds the branded end card tacked onto the back of a clip -- the
TikTok/Instagram outro (handle + logo on a near-still frame) that comes
along for the ride when a clip has been reposted, which is most of what
workers/reddit_source.py finds.

HOW IT DETECTS ONE, AND WHY THAT WAY: an end card is essentially a
STILL IMAGE held for a second or two, while real footage keeps moving.
So this measures frame-to-frame change across the tail of the clip and
looks for the point where movement collapses and stays collapsed to the
end. That works regardless of what the card actually says or looks
like -- no logo matching, no OCR, nothing to keep updated when a
platform restyles its outro.

Deliberately NOT a blanket "chop the last N seconds": plenty of clips
end on the actual payoff, and trimming those would throw away the exact
moment the clip exists for. This only cuts when the tail really is
static.

WHY THE STILLNESS BAR IS ~ZERO RATHER THAN "LOW": measured over 118
real clips, genuine footage never falls below about 0.17 mean
frame-to-frame change -- sensor grain and compression noise keep every
frame slightly different even on a locked-off security camera in near
darkness. A rendered card is one image repeated, and measures 0.00.
An earlier "low" bar of 1.4 sat INSIDE that noise floor and trimmed
real content on 8 of those 118 clips (static-camera and dark footage
both read as "not moving"). The cut-spike check is the second half of
the same idea: a card is switched to abruptly, so real footage that
merely ends on a held shot no longer qualifies. Together these took
false positives to 0 of 118 while still catching the synthetic and
re-encoded controls.

KNOWN LIMIT: a card that FADES in is only partly caught -- the fade
itself still counts as movement, so only the settled remainder is
trimmed, and if that remainder is under END_CARD_MIN_SECONDS nothing
is trimmed at all. That's deliberate; the alternative guesses at where
a fade "really" began and risks eating the payoff frame. Hard-cut
cards, which is what TikTok and Reels actually emit, are caught exactly.

Same downscale-then-diff approach as zoom_agent._sample_motion -- this
is a coarse "is anything moving" question and full-resolution
comparison would be pure cost.
"""

import cv2
import numpy as np
from pathlib import Path

from config import (
    END_CARD_MAX_SECONDS, END_CARD_STILLNESS_THRESHOLD,
    END_CARD_MIN_SECONDS, END_CARD_SAMPLE_FPS, END_CARD_CUT_SPIKE,
)


def detect_end_card_start(video_path: Path, log) -> float | None:
    """
    Seconds into the clip where a static end card begins, or None if the
    tail keeps moving (i.e. there's nothing to trim).

    Only ever inspects the last END_CARD_MAX_SECONDS -- an outro lives
    at the end by definition, and a still stretch in the middle of a
    clip is content (a held reaction, a slow-motion beat), not an outro.
    """
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return None

    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
    duration = frame_count / fps if fps else 0
    if duration <= END_CARD_MIN_SECONDS * 2:
        cap.release()
        return None

    window_start = max(0.0, duration - END_CARD_MAX_SECONDS)
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(window_start * fps))

    step = max(1, int(round(fps / END_CARD_SAMPLE_FPS)))
    samples: list[tuple[float, float]] = []  # (timestamp, movement)
    prev = None
    index = int(window_start * fps)

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if (index - int(window_start * fps)) % step == 0:
            small = cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY)
            if prev is not None:
                movement = float(np.abs(small.astype(np.int16) - prev.astype(np.int16)).mean())
                samples.append((index / fps, movement))
            prev = small
        index += 1

    cap.release()
    if len(samples) < 3:
        return None

    # Walk backwards while frames are essentially unchanging; the point
    # where movement resumes is where the real footage ended.
    card_start = None
    boundary_movement = None
    for position in range(len(samples) - 1, -1, -1):
        timestamp, movement = samples[position]
        if movement <= END_CARD_STILLNESS_THRESHOLD:
            card_start = timestamp
        else:
            # First moving frame below the still run -- this is the cut.
            boundary_movement = movement
            break

    if card_start is None:
        return None

    # CONFIRM IT WAS CUT TO. Without this, any clip whose tail happens
    # to be still reads as an end card. A card arrives as a hard switch
    # to a different image, so the frame where the stillness begins
    # differs sharply from the one before it.
    #
    # boundary_movement is None when the ENTIRE inspected window was
    # still -- there's no earlier frame to compare against, but a
    # multi-second dead-still tail is a card (or a frozen video) either
    # way, so that case is accepted.
    if boundary_movement is not None and boundary_movement < END_CARD_CUT_SPIKE:
        return None

    trimmed = duration - card_start
    if trimmed < END_CARD_MIN_SECONDS:
        # A brief still moment at the very end is just the footage
        # settling, not a card worth cutting.
        return None

    log(f"[endcard] static tail from {card_start:.1f}s "
        f"({trimmed:.1f}s of {duration:.1f}s) -- trimming outro")
    return card_start
