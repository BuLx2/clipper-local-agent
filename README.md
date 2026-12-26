# Clipper — local, $0 AI video clipping agent

Turns a VOD URL into short, captioned, vertical (9:16) clips — entirely
on your own machine. No API keys, no cloud costs, nothing leaves your
computer.

```
URL --> [yt-dlp download] --> [faster-whisper transcript]
    --> [heuristic segment picker] --> [ffmpeg crop + burn subtitles]
    --> vertical .mp4 clips
```

A FastAPI backend orchestrates the pipeline and persists job state in
SQLite. A React + Tailwind dashboard submits jobs and watches progress
live over a WebSocket.

---

## 1. Architecture

### Data flow, end to end

1. You paste a URL into the dashboard and click **Queue job**.
2. The frontend `POST`s to `FastAPI /jobs`. FastAPI writes a `QUEUED`
   row to **SQLite** and immediately returns — it does **not** wait for
   the video to process. It schedules the actual work as a background
   `asyncio` task and returns control to the browser instantly.
3. That background task runs the four pipeline stages, in a **separate
   thread** (via `asyncio.to_thread`), because `yt-dlp`, `faster-whisper`,
   and `ffmpeg-python` are all blocking libraries with no knowledge of
   `asyncio`. Running them directly on the event loop would freeze the
   entire server — including every WebSocket connection — for the whole
   job. Offloading to a thread keeps the event loop free.
4. **Stage A — `yt-dlp`**: resolves the URL's actual media streams
   (handling signed CDN URLs, adaptive manifests, format selection) and
   downloads a local `.mp4`.
5. **Stage B — `faster-whisper`**: transcribes the local audio, entirely
   on CPU, producing **word-level timestamps** (not just sentence-level).
   This is the one AI model in the whole system, and the only one that
   needs to "understand" speech.
6. **Stage C — heuristic segment picker**: a sliding window scans the
   word list for high *words-per-second* density (a cheap proxy for
   "energetic moment") and selects a handful of non-overlapping 30-60s
   candidate windows. No ML here — pure arithmetic over timestamps.
7. **Stage D — `ffmpeg` (via `ffmpeg-python`)**: for each candidate
   window, crops the source from 16:9 to a centered 9:16 frame, trims
   to the window, and **burns in** subtitles generated from the exact
   word timestamps (as a styled `.ass` file, not plain `.srt`, so
   captions can be centered and precisely timed).
8. At **every** stage transition, the worker calls a shared `log()`
   callback. That callback pushes a message onto a thread-safe queue;
   a single coroutine (`ConnectionManager.log_broadcaster`) drains that
   queue on the event loop and fans each message out to every connected
   WebSocket client. Meanwhile, `database.update_job_status()` writes
   the same transition to SQLite. **SQLite is the durable state; the
   WebSocket is the live stream** — the dashboard uses `GET /jobs` to
   reconstruct state on page load, and the socket only for events from
   the moment it connects onward.
9. The dashboard's `StatusTable` re-fetches `GET /jobs` whenever the
   socket reports any status change, and `ConsoleLog` appends every raw
   log line to a scrolling terminal-style box in real time.

### Why each technology was chosen

| Piece | Why |
|---|---|
| **FastAPI** | Native `async`/WebSocket support in one framework; automatic request validation via Pydantic; the only component that needs to speak HTTP at all. |
| **WebSockets** | Push-based progress, no polling. A `ConnectionManager` singleton fans one backend event stream out to any number of open dashboard tabs. |
| **SQLite** | Zero-setup, single-file, durable job state. Exactly the "single writer, low concurrency, embedded" use case it's designed for — no database server to run. |
| **yt-dlp** | Encapsulates hundreds of site-specific extractors for resolving a page into actual downloadable media streams. Nothing else realistically replaces this. |
| **faster-whisper** | CTranslate2-optimized Whisper: 2-4x faster than stock `openai-whisper` on CPU, fully local, and gives word-level timestamps for free. |
| **ffmpeg-python** | Builds FFmpeg's filter graph (crop → scale → burn subtitles) as chained Python calls instead of a hand-written, error-prone filtergraph string. |
| **React + Tailwind** | A small, componentized dashboard (form, table, terminal box) with no design-system overhead needed for a 3-component internal tool. |

### The most important design decision: sync workers, async transport

The pipeline logic (`pipeline.py`, `workers/*.py`) is **plain, boring,
synchronous Python**. It knows nothing about FastAPI, asyncio, or
WebSockets — it just takes a `log(str)` callback. This separation means:

- You can test any worker (e.g. `segment_picker.pick_segments(words, print)`)
  from a plain Python REPL with zero web framework involved.
- The only place that bridges sync ↔ async is `pipeline.run_job_in_background`,
  which is exactly one line: `await asyncio.to_thread(_run_pipeline_sync, ...)`.
- The only place that bridges thread ↔ event loop is
  `ws_manager.ConnectionManager.broadcast_from_thread`, which uses
  `loop.call_soon_threadsafe(...)` — the one asyncio primitive
  specifically designed to be called from a non-event-loop thread.

### Where the "AI" actually lives, and how to make it smarter later

Only **Stage B** (`faster-whisper`) is a real ML model. **Stage C** (the
segment picker) is intentionally a simple heuristic — a clear seam
where you could later swap in something smarter (e.g. a lightweight
classifier scoring "clip-worthiness" from the transcript text, or an
LLM call ranking candidate windows) without touching any other stage.
`segment_picker.pick_segments(words, log)` takes a flat word list and
returns `[{start, end, score}]` — that's the entire contract to satisfy.

---

## 2. Setup — running it locally

### Prerequisites

- **Python 3.10+**
- **Node.js 18+** and npm
- **FFmpeg** installed and on your `PATH` (this is a system binary, not
  a Python package — `ffmpeg-python` just wraps calls to it):
  - macOS: `brew install ffmpeg`
  - Ubuntu/Debian: `sudo apt install ffmpeg`
  - Windows: [download a build](https://ffmpeg.org/download.html) and
    add its `bin/` folder to your `PATH`

### Step 1 — backend

```bash
cd backend
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

pip install -r requirements.txt

# Start the API. --reload restarts on code changes (dev only).
uvicorn main:app --reload --port 8000
```

On first run, `faster-whisper` will download the `base` model weights
(a few hundred MB) to a local cache directory — this only happens once.

You should see Uvicorn confirm it's serving on `http://127.0.0.1:8000`.
Visit `http://127.0.0.1:8000/docs` to see the auto-generated OpenAPI
docs for every route.

### Step 2 — frontend

In a **second terminal**:

```bash
cd frontend
npm install
npm run dev
```

Visit the printed URL (`http://localhost:5173`).

### Step 3 — use it

1. Paste a VOD URL into the input and click **Queue job**.
2. Watch the status table's progress bar move through
   `QUEUED → DOWNLOADING → TRANSCRIBING → ANALYZING → RENDERING → DONE`.
3. Watch the live console box below for line-by-line detail from each
   worker.
4. Finished clips are written to `data/jobs/<job_id>/` with a descriptive
   filename (`{source_title}_{topic_slug}_{start_ts}.mp4` — see "Niches"
   below), also queryable via `GET /jobs/{id}/clips` and servable at
   `GET /clips/{job_id}/{filename}`.

### Tuning

All the knobs live in `backend/config.py`:

- `WHISPER_MODEL_SIZE` — `"tiny"` for speed, `"small"`/`"medium"` for
  accuracy (slower on CPU).
- `CLIP_MIN_SECONDS` / `CLIP_MAX_SECONDS` — target clip length.
- `MAX_CLIPS_PER_JOB` — how many candidate clips to render per video.
- `OUTPUT_WIDTH` / `OUTPUT_HEIGHT` — output resolution (defaults to
  1080×1920).

### Troubleshooting

- **`ffmpeg: command not found`** — FFmpeg isn't on your `PATH`; see
  Prerequisites above.
- **WebSocket shows "reconnecting…" forever** — the backend isn't
  running, or it's not on port 8000. Check the first terminal.
- **CORS errors in the browser console** — you're running the frontend
  on a port other than 5173; update `allow_origins` in `backend/main.py`
  to match.
- **Job stuck at `TRANSCRIBING` for a long time** — this is expected on
  CPU for longer videos; it's genuinely the slowest stage. Watch the
  live console for progress lines, or switch to a smaller Whisper model.

---

## 3. Niches: per-content-type config profiles

A **niche** (`niche` field on `POST /jobs`, default `"default"`) layers a
config profile on top of a job's existing `mode` — it doesn't replace
`mode`, which still decides the actual render path (crop-fill vs.
letterbox, B-roll or not). A niche controls:

- how Stage C (segment picking) scores candidate clips
- what Whisper vocabulary hints bias transcription
- how the final clip's filename is built
- whether speaker diarization runs at all

`"default"` reproduces the pipeline's original behavior exactly — every
job that doesn't pass a niche is unaffected by anything in this section.
Niche configs live in `backend/niches/`, one file per niche, registered in
`niches/__init__.py`'s `NICHE_REGISTRY`.

### LLM-scored segment picking (opt-in per niche)

Stage C's original heuristic (density + audio energy, `workers/
segment_picker.py`) has no idea what's actually being *said* — it can't
tell a sharp one-liner from someone reading a grocery list quickly. A
niche can set `"scoring_mode": "llm"` to score each candidate window's
actual transcript text via a local Ollama call instead (or alongside — the
underlying candidate windows come from the exact same growing-window scan
either way, only the scoring formula changes).

- **Batched, not one call per window**: a long video can produce dozens
  of candidate windows; scoring each with its own Ollama call would be
  minutes of pure latency. `workers/llm_segment_scorer.py` groups windows
  into batches and asks for a JSON array of `{window, score, topic_slug}`
  per batch — one call scores several windows at once.
- **The scoring prompt is config, not code** — each niche's
  `scoring_prompt_template` (in its `niches/*.py` file) describes *what to
  look for*; the shared response-format instructions (JSON shape, 0–10
  scale) live once in `llm_segment_scorer.py`, not duplicated per niche.
- **Zero-dependency fallback**: `"default"` never touches Ollama for
  scoring (`scoring_mode: "heuristic"`) — the tool still works with no
  external services running. For an LLM-scoring niche, if Ollama can't be
  reached at all, the whole run falls back to the plain density/energy
  score with a logged warning; if Ollama's up but one batch's response
  doesn't parse, only that batch falls back (cheap, since Ollama's already
  running) rather than discarding the whole job.
- `topic_slug` (the LLM's 3–5 word label for a window) is used by the
  descriptive-filename builder below, when available.

### Speaker diarization (opt-in per niche)

`workers/diarizer.py` (pyannote.audio) figures out *who* is talking and
*when* — previously wired only into `podcast_broll` mode's B-roll
face/cutaway logic. A niche can independently request it via
`"diarization_enabled": true`, for any podcast/podcast_broll job,
regardless of whether B-roll itself is on.

**Setup**: diarization needs a HuggingFace access token in the `HF_TOKEN`
environment variable (accept the `pyannote/speaker-diarization-3.1` model
license on HuggingFace once, then generate a token). Missing/invalid
token, or any other diarization failure, degrades gracefully — a warning
is logged, the job continues without speaker labels (B-roll defaults every
sentence to real footage; LLM scoring proceeds without its
speaker-exchange bonus).

When it runs successfully, `workers/speaker_turns.
attach_speaker_labels_to_words()` attaches a `"speaker"` key to every word
in the transcript — this is what a diarization-aware `scoring_prompt_
template` (see `niches/anime_debate.py`) uses to favor genuine
back-and-forth exchanges between speakers over one person's monologue.

### Descriptive output filenames

Every niche (including `"default"`) writes final clips as
`{source_title}_{topic_slug}_{start_ts}.mp4` (e.g.
`my-podcast-ep-42_sasuke-hot-take_04-12.mp4`) instead of `clip_0.mp4` —
`output_naming_template` in a niche's config, filled in by
`workers/naming.py`. `topic_slug` falls back to `clip-{n}` when the LLM
didn't provide one (heuristic scoring, or a failed LLM call). This only
renames the *final* artifact, after every ffmpeg stage has finished — the
internal working filenames used mid-render are untouched.

### Adding a third niche

1. Create `backend/niches/your_niche.py`. Copy `niches/default.py` as a
   starting point if you're only changing a couple of fields, or
   `niches/anime_debate.py` if you want LLM scoring + diarization.
2. Register it in `niches/__init__.py`'s `NICHE_REGISTRY`.
3. Done — `POST /jobs` with `"niche": "your_niche"` uses it immediately.
   No other file needs to change; `pipeline.py`, `segment_picker.py`, etc.
   all read niche fields generically, not by name.

In Aquamarine's Clipper Agent queue form, the niche dropdown next to the
mode dropdown is a hardcoded list of `NICHE_REGISTRY` keys
(`D:\Aquamarine\main.js`'s `clipperQueueFormHtml()`) — add your new
niche's `<option>` there too if you want it selectable from the desktop
app.

### Tests

```bash
cd backend
pip install -r requirements-dev.txt   # pytest, dev-only
python -m pytest tests/
```
Covers niche registry loading/validation (`tests/test_niches.py`) and the
segment picker's contract — including that `pick_segments()` with no
`scoring_config` is byte-identical to before this system existed
(`tests/test_segment_picker_contract.py`).
