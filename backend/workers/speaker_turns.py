"""
workers/speaker_turns.py
----------------------------
Converts diarizer.py's raw per-utterance speaker segments into
SPEAKER TURNS -- merged, continuous stretches where one speaker holds
the floor -- and, for a given clip's [start, end] window, figures out
where each turn's "keep the real face" zone ends and its "cover with
B-roll" zone begins.

WHY MERGE INTO TURNS: pyannote's raw output can be choppy -- a single
person talking might get split into several adjacent segments with
tiny gaps (breaths, pauses) even though it's clearly one continuous
turn. Two segments of the SAME speaker within TURN_MERGE_GAP_SECONDS
of each other are treated as one turn, not a speaker change.

THE ACTUAL RULE THIS ENFORCES (per direct spec): within a clip, every
time the speaker changes, the FIRST sentence after that change shows
real footage; everything else in that speaker's turn is a B-roll
coverage zone, until the NEXT speaker change (or the clip ends).
"""

from config import TURN_MERGE_GAP_SECONDS


def merge_into_turns(diarization_segments: list[dict]) -> list[dict]:
    """Merges consecutive same-speaker segments into turns. Returns
    [{"start": float, "end": float, "speaker": str}, ...]."""
    if not diarization_segments:
        return []

    turns = [dict(diarization_segments[0])]
    for seg in diarization_segments[1:]:
        last = turns[-1]
        same_speaker = seg["speaker"] == last["speaker"]
        close_enough = seg["start"] - last["end"] <= TURN_MERGE_GAP_SECONDS
        if same_speaker and close_enough:
            last["end"] = max(last["end"], seg["end"])
        else:
            turns.append(dict(seg))

    return turns


def _speaker_at(turns: list[dict], time: float) -> str | None:
    """Which speaker's turn covers this timestamp, if any."""
    for turn in turns:
        if turn["start"] <= time < turn["end"]:
            return turn["speaker"]
    return None


def attach_speaker_labels_to_words(words: list[dict], turns: list[dict]) -> list[dict]:
    """
    Returns a NEW word list (same shape as transcriber.transcribe()'s
    output, plus a "speaker" key) -- used by niches whose scoring is
    diarization-aware (see workers/llm_segment_scorer.py), independent of
    whether B-roll's own face/broll zone logic (annotate_sentences_with_zones
    above) is running at all.

    A word with no diarization coverage at its start time (a gap between
    detected turns, or diarization unavailable) gets "speaker": None --
    callers already handle a missing/None speaker (see
    llm_segment_scorer._window_text's "UNKNOWN" tag), so this never raises.
    """
    return [{**w, "speaker": _speaker_at(turns, w["start"])} for w in words]


def annotate_sentences_with_zones(sentences: list[dict], turns: list[dict], log) -> list[dict]:
    """
    Returns a NEW list of sentence dicts (same shape as
    sentence_splitter.py's output, plus a "zone" key: "face" or
    "broll"). A sentence is "face" if it is the FIRST sentence spoken
    by a given speaker within their current turn (i.e. the previous
    sentence belonged to a different speaker, or this is the very
    first sentence in the clip) -- every other sentence is "broll".

    If diarization found no turns at all covering this clip's range
    (e.g. diarization failed or the clip has no detected speech
    turns), every sentence falls back to "face" -- the safe default
    is to show real footage, never to silently blank the video.
    """
    if not turns:
        log("[broll] no diarization turns available for this clip -- all sentences default to real footage")
        return [dict(s, zone="face") for s in sentences]

    annotated = []
    last_speaker = None
    for sentence in sentences:
        speaker = _speaker_at(turns, sentence["start"])
        if speaker is None:
            # No diarization coverage at this exact moment (a gap
            # between detected turns) -- treat conservatively as a
            # new "face" moment rather than guessing zone continuity.
            zone = "face"
            last_speaker = None
        elif speaker != last_speaker:
            zone = "face"
            last_speaker = speaker
        else:
            zone = "broll"

        annotated.append({**sentence, "zone": zone})

    face_count = sum(1 for s in annotated if s["zone"] == "face")
    log(f"[broll] {face_count}/{len(annotated)} sentence(s) marked as real-footage "
        f"(start of a speaker turn); the rest are B-roll coverage zones")
    return annotated