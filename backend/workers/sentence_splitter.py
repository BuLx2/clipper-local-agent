"""
workers/sentence_splitter.py
-------------------------------
Groups faster-whisper's flat word list into SENTENCES, for stages that
need real semantic units rather than the ~4-word display chunks
subtitles.py uses.

WHY NOT REUSE subtitles.py's _chunk_indices: those chunks exist for
on-screen readability and are cut every 4 words regardless of meaning.
"raining cats and" is a valid caption chunk and a meaningless input to
an LLM asked "what is this sentence about." B-roll decisions need the
whole thought.

SPLIT STRATEGY: primarily on sentence-ending punctuation in whisper's
own output, with a pause-duration fallback -- a gap of
SENTENCE_PAUSE_GAP seconds between two words is treated as a boundary
even without punctuation.

PER-WORD TIMESTAMPS (this revision): each sentence now carries its own
`words` list (the actual whisper word dicts it's built from), not just
start/end/word_indices. This is what lets broll_agent.py's
_anchor_to_matched_word() look up a matched word's EXACT real
timestamp instead of estimating one proportionally by word position --
proportional estimation assumes even pacing across a sentence, which
speech never actually has (a pause before a key word, or a fast
rushed phrase, throws the estimate off). Real timestamps have no such
assumption.
"""

from config import SENTENCE_PAUSE_GAP

_SENTENCE_ENDINGS = (".", "!", "?")


def split_into_sentences(words: list[dict]) -> list[dict]:
    """
    Returns [{"text": str, "start": float, "end": float,
              "word_indices": [int, ...], "words": [dict, ...]}, ...]
    in chronological order. `words` is the actual whisper word dicts
    for this sentence, in order -- each has its own real "start"/"end".
    `word_indices` refers to positions in the original `words` list
    passed in, kept for callers that need to map back to it.
    """
    if not words:
        return []

    sentences = []
    current_indices = [0]

    for i in range(1, len(words)):
        prev_word = words[i - 1]
        this_word = words[i]

        prev_text = prev_word["word"].strip()
        ends_with_punctuation = prev_text.endswith(_SENTENCE_ENDINGS)
        gap = this_word["start"] - prev_word["end"]

        if ends_with_punctuation or gap >= SENTENCE_PAUSE_GAP:
            sentences.append(_build_sentence(words, current_indices))
            current_indices = []

        current_indices.append(i)

    if current_indices:
        sentences.append(_build_sentence(words, current_indices))

    return [s for s in sentences if s["text"]]


def _build_sentence(words: list[dict], indices: list[int]) -> dict:
    return {
        "text": " ".join(words[i]["word"] for i in indices).strip(),
        "start": words[indices[0]]["start"],
        "end": words[indices[-1]]["end"],
        "word_indices": list(indices),
        "words": [words[i] for i in indices],
    }