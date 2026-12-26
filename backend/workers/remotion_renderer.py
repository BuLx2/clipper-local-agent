"""
workers/remotion_renderer.py
--------------------------------
Bridge from the Python pipeline to the Remotion project that owns the
ranking-video LOOK (freeze-frame + zoom, pull-in transitions, the
bronze/silver/gold ladder, SFX hits) -- see cta-video/src/RankingAuto.tsx.

WHY A SEPARATE RENDERER INSTEAD OF MORE FFMPEG: countdown_renderer.py's
ffmpeg filter graphs are fine for a static HUD burn-in, but the effects
this replicates (a spring-eased pull-in on every cut, a ladder whose
active row scales/recolors per clip, a freeze-frame that zooms while
held) are animation, not compositing. Expressing those as filter graphs
would be far harder to write and far harder to change than the React
components that already exist and are already verified.

STAGING, NOT ABSOLUTE PATHS: Remotion's headless browser can't reliably
load arbitrary file:// paths, so a job's clips + chosen SFX are COPIED
into the Remotion project's public/jobs/<job_id>/ before rendering and
removed afterward. Props then reference plain relative names, which is
what staticFile() expects.

FAILS LOUD, NOT SOFT: unlike the *_agent.py workers (where a dead
Ollama should degrade to a fallback rather than kill a job), this IS
the render -- if it fails there is no video, so it raises and lets
topfive_pipeline.py's own error handling mark the job ERROR.
"""

import json
import shutil
import subprocess
from pathlib import Path


from config import (
    REMOTION_PROJECT_DIR,
    REMOTION_RANKING_COMPOSITION,
    REMOTION_RENDER_TIMEOUT_SECONDS,
    OUTPUT_FPS,
    RANKING_LADDER_FONT_SIZE,
    RANKING_LADDER_PITCH,
    RANKING_LADDER_LABEL_FONT_SIZE,
    RANKING_LADDER_LEFT,
    RANKING_LADDER_CENTER_Y,
    RANKING_TITLE_FONT_SIZE,
    RANKING_TITLE_TOP,
)


def _npx() -> str:
    found = shutil.which("npx") or shutil.which("npx.cmd")
    if not found:
        raise RuntimeError(
            "npx not found on PATH -- Node.js is required to render with Remotion. "
            "Install Node, or set TOPFIVE_USE_REMOTION=False in config.py to fall "
            "back to the original ffmpeg HUD renderer."
        )
    return found


def probe_fps(clip_path: Path, log, default: float = 30.0) -> float:
    """The clip's REAL frame rate. Rendering 25fps footage into a 30fps
    composition forces uneven frame duplication (visible judder), so the
    composition matches the source instead of resampling it. Falls back
    to `default` if ffprobe can't answer -- a wrong-but-sane fps still
    renders, an exception here would kill the job."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(clip_path)],
            capture_output=True, timeout=30,
        )
        text = result.stdout.decode(errors="replace").strip()
        if "/" in text:
            num, den = text.split("/", 1)
            value = float(num) / float(den)
        else:
            value = float(text)
        if value > 0:
            return round(value, 3)
    except Exception as e:
        log(f"[remotion] couldn't probe fps for {clip_path.name} ({e}) -- using {default}")
    return default


def pick_freeze_second(clip_path: Path, clip_seconds: float, log) -> float:
    """
    Where the freeze-frame + zoom hit lands inside ONE clip, chosen from
    the clip's own loudest moment (workers/audio_energy.compute_energy_
    profile) -- in this kind of footage the audio peak is usually the
    impact/punchline, which is exactly the beat the tutorial says to
    emphasize. Falls back to 40% in if the profile can't be computed
    (silent clip, ffmpeg hiccup) -- a plausible beat, never a crash.
    """
    default = round(clip_seconds * 0.4, 2)
    try:
        from workers import audio_energy

        profile = audio_energy.compute_energy_profile(clip_path, log)
        if not profile:
            return default
        # Ignore the very start/end -- a hit right on the cut reads as a
        # glitch rather than an emphasis beat.
        lo, hi = clip_seconds * 0.15, clip_seconds * 0.85
        windowed = [(t, e) for t, e in profile if lo <= t <= hi]
        if not windowed:
            return default
        peak_time = max(windowed, key=lambda pair: pair[1])[0]
        return round(float(peak_time), 2)
    except Exception as e:
        log(f"[remotion] couldn't find an audio peak for {clip_path.name} ({e}) -- using {default}s")
        return default


def render_ranking(
    job_id: str,
    clips: list[dict],
    title_line1: str,
    title_highlight: str,
    title_line2: str,
    out_path: Path,
    log,
    accent_color: str = "#ff3b3b",
    sfx_whoosh: Path | None = None,
    sfx_pop: Path | None = None,
    sfx_intro: Path | None = None,
    intro_fade_seconds: float = 0.0,
    show_name_pop: bool = False,
    title_highlight2: str = "",
) -> Path:
    """
    `clips`: [{"rank": int, "path": Path, "seconds": float,
               "nickname": str, "freeze_at": float}, ...] already in
    PLAYBACK order (worst rank first -- topfive_pipeline.py's
    countdown_order).

    Returns `out_path`. Raises on any render failure.
    """
    project_dir = Path(REMOTION_PROJECT_DIR)
    if not project_dir.exists():
        raise RuntimeError(f"REMOTION_PROJECT_DIR does not exist: {project_dir}")

    stage_rel = f"jobs/{job_id}"
    stage_dir = project_dir / "public" / stage_rel
    stage_dir.mkdir(parents=True, exist_ok=True)

    try:
        prop_clips = []
        for item in clips:
            src_path = Path(item["path"])
            staged_name = f"clip_{item['rank']}{src_path.suffix}"
            shutil.copy2(src_path, stage_dir / staged_name)
            prop_clips.append({
                "rank": int(item["rank"]),
                "src": f"{stage_rel}/{staged_name}",
                "seconds": float(item["seconds"]),
                "nickname": str(item.get("nickname") or ""),
                "emoji": str(item.get("emoji") or ""),
                "freezeAt": float(item.get("freeze_at", float(item["seconds"]) * 0.4)),
                "sfx": None,   # filled in below, once stage_sfx exists
                "sfxAt": float(item.get("sfx_at", 0.0)),
                "hookFlashChunks": list(item.get("hook_flash_chunks") or []),
                "hookVoice": None,
                "videoVolume": float(item.get("video_volume", 1.0)),
            })

        def stage_sfx(path: Path | None, name: str) -> str | None:
            if not path:
                return None
            staged = f"{name}{Path(path).suffix}"
            shutil.copy2(path, stage_dir / staged)
            return f"{stage_rel}/{staged}"

        # Match the source footage's own frame rate rather than forcing
        # everything to 30 -- rendering 25fps footage into a 30fps
        # composition duplicates frames unevenly, which reads as judder.
        #
        # PROBE EVERY CLIP, NOT JUST THE FIRST. This used to read
        # clips[0] on the reasoning that "they all come from one source
        # video, so they share it". That was true when a countdown was
        # cut out of a single compilation. It is false for the ranking
        # pipeline, where every clip is a separate download from a
        # separate uploader -- and a composition running at one clip's
        # rate over footage at another's makes the picture snap
        # backwards at the difference.
        #
        # When they disagree there is no single right answer, so fall
        # back to OUTPUT_FPS: clipper.render_clip already re-encoded
        # every clip to exactly that with vsync=cfr, so it is the one
        # rate all of them genuinely share.
        rates = {probe_fps(Path(item["path"]), log) for item in clips}
        if len(rates) == 1:
            fps = rates.pop()
        elif rates:
            fps = float(OUTPUT_FPS)
            log(f"[remotion] clips report {len(rates)} different frame rates "
                f"({', '.join(str(r) for r in sorted(rates))}) -- using {fps} "
                f"(what render_clip normalised them all to)")
        else:
            fps = float(OUTPUT_FPS)

        props = {
            "clips": prop_clips,
            "titleLine1": title_line1,
            "titleHighlight": title_highlight,
            "titleHighlight2": title_highlight2,
            "titleLine2": title_line2,
            "accentColor": accent_color,
            "sfxWhoosh": stage_sfx(sfx_whoosh, "sfx_whoosh"),
            "sfxPop": stage_sfx(sfx_pop, "sfx_pop"),
            "sfxIntro": stage_sfx(sfx_intro, "sfx_intro"),
            "introFadeSeconds": float(intro_fade_seconds),
            "showNamePop": bool(show_name_pop),
            "fps": fps,
            # Ladder geometry lives in config.py so it can be tuned
            # without a TypeScript edit -- see the RANKING_LADDER_*
            # block there for where the numbers come from.
            "ladderFontSize": int(RANKING_LADDER_FONT_SIZE),
            "ladderPitch": int(RANKING_LADDER_PITCH),
            "ladderLabelFontSize": int(RANKING_LADDER_LABEL_FONT_SIZE),
            "ladderLeft": int(RANKING_LADDER_LEFT),
            "ladderCenterY": float(RANKING_LADDER_CENTER_Y),
            "titleFontSize": int(RANKING_TITLE_FONT_SIZE),
            "titleTop": int(RANKING_TITLE_TOP),
        }

        # Per-clip gag sounds, staged the same way the footage is. Done
        # after stage_sfx is defined rather than in the loop above, and
        # named per rank so two clips carrying the same file don't
        # overwrite each other.
        for prop, item in zip(prop_clips, clips):
            gag = item.get("sfx_path")
            if gag and Path(gag).exists():
                prop["sfx"] = stage_sfx(Path(gag), f"sfx_clip_{prop['rank']}")
            hv = item.get("hook_voice_path")
            if hv and Path(hv).exists():
                prop["hookVoice"] = stage_sfx(Path(hv), f"hook_voice_{prop['rank']}")
        log(f"[remotion] composition fps set to {fps} (matched to source)")

        # Props go through a FILE, not an inline --props='{...}' string:
        # this JSON contains quotes and (on Windows) backslash-ish paths,
        # and inline shell quoting of it is a reliable source of
        # unreproducible breakage.
        props_path = stage_dir / "props.json"
        props_path.write_text(json.dumps(props), encoding="utf-8")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            _npx(), "remotion", "render", REMOTION_RANKING_COMPOSITION,
            str(out_path), f"--props={props_path}",
        ]
        log(f"[remotion] rendering {len(prop_clips)} clip(s) -> {out_path.name}")
        result = subprocess.run(
            cmd, cwd=str(project_dir), capture_output=True,
            timeout=REMOTION_RENDER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            tail = result.stderr.decode(errors="replace")[-1500:]
            raise RuntimeError(f"remotion render failed (exit {result.returncode}):\n{tail}")

        if not out_path.exists():
            raise RuntimeError(f"remotion reported success but {out_path} is missing")

        log(f"[remotion] render complete: {out_path.name}")
        return out_path

    finally:
        # Staged copies are pure scratch -- never leave a job's footage
        # sitting inside the Remotion project's public/ dir.
        shutil.rmtree(stage_dir, ignore_errors=True)
