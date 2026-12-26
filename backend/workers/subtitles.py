"""
workers/subtitles.py
----------------------
Generates an .ass (Advanced SubStation Alpha) subtitle file for one clip.

WHY .ass AND NOT .srt: SRT only supports plain timed text with no real
styling/positioning. ASS supports font/size/color/outline/position
tags AND inline per-word color override tags (\\c&H..&...{\\r}), which
is what makes the emphasis-word coloring below possible at all -- SRT
has no equivalent.

CHUNKING: words are grouped into short ~4-word blocks, each with its
own precisely-timed event using the real whisper word timestamps --
this is what keeps burned-in captions tightly synced to speech.

EMPHASIS COLORING (NEW): one word per chunk -- wherever
caption_emphasis.py's alignment flagged it -- renders in
CAPTION_HIGHLIGHT_COLOR instead of the style's default white. This is
NOT animated (no scaling, no per-word timing/pop-in) -- every word in
a chunk still appears and disappears together, only the COLOR differs
per word. If emphasis generation fails for any reason, every chunk
just renders in the default color -- rendering never depends on
emphasis succeeding.

FONT (NEW): previously hardcoded to "Arial" in the ASS header. Now
resolved via font_utils.py -- a custom caption font can be dropped at
backend/branding/caption_font.ttf and will be used automatically
(same optional-file pattern as LOGO_PATH); otherwise falls back to a
bundled Windows font. The font's ACTUAL family name (read from the
file itself, not guessed) is what goes in the .ass Style's Fontname
field, and the renderer must pass fontsdir pointing at the folder
containing it (see movie_renderer.py) or libass won't find it.

PROFANITY CENSORING: unchanged in spirit, applied per-word now (word
text is built individually to allow the emphasis color wrapping), via
the same shared workers/profanity_filter.py used by title_agent.py.
"""

from pathlib import Path

from config import CAPTION_FONT_CANDIDATES, CAPTION_FONT_SIZE, CAPTION_HIGHLIGHT_COLOR, ENABLE_CAPTION_EMPHASIS
from workers.profanity_filter import censor_word
from workers import font_utils, caption_emphasis

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{fontname},{fontsize},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,2,5,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _fmt_ts(seconds: float) -> str:
    """ASS timestamps are H:MM:SS.CS (centiseconds, not milliseconds)."""
    if seconds < 0:
        seconds = 0
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _rgb_to_ass_color(rgb: tuple[int, int, int]) -> str:
    """ASS/libass colors are &H00BBGGRR& -- reversed byte order from
    normal RGB, with a leading alpha byte (00 = fully opaque)."""
    r, g, b = rgb
    return f"&H00{b:02X}{g:02X}{r:02X}&"


def _chunk_indices(count: int, chunk_size: int = 4) -> list[list[int]]:
    """Returns chunks of INDICES (not words) so emphasis flags, which
    are aligned to the full word list, can be looked up per-chunk."""
    return [list(range(i, min(i + chunk_size, count))) for i in range(0, count, chunk_size)]


def generate_ass(words: list[dict], clip_start: float, clip_end: float,
                  output_path: Path, width: int, height: int, log,
                  margin_v_override: int | None = None) -> Path:
    """
    `words` should already be filtered to this clip's [clip_start, clip_end]
    range and have absolute timestamps (relative to the source video).
    We re-base them to clip-relative time here, since the rendered clip
    itself starts at 0.

    `log` is now REQUIRED (previously optional/absent) -- emphasis-word
    generation needs it to report Ollama failures, same as every other
    LLM-calling worker in this project.

    `margin_v_override`: normally margin_v is computed as a percentage
    of the full canvas height (works for the vertical/face-tracked
    mode, where captions overlay the video itself). Movie mode instead
    has a fixed-size bottom black bar and wants captions centered
    inside THAT bar specifically -- passing an explicit override
    handles that case without changing the default behavior anyone
    else relies on.
    """
    relevant = [w for w in words if w["start"] >= clip_start and w["end"] <= clip_end]

    job_dir = output_path.parent
    font_filename = font_utils.ensure_font_in_job_dir(CAPTION_FONT_CANDIDATES, job_dir, "caption_font.ttf")
    font_family = font_utils.get_font_family_name(job_dir / font_filename)
    log(f"[captions] using font: {font_family} ({font_filename})")

    highlight_color = _rgb_to_ass_color(CAPTION_HIGHLIGHT_COLOR)

    if ENABLE_CAPTION_EMPHASIS:
        emphasis_flags = caption_emphasis.choose_emphasis_words(relevant, log)
    else:
        emphasis_flags = [False] * len(relevant)

    margin_v = margin_v_override if margin_v_override is not None else int(height * 0.15)

    lines = [ASS_HEADER.format(
        width=width, height=height, margin_v=margin_v,
        fontname=font_family, fontsize=CAPTION_FONT_SIZE,
    )]

    for chunk in _chunk_indices(len(relevant)):
        if not chunk:
            continue
        chunk_words = [relevant[i] for i in chunk]
        start = chunk_words[0]["start"] - clip_start
        end = chunk_words[-1]["end"] - clip_start

        parts = []
        for i in chunk:
            word_text = censor_word(relevant[i]["word"])
            if not word_text:
                continue
            if emphasis_flags[i]:
                parts.append(f"{{\\c{highlight_color}}}{word_text}{{\\r}}")
            else:
                parts.append(word_text)

        text = " ".join(parts).strip()
        if not text:
            continue

        lines.append(
            f"Dialogue: 0,{_fmt_ts(start)},{_fmt_ts(end)},Default,,0,0,0,,{text}\n"
        )

    output_path.write_text("".join(lines), encoding="utf-8")
    return output_path