"""
workers/clip_dedupe.py
-------------------------
Stops the same footage shipping twice.

WHY THIS EXISTS: the format ledger re-runs a proven premise several
times (the reference channel runs a winner five or six times in a week).
Each run searches the same subreddits with the same phrasings, so it
sees substantially the same posts. Without a gate, run 2 and run 3 use
clips run 1 already used -- and a viewer who sees the same fail twice in
a week has learned exactly what kind of channel this is.

WHY NOT JUST COMPARE URLS: the same clip is reposted constantly, to
different subreddits, by different accounts, under different titles. One
v.redd.it URL per repost, same footage every time. A URL check catches
only the case where Reddit's search returned the literal same post
twice, which is the minority.

So there are two gates, and they run at different points because they
cost different amounts:

  * URL match      -- free, one indexed lookup, runs BEFORE download.
  * Perceptual     -- needs the file, so it runs AFTER download.

THE SIGNATURE is a plain average-hash over DEDUPE_FRAME_COUNT frames:
each frame is reduced to a DEDUPE_FRAME_EDGE square of grayscale and
thresholded against its own median, giving one bit per pixel. Comparing
against the frame's OWN median rather than a fixed level is what makes
it survive a re-encode at different brightness/contrast, which every
repost is.

This is deliberately not a research-grade video fingerprint. It catches
"same clip, recompressed, maybe rescaled", which is what a repost is. It
will NOT catch a clip that has been mirrored, heavily cropped, or
re-cut to different in/out points -- those are a different and much more
expensive problem, and they are not what breaks a re-run.
"""

import subprocess

import numpy as np

from config import (
    DEDUPE_FRAME_COUNT, DEDUPE_SAMPLE_FPS, DEDUPE_FRAME_EDGE,
    DEDUPE_MAX_HAMMING_RATIO,
)

# 8 frames * 16 * 16 = 2048
SIGNATURE_BITS = DEDUPE_FRAME_COUNT * DEDUPE_FRAME_EDGE * DEDUPE_FRAME_EDGE


def _sample_frames(video_path) -> np.ndarray | None:
    """(DEDUPE_FRAME_COUNT, edge, edge) uint8, or None.

    ONE ffmpeg call, not one per frame: decoding the clip at a low fps
    into 16x16 grayscale is a few hundred bytes per frame, so pulling
    more frames than needed and subsampling in numpy is cheaper than
    DEDUPE_FRAME_COUNT separate seeks -- and it doesn't depend on
    knowing the duration up front.
    """
    edge = DEDUPE_FRAME_EDGE
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(video_path),
        "-vf", f"fps={DEDUPE_SAMPLE_FPS},scale={edge}:{edge}",
        "-pix_fmt", "gray", "-f", "rawvideo", "-",
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0 or not result.stdout:
        return None

    frame_bytes = edge * edge
    available = len(result.stdout) // frame_bytes
    if available == 0:
        return None

    frames = np.frombuffer(
        result.stdout[:available * frame_bytes], dtype=np.uint8
    ).reshape(available, edge, edge)

    # Evenly spaced across the whole clip. A very short clip may yield
    # fewer frames than we want -- repeating indices keeps the signature
    # a fixed width so every signature stays comparable to every other.
    picks = np.linspace(0, available - 1, DEDUPE_FRAME_COUNT).round().astype(int)
    return frames[picks]


def compute_signature(video_path, log) -> str | None:
    """Hex signature for a downloaded clip, or None if it can't be read.

    None means "don't know", never "not a duplicate" -- callers must
    treat it as a gate that didn't run, and decide for themselves
    whether to let the clip through. Here that decision is: let it
    through. A clip we can't fingerprint is still a usable clip, and
    silently dropping footage because ffmpeg hiccuped would be worse
    than an occasional repeat.
    """
    frames = _sample_frames(video_path)
    if frames is None:
        log(f"[dedupe] couldn't read frames from {getattr(video_path, 'name', video_path)} -- skipping the check")
        return None

    bits = []
    for frame in frames:
        flat = frame.reshape(-1).astype(np.float32)
        # Per-frame median, NOT a global or fixed threshold -- see the
        # module docstring. This is the whole reason a re-encode at
        # different brightness still matches.
        bits.append(flat > np.median(flat))

    packed = np.packbits(np.concatenate(bits))
    return packed.tobytes().hex()


def hamming_distance(left: str, right: str) -> int:
    """Differing bits between two signatures. Mismatched widths return
    SIGNATURE_BITS (maximally different) rather than raising -- an old
    row written under a different DEDUPE_FRAME_COUNT should simply never
    match, not crash the job that read it."""
    if not left or not right or len(left) != len(right):
        return SIGNATURE_BITS
    try:
        difference = int(left, 16) ^ int(right, 16)
    except ValueError:
        return SIGNATURE_BITS
    return int(difference.bit_count())


def is_duplicate(signature: str, known: list[dict], log) -> dict | None:
    """The closest previously-used clip within the threshold, or None.

    `known` is a list of rows carrying at least "signature"; whatever
    else they carry is passed straight back so the caller can log which
    job used it and when.
    """
    if not signature:
        return None

    threshold = int(SIGNATURE_BITS * DEDUPE_MAX_HAMMING_RATIO)
    best, best_distance = None, threshold + 1
    for row in known:
        distance = hamming_distance(signature, row.get("signature", ""))
        if distance <= threshold and distance < best_distance:
            best, best_distance = row, distance

    if best is not None:
        log(f"[dedupe] duplicate of a clip used {_ago(best.get('used_at'))} "
            f"({best_distance}/{SIGNATURE_BITS} bits differ) -- \"{(best.get('title') or '')[:44]}\"")
    return best


def _ago(used_at) -> str:
    import time
    if not used_at:
        return "previously"
    hours = (time.time() - float(used_at)) / 3600.0
    if hours < 48:
        return f"{hours:.0f}h ago"
    return f"{hours / 24:.0f}d ago"
