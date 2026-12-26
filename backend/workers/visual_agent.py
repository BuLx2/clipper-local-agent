"""
workers/visual_agent.py
--------------------------
Stage 4: source background video footage for the generated script.

WHY STOCK FOOTAGE ASSEMBLY, NOT AI VIDEO GENERATION: text-to-video
models (Runway, Pika, etc.) cost real money per generation and there's
no comparable free/local equivalent that produces usable quality on
consumer hardware today. Pexels' video API is a genuinely free,
key-required-but-free-tier library of real stock footage -- the honest
tradeoff is your videos use existing stock clips rather than novel
AI-generated visuals.

HOW CLIPS ARE CHOSEN: we search Pexels using keywords pulled from the
video's title. We download enough clips to cover the voiceover's
duration, trimming as needed in the assembler stage.
"""

import requests
from pathlib import Path

from config import PEXELS_API_KEY

PEXELS_SEARCH_URL = "https://api.pexels.com/videos/search"


def fetch_background_clips(title: str, target_duration: float, job_dir: Path, log) -> list[Path]:
    if not PEXELS_API_KEY:
        raise RuntimeError(
            "PEXELS_API_KEY is not set. Get a free key at pexels.com/api "
            "and set it as an environment variable before starting the backend."
        )

    stopwords = {"the", "a", "an", "of", "in", "on", "for", "to", "is", "are", "and", "how", "why"}
    keywords = [w for w in title.lower().split() if w.strip(".,!?") not in stopwords]
    query = " ".join(keywords[:4]) or title

    log(f"[visuals] searching Pexels for '{query}'")
    response = requests.get(
        PEXELS_SEARCH_URL,
        headers={"Authorization": PEXELS_API_KEY},
        params={"query": query, "orientation": "portrait", "per_page": 10},
        timeout=30,
    )
    response.raise_for_status()
    results = response.json().get("videos", [])

    if not results:
        raise RuntimeError(f"No Pexels footage found for query '{query}'")

    downloaded: list[Path] = []
    covered_duration = 0.0
    for i, video in enumerate(results):
        if covered_duration >= target_duration:
            break

        video_files = sorted(video["video_files"], key=lambda f: f.get("width") or 0)
        best_file = next((f for f in video_files if (f.get("width") or 0) >= 1080), video_files[-1])

        clip_path = job_dir / f"stock_{i}.mp4"
        log(f"[visuals] downloading clip {i + 1}...")
        with requests.get(best_file["link"], stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(clip_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    f.write(chunk)

        downloaded.append(clip_path)
        covered_duration += video.get("duration", 5)

    log(f"[visuals] downloaded {len(downloaded)} background clips")
    return downloaded