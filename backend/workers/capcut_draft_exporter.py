"""
workers/capcut_draft_exporter.py
---------------------------------
Generates a 100% native CapCut Desktop project folder inside:
  %LOCALAPPDATA%/CapCut/User Data/Projects/com.lveditor.draft/

Applies all "Part 1 (100% Automatable)" CapCut Soul rules extracted from
Bilal's real viral Ranking Short drafts (1018, 1004, 0929):
  1. Top Black Header Bar (`black.jpg` at pos=(0.00, 1.23)) + 4-Part Colored Title:
     - Framing words ("Ranking" / "Moments"): Black fill [0,0,0] + White stroke [1,1,1], size 17
     - Topic Word 1: Crimson fill [0.635, 0, 0.20] + Black stroke [0,0,0], size 19
     - Topic Word 2: Blue fill [0, 0.557, 1.0] + Black stroke [0,0,0], size 19
  2. Rank Numbers (5. down to 1.):
     - 5. & 4.: Blue fill [0, 0.557, 1.0] + White stroke [1,1,1]
     - 3.: White fill [1,1,1] + Bronze stroke [0.655, 0.255, 0]
     - 2.: White fill [1,1,1] + Silver stroke [0.502, 0.502, 0.502]
     - 1.: White fill [1,1,1] + Gold stroke [0.773, 0.498, 0]
  3. Progressive `Lvl 1`..`Lvl 5` Reveal + 100% -> 50% Opacity Dimming:
     - Each label appears when its clip starts at `global_alpha = 1.0` (x = -0.54)
     - Drops to `global_alpha = 0.5017` (x = -0.62) once that clip finishes
  4. Opening Hook Sound:
     - `Discord_Join.mp3` at 0.00s, trimmed to `src_start = 1.50s` (dur 1.03s, vol 1.49)
  5. Background Music (`QKThr.mp3`) + Cutoff at Rank #1:
     - `QKThr.mp3` trimmed to `src_start = 0.87s` (vol 0.68), playing from 0.00s
       and cutting off automatically at the exact timestamp Rank #1 starts
  6. Natural Clip Pacing (No 15s Squeeze, #1 Longest):
     - Keeps natural clip durations (3.8s-6.5s for #5-#2, up to 8.5s for #1)
       centred on each clip's audio peak
  7. Mid-Video Pattern Interrupt at Rank #2 (Optional):
     - 3-part flash text (0.43s each at pos=(0.00, -0.57), teal #1ebfb5 + black stroke)
     - Optional ElevenLabs/custom voice MP3 at Rank #2 start (vol 3.04)
     - Ducks Rank #2 clip volume to 0.54
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from config import BASE_DIR
from workers import audio_energy

SFX_DIR = BASE_DIR / "backend" / "sfx"
BLACK_JPG_PATH = SFX_DIR / "black.jpg"
QKTHR_PATH = SFX_DIR / "QKThr.mp3"
DISCORD_JOIN_PATH = SFX_DIR / "Discord_Join.mp3"
DEFAULT_HOOK_VOICE_PATH = Path(
    r"D:/Downloads/ElevenLabs_2026-10-04T00_58_30_Liam - Energetic, Social Media Creator_pre_sp100_s75_sb50_se50_b_m2.mp3"
)


def _new_id() -> str:
    return str(uuid.uuid4()).upper()


def _capcut_drafts_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app_data) / "CapCut" / "User Data" / "Projects" / "com.lveditor.draft"


def _probe_media(path: Path) -> dict:
    """Return duration (seconds), width, height, has_audio via ffprobe."""
    info = {"duration": 5.0, "width": 1080, "height": 1920, "has_audio": True}
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            timeout=20,
        )
        data = json.loads(result.stdout.decode("utf-8", errors="replace") or "{}")
        fmt_dur = float(data.get("format", {}).get("duration", 0) or 0)
        if fmt_dur > 0:
            info["duration"] = fmt_dur
        streams = data.get("streams", [])
        has_aud = False
        for s in streams:
            if s.get("codec_type") == "video":
                w = int(s.get("width", 0) or 0)
                h = int(s.get("height", 0) or 0)
                if w > 0 and h > 0:
                    info["width"] = w
                    info["height"] = h
                if info["duration"] <= 0:
                    sd = float(s.get("duration", 0) or 0)
                    if sd > 0:
                        info["duration"] = sd
            elif s.get("codec_type") == "audio":
                has_aud = True
        info["has_audio"] = has_aud
    except Exception:
        pass
    return info


def parse_four_part_banner(banner: str) -> tuple[str, str, str, str]:
    """Split a banner string into CapCut's 4 title slots:
    (framing_left, topic_red, topic_blue, framing_right)
    Example:
      'Ranking Mario Kart Moments' -> ('Ranking', 'Mario', 'Kart', 'Moments')
      'Water Slides Moments'       -> ('Ranking', 'Water', 'Slides', 'Moments')
      'Water Slides'               -> ('Ranking', 'Water', 'Slides', 'Moments')
      'Volcano'                    -> ('Ranking', 'Volcano', 'Drop', 'Moments')
    """
    words = [w for w in (banner or "").strip().split() if w]
    if not words:
        return ("Ranking", "Best", "Viral", "Moments")

    # Strip leading "Ranking" and trailing "Moments" to isolate topic words
    core = list(words)
    framing_left = "Ranking"
    framing_right = "Moments"

    if len(core) >= 2 and core[0].lower() == "ranking":
        framing_left = core.pop(0)
    if len(core) >= 2 and core[-1].lower() in ("moments", "moment", "clips", "shorts"):
        framing_right = core.pop(-1)

    if len(core) == 0:
        return (framing_left, "Top", "Viral", framing_right)
    if len(core) == 1:
        return (framing_left, core[0], "Clips", framing_right)
    if len(core) == 2:
        return (framing_left, core[0], core[1], framing_right)

    # 3+ topic words: split across red and blue
    mid = max(1, len(core) // 2)
    return (
        framing_left,
        " ".join(core[:mid]),
        " ".join(core[mid:]),
        framing_right,
    )


def compute_natural_clip_window(
    clip_path: Path,
    total_duration: float,
    is_rank_one: bool,
    natural_pacing: bool = True,
) -> tuple[float, float]:
    """Return (start_sec, duration_sec) for a clip using natural CapCut pacing.
    - Clips #5-#2 target up to 5.8s (or their full duration if shorter).
    - Clip #1 (the climax) targets up to 8.5s so #1 is always the longest clip.
    - Centres the window around the clip's audio transient peak (70% ratio).
    """
    if not natural_pacing:
        target = min(total_duration, 3.8)
        return 0.0, max(1.5, target)

    max_len = 8.5 if is_rank_one else 5.8
    if total_duration <= max_len:
        return 0.0, max(1.0, total_duration)

    try:
        peak = audio_energy.find_transient_peak(clip_path, 0.0, total_duration, lambda m: None)
    except Exception:
        peak = None

    if peak is None:
        return 0.0, max_len

    start = peak - (max_len * 0.68)
    start = max(0.0, min(start, total_duration - max_len))
    return round(start, 2), round(max_len, 2)


def _find_template_draft_dir(drafts_root: Path) -> Path | None:
    """Locate draft 1018 or 1004 to clone auxiliary CapCut metadata files."""
    for candidate in ("1018", "1004", "0929 (1)", "0929"):
        p = drafts_root / candidate
        if (p / "draft_content.json").exists():
            return p
    # Fallback: any draft with draft_content.json
    if drafts_root.exists():
        for child in sorted(drafts_root.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if child.is_dir() and (child / "draft_content.json").exists():
                return child
    return None


def _update_text_material(mat: dict, new_text: str, alpha: float = 1.0) -> dict:
    m = copy.deepcopy(mat)
    m["id"] = _new_id()
    m["global_alpha"] = float(alpha)
    try:
        cj = json.loads(m.get("content", "{}"))
        cj["text"] = new_text
        for st in cj.get("styles", []):
            st["range"] = [0, len(new_text)]
        m["content"] = json.dumps(cj, ensure_ascii=False)
    except Exception:
        m["content"] = new_text
    return m


def _make_flash_text_material(base_text_mat: dict, text_str: str, font_path: str) -> dict:
    """Create the teal #1ebfb5 stroked flash caption material matching draft 1004 Track 1."""
    m = copy.deepcopy(base_text_mat)
    m["id"] = _new_id()
    m["global_alpha"] = 1.0
    m["font_size"] = 21.0
    m["text_color"] = "#1ebfb5"
    m["border_color"] = "#000000"
    m["border_width"] = 0.09905723482370377
    m["has_shadow"] = True
    m["shadow_color"] = "#000000"
    m["shadow_alpha"] = 0.9
    m["shadow_distance"] = 5.0
    m["shadow_angle"] = -45.0
    content_obj = {
        "text": text_str,
        "styles": [
            {
                "fill": {
                    "content": {
                        "render_type": "solid",
                        "solid": {"color": [0.11764705926179886, 0.7490196228027344, 0.7098039388656616]},
                    }
                },
                "font": {"path": font_path, "id": ""},
                "strokes": [
                    {
                        "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
                        "width": 0.09905723482370377,
                        "mode": 0,
                    }
                ],
                "size": 21,
                "useLetterColor": True,
                "shadows": [
                    {
                        "thickness_projection_angle": -45,
                        "thickness_projection_enable": False,
                        "diffuse": 0.025,
                        "alpha": 0.9,
                        "distance": 5.0,
                        "content": {"render_type": "solid", "solid": {"color": [0, 0, 0]}},
                        "angle": -45,
                        "thickness_projection_distance": 0,
                    }
                ],
                "range": [0, len(text_str)],
            }
        ],
    }
    m["content"] = json.dumps(content_obj, ensure_ascii=False)
    return m


def export_capcut_draft(
    banner: str,
    clip_paths: list[str],
    labels: list[str] | None = None,
    clip_sfx: list[str | None] | None = None,
    hook_text: str = "",
    hook_voice_path: str | None = None,
    use_discord_join: bool = True,
    use_qkthr_bgm: bool = True,
    natural_pacing: bool = True,
) -> dict:
    """Create a complete CapCut draft folder and register it in CapCut's root_meta_info.json."""
    if not clip_paths:
        raise ValueError("Pick at least 1 clip to export a CapCut draft.")

    missing = [p for p in clip_paths if not Path(p).exists()]
    if missing:
        raise ValueError(f"Clip file(s) not found: {', '.join(missing)}")

    drafts_root = _capcut_drafts_root()
    if not drafts_root.exists():
        raise RuntimeError(f"CapCut drafts folder not found at {drafts_root}")

    template_dir = _find_template_draft_dir(drafts_root)
    if not template_dir:
        raise RuntimeError("Could not find an existing CapCut draft (e.g. 1018) to use as schema template.")

    with open(template_dir / "draft_content.json", "r", encoding="utf-8") as f:
        tpl = json.load(f)

    # Index template materials by id
    tpl_mats_by_id = {}
    for k, arr in tpl.get("materials", {}).items():
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, dict) and "id" in item:
                    tpl_mats_by_id[item["id"]] = item

    # Extract template archetypes from 1018
    tpl_video_mat = copy.deepcopy(tpl["materials"]["videos"][0])
    tpl_black_mat = next(
        (copy.deepcopy(v) for v in tpl["materials"]["videos"] if "black.jpg" in v.get("path", "")),
        copy.deepcopy(tpl["materials"]["videos"][-1]),
    )
    tpl_audio_mat = copy.deepcopy(tpl["materials"]["audios"][0])
    tpl_video_seg = copy.deepcopy(tpl["tracks"][0]["segments"][0])
    tpl_black_seg = copy.deepcopy(tpl["tracks"][1]["segments"][0])
    tpl_audio_seg = copy.deepcopy(tpl["tracks"][16]["segments"][0])

    # Extract the specific text material archetypes from 1018 tracks 2..15
    # Track 2: Moments, Track 3: Mario (Red), Track 4: Kart (Blue), Track 5: Ranking
    # Track 6: 5., Track 7: Lvl 1, Track 8: 4., Track 9: Lvl 2, Track 10: 3., Track 11: Lvl 3,
    # Track 12: 2., Track 13: Lvl 4, Track 14: 1., Track 15: Lvl 5
    def _track_mat_and_seg(track_idx: int, seg_idx: int = 0):
        tr = tpl["tracks"][track_idx]
        seg = copy.deepcopy(tr["segments"][min(seg_idx, len(tr["segments"]) - 1)])
        mat = copy.deepcopy(tpl_mats_by_id[seg["material_id"]])
        return mat, seg

    mat_moments, seg_moments = _track_mat_and_seg(2)
    mat_red, seg_red = _track_mat_and_seg(3)
    mat_blue, seg_blue = _track_mat_and_seg(4)
    mat_ranking, seg_ranking = _track_mat_and_seg(5)

    rank_num_archetypes = {
        5: _track_mat_and_seg(6),
        4: _track_mat_and_seg(8),
        3: _track_mat_and_seg(10),
        2: _track_mat_and_seg(12),
        1: _track_mat_and_seg(14),
    }
    lvl_archetypes = {
        5: (_track_mat_and_seg(7, 0), _track_mat_and_seg(7, 1)),
        4: (_track_mat_and_seg(9, 0), _track_mat_and_seg(9, 1)),
        3: (_track_mat_and_seg(11, 0), _track_mat_and_seg(11, 1)),
        2: (_track_mat_and_seg(13, 0), _track_mat_and_seg(13, 1)),
        1: (_track_mat_and_seg(15, 0), _track_mat_and_seg(15, 0)),
    }

    font_path = mat_moments.get(
        "font_path",
        "C:/Users/bilal/AppData/Local/CapCut/Apps/9.5.0.4050/Resources/Font/SystemFont/en.ttf",
    )

    # Prepare fresh materials and tracks
    new_videos = []
    new_audios = []
    new_texts = []
    new_animations = []
    new_speeds = []
    new_canvases = []
    new_sound_mappings = []
    new_vocal_separations = []

    def _clone_extra_refs(seg_template: dict) -> list[str]:
        refs = []
        for old_ref in seg_template.get("extra_material_refs", []):
            old_obj = tpl_mats_by_id.get(old_ref)
            if not old_obj:
                continue
            cloned = copy.deepcopy(old_obj)
            cloned["id"] = _new_id()
            refs.append(cloned["id"])
            # Place into matching material list
            for list_name, target_list in [
                ("material_animations", new_animations),
                ("speeds", new_speeds),
                ("canvases", new_canvases),
                ("sound_channel_mappings", new_sound_mappings),
                ("vocal_separations", new_vocal_separations),
            ]:
                if any(x.get("id") == old_ref for x in tpl["materials"].get(list_name, [])):
                    target_list.append(cloned)
                    break
        return refs

    # 1. Build Video Track (Track 0) with natural pacing
    count = len(clip_paths)
    ranks = list(range(count, 0, -1))
    labels = list(labels or [])
    clip_sfx = list(clip_sfx or [])

    video_segments = []
    clip_timings = []  # [(rank, start_us, dur_us, end_us, label_text, sfx_path)]
    cursor_us = 0

    for idx, (rank, raw_path) in enumerate(zip(ranks, clip_paths)):
        p = Path(raw_path)
        meta = _probe_media(p)
        total_sec = meta["duration"]
        is_rank_one = rank == 1
        start_sec, dur_sec = compute_natural_clip_window(
            p, total_sec, is_rank_one=is_rank_one, natural_pacing=natural_pacing
        )

        start_src_us = int(round(start_sec * 1_000_000))
        dur_us = int(round(dur_sec * 1_000_000))
        total_us = max(start_src_us + dur_us, int(round(total_sec * 1_000_000)))

        vmat = copy.deepcopy(tpl_video_mat)
        vmat["id"] = _new_id()
        vmat["path"] = str(p).replace("\\", "/")
        vmat["material_name"] = p.name
        vmat["duration"] = total_us
        vmat["width"] = meta["width"]
        vmat["height"] = meta["height"]
        vmat["has_audio"] = meta["has_audio"]
        new_videos.append(vmat)

        vseg = copy.deepcopy(tpl_video_seg)
        vseg["id"] = _new_id()
        vseg["material_id"] = vmat["id"]
        vseg["source_timerange"] = {"start": start_src_us, "duration": dur_us}
        vseg["target_timerange"] = {"start": cursor_us, "duration": dur_us}
        vseg["extra_material_refs"] = _clone_extra_refs(tpl_video_seg)
        vseg["clip"]["scale"] = {"x": 1.0, "y": 1.0}
        vseg["clip"]["transform"] = {"x": 0.0, "y": 0.0}

        # Duck Rank #2 video audio to 0.54 if mid-video hook is active
        has_hook_on_this = (rank == 2) and bool(hook_text.strip() or hook_voice_path)
        vseg["volume"] = 0.54 if has_hook_on_this else 1.0
        vseg["last_nonzero_volume"] = vseg["volume"]
        video_segments.append(vseg)

        default_lvl = f"Lvl {idx + 1}"
        lbl = (labels[idx].strip() if idx < len(labels) and labels[idx] else "") or default_lvl
        sfx_p = clip_sfx[idx] if idx < len(clip_sfx) else None

        clip_timings.append(
            {
                "index": idx,
                "rank": rank,
                "start_us": cursor_us,
                "dur_us": dur_us,
                "end_us": cursor_us + dur_us,
                "label": lbl,
                "sfx_path": sfx_p,
            }
        )
        cursor_us += dur_us

    total_duration_us = cursor_us
    rank1_start_us = clip_timings[-1]["start_us"] if clip_timings else total_duration_us

    tracks = [{"id": _new_id(), "type": "video", "segments": video_segments, "attribute": 0, "flag": 0, "is_default_name": True, "name": ""}]

    # 2. Top Black Header Bar Track (`black.jpg` at pos=(0.00, 1.23))
    if BLACK_JPG_PATH.exists():
        bmat = copy.deepcopy(tpl_black_mat)
        bmat["id"] = _new_id()
        bmat["path"] = str(BLACK_JPG_PATH).replace("\\", "/")
        bmat["material_name"] = "black.jpg"
        new_videos.append(bmat)

        bseg = copy.deepcopy(tpl_black_seg)
        bseg["id"] = _new_id()
        bseg["material_id"] = bmat["id"]
        bseg["source_timerange"] = {"start": 0, "duration": total_duration_us}
        bseg["target_timerange"] = {"start": 0, "duration": total_duration_us}
        bseg["extra_material_refs"] = _clone_extra_refs(tpl_black_seg)
        tracks.append({"id": _new_id(), "type": "video", "segments": [bseg], "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # 3. 4-Part Colored Banner Title Tracks
    framing_left, topic_red, topic_blue, framing_right = parse_four_part_banner(banner)
    for word_text, (base_mat, base_seg) in [
        (framing_right, (mat_moments, seg_moments)),
        (topic_red, (mat_red, seg_red)),
        (topic_blue, (mat_blue, seg_blue)),
        (framing_left, (mat_ranking, seg_ranking)),
    ]:
        tmat = _update_text_material(base_mat, word_text, alpha=1.0)
        new_texts.append(tmat)
        tseg = copy.deepcopy(base_seg)
        tseg["id"] = _new_id()
        tseg["material_id"] = tmat["id"]
        tseg["target_timerange"] = {"start": 0, "duration": total_duration_us}
        tseg["extra_material_refs"] = _clone_extra_refs(base_seg)
        tracks.append({"id": _new_id(), "type": "text", "segments": [tseg], "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # 4. Rank Numbers (5. down to 1.) & Progressive `Lvl 1`..`Lvl 5` (100% -> 50% Opacity)
    for ct in clip_timings:
        rk = ct["rank"]
        archetype_key = rk if rk in rank_num_archetypes else (5 if rk > 3 else 1)
        num_mat_base, num_seg_base = rank_num_archetypes[archetype_key]
        (lvl_active_mat_base, lvl_active_seg_base), (lvl_dim_mat_base, lvl_dim_seg_base) = lvl_archetypes[archetype_key]

        # Number track (e.g. "5.") on screen from 0 -> total_duration_us
        nmat = _update_text_material(num_mat_base, f"{rk}.", alpha=1.0)
        new_texts.append(nmat)
        nseg = copy.deepcopy(num_seg_base)
        nseg["id"] = _new_id()
        nseg["material_id"] = nmat["id"]
        nseg["target_timerange"] = {"start": 0, "duration": total_duration_us}
        nseg["extra_material_refs"] = _clone_extra_refs(num_seg_base)
        tracks.append({"id": _new_id(), "type": "text", "segments": [nseg], "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

        # Progressive Label track (e.g. "Lvl 1"):
        # Segment 0: active during this clip at 100% opacity (global_alpha=1.0)
        # Segment 1: dimmed for the remainder of the video at 50% opacity (global_alpha=0.5017)
        lvl_segs = []
        act_mat = _update_text_material(lvl_active_mat_base, ct["label"], alpha=1.0)
        new_texts.append(act_mat)
        act_seg = copy.deepcopy(lvl_active_seg_base)
        act_seg["id"] = _new_id()
        act_seg["material_id"] = act_mat["id"]
        act_seg["target_timerange"] = {"start": ct["start_us"], "duration": ct["dur_us"]}
        act_seg["extra_material_refs"] = _clone_extra_refs(lvl_active_seg_base)
        lvl_segs.append(act_seg)

        rem_us = total_duration_us - ct["end_us"]
        if rem_us > 50_000 and rk != 1:
            dim_mat = _update_text_material(lvl_dim_mat_base, ct["label"], alpha=0.5016835016835017)
            new_texts.append(dim_mat)
            dim_seg = copy.deepcopy(lvl_dim_seg_base)
            dim_seg["id"] = _new_id()
            dim_seg["material_id"] = dim_mat["id"]
            dim_seg["target_timerange"] = {"start": ct["end_us"], "duration": rem_us}
            dim_seg["extra_material_refs"] = _clone_extra_refs(lvl_dim_seg_base)
            lvl_segs.append(dim_seg)

        tracks.append({"id": _new_id(), "type": "text", "segments": lvl_segs, "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # 5. Optional Mid-Video Flash Text Track at Rank #2 (3 x 0.43s chunks at pos=(0.00, -0.57))
    rank2_timing = next((c for c in clip_timings if c["rank"] == 2), None)
    if hook_text.strip() and rank2_timing:
        chunks = [c.strip() for c in re.split(r"\||/", hook_text) if c.strip()]
        if len(chunks) == 1:
            words = chunks[0].split()
            if len(words) >= 3:
                step = max(1, len(words) // 3)
                chunks = [" ".join(words[:step]), " ".join(words[step : step * 2]), " ".join(words[step * 2 :])]
        flash_segs = []
        flash_cursor = rank2_timing["start_us"]
        chunk_dur_us = 433_333  # 0.43s matching draft 1004
        for ch in chunks:
            fmat = _make_flash_text_material(mat_moments, ch, font_path)
            new_texts.append(fmat)
            fseg = copy.deepcopy(seg_moments)
            fseg["id"] = _new_id()
            fseg["material_id"] = fmat["id"]
            fseg["target_timerange"] = {"start": flash_cursor, "duration": chunk_dur_us}
            fseg["clip"]["transform"] = {"x": 0.0, "y": -0.5685}
            fseg["extra_material_refs"] = _clone_extra_refs(seg_moments)
            flash_segs.append(fseg)
            flash_cursor += chunk_dur_us
        tracks.append({"id": _new_id(), "type": "text", "segments": flash_segs, "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # Helper to add an audio track segment
    def _make_audio_mat_and_seg(
        audio_path: Path,
        target_start_us: int,
        target_dur_us: int,
        src_start_us: int = 0,
        volume: float = 1.0,
    ):
        meta = _probe_media(audio_path)
        total_aud_us = max(src_start_us + target_dur_us, int(round(meta["duration"] * 1_000_000)))
        amat = copy.deepcopy(tpl_audio_mat)
        amat["id"] = _new_id()
        amat["path"] = str(audio_path).replace("\\", "/")
        amat["name"] = audio_path.name
        amat["duration"] = total_aud_us
        amat["music_id"] = _new_id()
        new_audios.append(amat)

        aseg = copy.deepcopy(tpl_audio_seg)
        aseg["id"] = _new_id()
        aseg["material_id"] = amat["id"]
        aseg["source_timerange"] = {"start": src_start_us, "duration": target_dur_us}
        aseg["target_timerange"] = {"start": target_start_us, "duration": target_dur_us}
        aseg["volume"] = float(volume)
        aseg["last_nonzero_volume"] = float(volume)
        aseg["extra_material_refs"] = _clone_extra_refs(tpl_audio_seg)
        return aseg

    # 6. Background Music Track (`QKThr.mp3`, src_start=0.87s, cuts off right when #1 starts!)
    if use_qkthr_bgm and QKTHR_PATH.exists() and rank1_start_us > 0:
        bgm_seg = _make_audio_mat_and_seg(
            QKTHR_PATH,
            target_start_us=0,
            target_dur_us=rank1_start_us,
            src_start_us=870_000,  # 0.87s offset
            volume=0.68,
        )
        tracks.append({"id": _new_id(), "type": "audio", "segments": [bgm_seg], "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # 7. SFX Track: `Discord_Join.mp3` at 0:00 (src_start=1.50s) + Per-Clip SFX + Rank #2 Voice Hook
    sfx_segments = []
    if use_discord_join and DISCORD_JOIN_PATH.exists():
        dj_seg = _make_audio_mat_and_seg(
            DISCORD_JOIN_PATH,
            target_start_us=0,
            target_dur_us=1_033_333,  # 1.03s
            src_start_us=1_500_000,   # 1.50s offset
            volume=1.49,
        )
        sfx_segments.append(dj_seg)

    if sfx_segments:
        tracks.append({"id": _new_id(), "type": "audio", "segments": sfx_segments, "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # Per-clip user-selected SFX + Rank #2 Voice Hook on dedicated audio tracks so nothing collides
    clip_sfx_segs = []
    for ct in clip_timings:
        sp = ct["sfx_path"]
        if sp and Path(sp).exists():
            p_sfx = Path(sp)
            s_meta = _probe_media(p_sfx)
            s_dur_us = min(ct["dur_us"], int(round(s_meta["duration"] * 1_000_000)))
            offset_in_clip = int(ct["dur_us"] * 0.35)
            s_seg = _make_audio_mat_and_seg(
                p_sfx,
                target_start_us=ct["start_us"] + offset_in_clip,
                target_dur_us=max(200_000, s_dur_us),
                src_start_us=0,
                volume=1.0,
            )
            clip_sfx_segs.append(s_seg)
    if clip_sfx_segs:
        tracks.append({"id": _new_id(), "type": "audio", "segments": clip_sfx_segs, "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # Rank #2 Voice Hook track
    voice_candidate = Path(hook_voice_path) if hook_voice_path else (DEFAULT_HOOK_VOICE_PATH if hook_text.strip() else None)
    if voice_candidate and voice_candidate.exists() and rank2_timing:
        v_meta = _probe_media(voice_candidate)
        v_dur_us = max(300_000, int(round((v_meta["duration"] - 0.10) * 1_000_000)))
        v_seg = _make_audio_mat_and_seg(
            voice_candidate,
            target_start_us=rank2_timing["start_us"],
            target_dur_us=min(v_dur_us, rank2_timing["dur_us"]),
            src_start_us=100_000,  # 0.10s offset matching draft 1004
            volume=3.04,
        )
        tracks.append({"id": _new_id(), "type": "audio", "segments": [v_seg], "attribute": 0, "flag": 0, "is_default_name": True, "name": ""})

    # Assemble final draft_content.json
    draft_json = copy.deepcopy(tpl)
    draft_id = _new_id()
    draft_json["id"] = draft_id
    draft_json["duration"] = total_duration_us
    draft_json["tracks"] = tracks
    draft_json["materials"]["videos"] = new_videos
    draft_json["materials"]["audios"] = new_audios
    draft_json["materials"]["texts"] = new_texts
    draft_json["materials"]["material_animations"] = new_animations
    draft_json["materials"]["speeds"] = new_speeds
    draft_json["materials"]["canvases"] = new_canvases
    draft_json["materials"]["sound_channel_mappings"] = new_sound_mappings
    draft_json["materials"]["vocal_separations"] = new_vocal_separations

    # Create the new CapCut project folder name (e.g. "AQ_1026_Mario_Kart")
    date_tag = datetime.datetime.now().strftime("%m%d")
    slug = re.sub(r"[^A-Za-z0-9]+", "_", f"{topic_red}_{topic_blue}").strip("_")[:22] or "Ranking"
    base_name = f"AQ_{date_tag}_{slug}"
    draft_name = base_name
    counter = 1
    while (drafts_root / draft_name).exists():
        counter += 1
        draft_name = f"{base_name}_{counter}"

    target_dir = drafts_root / draft_name
    shutil.copytree(template_dir, target_dir)

    # Write draft_content.json and draft_content.json.bak
    content_str = json.dumps(draft_json, ensure_ascii=False)
    (target_dir / "draft_content.json").write_text(content_str, encoding="utf-8")
    (target_dir / "draft_content.json.bak").write_text(content_str, encoding="utf-8")

    # Update draft_meta_info.json and root_meta_info.json so CapCut shows it at the top
    now_us = int(time.time() * 1_000_000)
    fold_path_fwd = str(target_dir).replace("\\", "/")
    root_path_fwd = str(drafts_root).replace("\\", "/")

    meta_path = target_dir / "draft_meta_info.json"
    if meta_path.exists():
        try:
            dmeta = json.loads(meta_path.read_text(encoding="utf-8"))
            dmeta["draft_id"] = draft_id
            dmeta["draft_name"] = draft_name
            dmeta["draft_fold_path"] = fold_path_fwd
            dmeta["draft_root_path"] = root_path_fwd
            dmeta["tm_draft_create"] = now_us
            dmeta["tm_draft_modified"] = now_us
            dmeta["tm_duration"] = total_duration_us
            meta_path.write_text(json.dumps(dmeta, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    root_meta_path = drafts_root / "root_meta_info.json"
    if root_meta_path.exists():
        try:
            rmeta = json.loads(root_meta_path.read_text(encoding="utf-8"))
            stores = rmeta.get("all_draft_store", [])
            entry = copy.deepcopy(stores[0]) if stores else {}
            entry.update(
                {
                    "draft_id": draft_id,
                    "draft_name": draft_name,
                    "draft_fold_path": fold_path_fwd,
                    "draft_root_path": root_path_fwd,
                    "draft_cover": f"{fold_path_fwd}\\draft_cover.jpg",
                    "draft_json_file": f"{fold_path_fwd}\\draft_content.json",
                    "tm_draft_create": now_us,
                    "tm_draft_modified": now_us,
                    "tm_draft_removed": 0,
                    "tm_duration": total_duration_us,
                }
            )
            stores.insert(0, entry)
            rmeta["all_draft_store"] = stores
            root_meta_path.write_text(json.dumps(rmeta, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    return {
        "draft_name": draft_name,
        "draft_path": str(target_dir),
        "duration_seconds": round(total_duration_us / 1_000_000, 2),
        "rank1_start_seconds": round(rank1_start_us / 1_000_000, 2),
        "title_parts": {
            "framing_left": framing_left,
            "topic_red": topic_red,
            "topic_blue": topic_blue,
            "framing_right": framing_right,
        },
        "clips_count": len(clip_timings),
    }
