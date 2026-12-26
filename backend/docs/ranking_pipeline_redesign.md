# Ranking Pipeline Redesign — front-half rearchitecture

Design doc for replacing topic origination, clip sourcing, and the
ranking instrument in `topfive_pipeline.py`. Written before any code
changes. Companion to `growth_video_notes.md`.

**Target format** (measured from AuraShorts, 1.37M subs / 2.69B views,
Aug 2026): 21–22s total runtime, rigid `Ranking [Adjective] [Noun]
Moments` title, no hashtags, ~2 uploads/day, winning topics re-run 5–6×.

---

## 0. Blast radius — what changes and what does not

"Revamp completely" is the wrong scope. Roughly 40 workers exist; most
are format-agnostic and correct.

**Keep untouched:** `clipper.render_clip`, `remotion_renderer`,
`countdown_renderer`, `countdown_agent`, `music_mixer`, `zoom_agent`,
`end_card_trimmer`, `naming`, `sfx_library`, `subtitles`, `job_control`,
`ws_manager`, `database` (plus new tables), the whole publishing layer,
and every content-job API route.

**Replace:** topic origination, the source tier, the scoring instrument.

**Change one interface:** `segment_picker.pick_segments()` is not
extended — the topfive path stops calling it. It stays exactly as-is for
the podcast/clip pipelines, which are the workload it was designed for.

Three new modules, one config block, two DB tables.

---

## 1. Why the current front half can't be tuned into this

### 1.1 The scorer is a speech instrument

`pick_segments(words, energy_profile, ...)` scores words-per-second
density as the primary signal, with audio energy secondary. That is
correct for podcast clipping: a dense run of words genuinely is a good
moment.

The target content has no dialogue. *Ranking Funniest Alpine Coaster
Fails*, *Ranking Best Exploding Basketball Moments*, *Ranking Funniest
Cover Your Toot Fails* — these are impacts, screams and physical gags.
Whisper returns noise or nothing, word density measures nothing, and
`topfive_pipeline.py` treats that `score` as **the ranking itself**
(line 366: `sorted(candidates, key=lambda s: s["score"])`).

The README calls the segment picker "a clear seam where you could later
swap in something smarter." The seam is in the right place, but its
contract is `words` in — it is typed to speech. A visual scorer cannot
be swapped behind it without changing the signature. That is the
structural reason this isn't a config change.

### 1.2 Ranking order is currently arbitrary

On the Reddit path, `_source_from_reddit` sets:

```python
"score": float(len(clips) - index + 1)
```

That is Reddit search-result order, not quality. On the YouTube path it
is word density. Neither is "how good is this moment." The single most
load-bearing property of a ranking video — that the last clip is the
biggest payoff, which is what drives the rewatch loop — is currently
left to chance.

### 1.3 Topic origination points at news

`trends.py` calls `research_agent.gather_trending_topics`, which gathers
from Reddit + **Google News RSS**. News surfaces events. The format
needs *memes at peak*: "Lights Off Challenge", "Miles Morales Trend",
"Du Bist Gut Genug Pranks". Different universe of things.

Worse, every trend suggestion is consumed once
(`mark_trend_suggestion_queued`) and never revisited. AuraShorts ran
"Ranking Best Miles Morales Trend" **six times in four days** for
685K / 888K / 2.5M / 3.1M / 7.7M / 9.3M views. A 13.5× spread on
identical topics means outcome is high-variance even for them — they
win by re-rolling proven formats, not by finding new ones. The current
design structurally cannot do that.

### 1.4 The source tier is third-generation footage

`TOPFIVE_SEARCH_MIN_DURATION_SECONDS = 90`, commented "real
compilations never are [under 60s]". So rankings get cut out of other
people's compilations of other people's clips. Quality degrades and
claim exposure multiplies. At 3 clips × ~7s each clip must be a
self-contained gag; that will not be reliably extracted from a 90s
compilation by density scoring.

---

## 2. Blocker to resolve before Tier B is designed further

`reddit_source.py`'s own docstring records what was actually tested:

```
* TikTok via yt-dlp        -> blocked ("No working app info")
* Instagram tag extractor  -> fails to extract
* Reddit JSON API          -> 403, needs OAuth
* Reddit public RSS + yt-dlp -> 5/6 VERTICAL, worked
```

TikTok/IG native was selected as a source tier, but the retrieval path
was already tried and failed. **Discovery and retrieval have to be
separated** — they are not the same problem:

- **Discovery** (what's peaking, and where is it) is solvable now. The
  vidIQ MCP exposes `vidiq_instagram_tiktok_outlier_search`,
  `vidiq_ig_profile_reels`, and `vidiq_ig_accounts_from_outliers`.
  Outlier search is precisely "what is over-performing right now" —
  the exact signal Layer 1 needs, and it works regardless of whether
  the file can be downloaded.
- **Retrieval** (getting the actual mp4) is unsolved and should not be
  assumed. Options, none yet validated: a maintained yt-dlp extractor
  release, a headless-browser capture path, or accepting Tier B as
  discovery-only.

**Proposal:** build Tier B as a *discovery* source feeding Layer 1
immediately, and treat Tier B retrieval as a separate spike with its own
go/no-go. Do not block the redesign on it. Reddit is the proven
retrieval path and carries the first version.

---

## 3. Layer 1 — Format origination (`format_scout.py`)

Replaces the topfive half of `trends.py`. A **format** is a recurring
visual premise, not a news topic.

**Inputs, cheapest first:**

1. **Competitor ledger.** `channel_scraper.py` + `channel_replicator.py`
   already resolve any channel and rank its videos by views. Point them
   at a watchlist (AuraShorts and peers) on a schedule. A title that
   appears 3+ times on a competitor's channel is a *proven vein*, not a
   guess — they only re-run what paid.
2. **vidIQ outlier search** (`vidiq_outliers`,
   `vidiq_instagram_tiktok_outlier_search`) for formats not yet on the
   watchlist.
3. **Reddit rising** in meme/fail subs, for early signal.

**Output:** rows in a new `formats` table, not one-shot suggestions.

```
formats(
  id, slug, title_adjective, title_noun,   -- "Funniest" / "Alpine Coaster Fails"
  search_queries        JSON,              -- phrasings for sourcing
  first_seen_at, last_run_at,
  times_run             INT,
  runs_json             JSON,              -- [{job_id, published_at, views_24h}]
  median_views          INT,
  state                 TEXT               -- CANDIDATE | ACTIVE | EXHAUSTED | BANNED
)
```

**Re-run policy** — this is the part that does not exist today:

- `CANDIDATE` → run once.
- If 24h views ≥ channel median → `ACTIVE`.
- `ACTIVE` formats are re-queued up to `FORMAT_MAX_RUNS` (start at 6,
  matching observed behaviour), subject to a cooldown so the same
  premise doesn't ship twice in a day.
- Three consecutive below-median runs → `EXHAUSTED`.
- Queue composition per day: ~2/3 `ACTIVE` re-runs, ~1/3 `CANDIDATE`
  exploration. Fixed ratio, not an LLM judgement call.

This turns topic selection from a generative problem into a bandit
problem, which is what it actually is.

---

## 4. Layer 2 — Tiered sourcing + quality gate (`clip_sourcer.py`)

> **BUILT — and narrower than this section originally proposed.** The
> draft called for one `source_clips()` that fetched everything behind a
> normalized `SourceClip` contract. That was dropped: fetching is
> entangled with job status and stop/pause checkpoints, which belong to
> the pipeline, and normalizing a shape for a `tiktok` tier that may
> never exist is abstraction bought on speculation. What shipped is the
> part that fixes real bugs today — tier planning and tier-priority
> merge — with fetching left in `topfive_pipeline`. Recorded here so the
> doc doesn't describe a module that isn't there.

`clip_sourcer.py` owns which tiers a job draws from and how their
results combine. It fetches nothing.

```python
plan_tiers(source_mode, log)   -> list[str]    # ordered, implemented tiers only
shortfall(have, want)          -> int
sources_needed(missing, per_source, cap) -> int
merge_by_tier(by_tier, want, tiers, log) -> list[dict]
```

**Tier order:** `reddit` → `tiktok` (filtered out until retrieval lands)
→ `youtube` (last resort, and only to fill a short list). Configured in
`TOPFIVE_TIER_ORDER`. Demoting YouTube rather than deleting it keeps a
working fallback while Tier B is unproven.

**Two bugs this fixes:**

*All-or-nothing.* `_source_from_reddit` returned `[]` when it found
fewer than two clips, so everything it had found was discarded and
YouTube supplied the whole video. A topic with one perfect
native-vertical moment shipped none of it. Tiers now top up: Reddit
contributes what it can, lower tiers fill only the shortfall, and
`sources_needed` scales the compilation fetch to the gap instead of
always pulling `TOPFIVE_SOURCE_VIDEO_COUNT`.

*Incomparable scores.* `score` is LLM title relevance (0–10) on the
Reddit path and segment_picker's density/energy product — unbounded —
on the YouTube path. Sorting a mixed pool by it compares numbers that
were never in the same units. This is the same class of error as
ranking clips by raw audio transient across sources with different
mastering (§5). So merging is by **tier priority**, and `score` is only
ever compared within one tier. `_order_for_countdown` carries the same
rule: mixed-tier sets order by tier first, then by within-tier score.

### The quality gate

Keep `reddit_source.find_clips`' existing cost-ordered structure — it is
already right — and extend it. Rejections ordered cheapest-first:

| # | Gate | Cost | Notes |
|---|---|---|---|
| 1 | `has_video` marker in RSS body | free | already implemented |
| 2 | Title blocklist | free | already implemented |
| 3 | **Dedupe against `used_clips`** | one DB lookup | **new — see below** |
| 4 | Title relevance via `topic_meaning_agent.score_candidates` | one batched LLM call | already implemented |
| 5 | Format probe (vertical, height, duration band) | throttled network | already implemented |
| 6 | **Impact score** (Layer 3) | local ffmpeg pass | **new** |

**Gate 3 is the one that will bite immediately.** Re-running a format
six times against the same subreddits with the same queries will return
overlapping posts. Shipping the same clip twice inside a week is the
fastest way to look like a content farm. Needs:

```
used_clips(content_hash PK, source_url, format_id, job_id, used_at)
```

`content_hash` should be perceptual, not URL-based — the same clip is
reposted across subreddits under different URLs constantly. Cheapest
adequate version: downscale 8 evenly-spaced frames to 16×16 grayscale,
concatenate, SHA1. Compare with Hamming distance, not equality.

### Config changes for the shorter budget

`REDDIT_MIN_CLIP_SECONDS = 4` is now too permissive — a 4s post cannot
carry a ~7s slot without padding. Raise to 5, and add
`REDDIT_PREFERRED_CLIP_SECONDS = (5, 14)` used for ranking candidates
rather than hard rejection.

---

## 5. Layer 3 — Impact scoring (`impact_scorer.py`)

The replacement for `pick_segments` **on this path only**. New contract,
deliberately not the old one:

```python
def score_clip(clip_path: Path, log) -> dict:
    """
    {
      "impact":     float,  # 0-1, strongest audio transient magnitude
      "motion":     float,  # 0-1, peak frame-difference magnitude
      "peak_at":    float,  # seconds into clip
      "peak_ratio": float,  # peak_at / duration -- WHERE the payoff sits
      "score":      float,  # combined
    }
    """
```

**Signals, all already present in the repo in some form:**

- **Audio transient.** `audio_energy.compute_energy_profile` gives the
  envelope; the payoff in gag footage is a sharp *delta*, not a high
  mean. Score first-difference peak, not level.
  `remotion_renderer.pick_freeze_second` already finds an audio peak —
  same primitive, reuse it.
- **Motion magnitude.** Frame-difference peak via ffmpeg. `scene_detector`
  is adjacent but solves a different problem (cuts, not magnitude).
- **Popularity prior.** Reddit upvote position, TikTok/IG outlier score.
  A weak prior only — it says the clip is good, not *when* it is good.

**Two derived uses:**

1. **Ranking order.** Rank by `score`, then reverse for playback so the
   highest-impact clip lands last. This is the fix for §1.2.
2. **Trim window.** `peak_ratio` says where to cut. A gag whose payoff
   is at 80% should keep its lead-in; one at 20% should be cut tight.
   This is strictly better than `_fit_total_budget`'s uniform scaling,
   which currently trims every clip by the same ratio regardless of
   where its payoff sits — and at a 21s budget, uniform scaling will cut
   punchlines off.

**Fallback:** if scoring fails (silent clip, ffmpeg error), fall back to
`popularity_rank`, log a warning, continue. Same graceful-degradation
posture as the diarization path.

---

## 6. Layer 4 — Budget and assembly

```python
TOPFIVE_MAX_TOTAL_SECONDS = 21    # was 42
TOPFIVE_CLIP_COUNT        = 3     # was 5
TOPFIVE_CLIP_MIN_SECONDS  = 5     # was 7
TOPFIVE_CLIP_MAX_SECONDS  = 9     # was 15
TOPFIVE_CLIP_TRIM_FLOOR_SECONDS = 3.5   # unchanged
```

**Why 3 and not 5:** at a 21s budget, 5 clips is 4.2s each, which sits
below the trim floor and destroys the length variation
`_fit_total_budget` was specifically written to preserve. 3 clips at ~7s
gives each moment room to land and keeps the ladder readable.

`_fit_total_budget` should become peak-aware (§5) rather than scaling
uniformly.

`_title_parts()` needs no change — it already produces the correct
`Ranking / [Adjective] / [Noun] Moments` shape.

`TOPFIVE_MUSIC_VIBE = "Aphex Twin"` is a mood mismatch for gag content.
Change to a high-energy vibe from the existing library.

**Also fix, unrelated to this redesign but same publish path:**
`growth_video_notes.md` §18–20 documents hashtag risk and
`hashtag_safety.py` exists, but live titles still ship five hashtags.
Wire `hashtag_safety` into `publish_metadata_agent` and strip them.

---

## 7. Build order

Each step is independently shippable and leaves the pipeline working.

1. ~~**Budget config + peak-aware trim**~~ — **DONE.** 21s / 3 clips;
   `_fit_total_budget` slides the window onto each clip's payoff instead
   of trimming from the end. `audio_energy.find_transient_peak` added.
   Guarded by `tests/test_topfive_budget.py`. *(Layer 4, partial)*
2. ~~**`impact_scorer.py`**~~ — **CUT, replaced by an ordering split.**
   Cross-clip impact magnitude is not comparable (§5 rationale, applied
   in reverse): the peak is normalized per clip, so ranking by it ranks
   by uploader gain. Instead `score` (selection) and `popularity_rank`
   (ordering) were separated and `_order_for_countdown` added. The peak
   stays a trimming signal only. *(Layer 3 — deliberately not built)*
3. ~~**`used_clips` table + perceptual hash gate**~~ — **DONE.**
   URL gate pre-download, 2048-bit average-hash gate post-download.
   Measured separation: same clip re-encoded 17 bits, different clips
   435–879, threshold 245. `tests/test_clip_dedupe.py`. *(Layer 2)*
4. ~~**`clip_sourcer.py`**~~ — **DONE, narrower than drafted** (see §4).
   Tier planning + tier-priority merge; fetching stayed in the pipeline.
   `tests/test_clip_sourcer.py`. *(Layer 2)*
5. **`formats` table + `format_scout.py`** — competitor ledger first
   (cheapest, strongest signal), vidIQ outliers second. *(Layer 1)*
   **← next**
6. **Re-run policy + queue composition.** *(Layer 1)*
7. **Tier B retrieval spike** — separate go/no-go, does not block 1–6.
   Recommendation unchanged: test a current yt-dlp release (ten
   minutes), then treat TikTok/IG as discovery-only.

**Still open from earlier steps:** whether the countdown ladder reads
with 3 entries rather than 5 — needs one manual render, not a test.

---

## 8. Open questions

- **Tier B retrieval.** Unsolved (§2). Needs its own spike before any
  design depends on it.
- **Claim exposure.** Six OAuth tokens + `channel_warmup.py` +
  `channel_replicator.py` describe a multi-channel automated publishing
  operation on sourced footage. That is the category YouTube's
  inauthentic-content policy targets, and there is already one video
  sitting at 8 views that looks restricted. This should be a deliberate
  decision with a defined limit, not a drift.
- **Credential hygiene.** `backend/publishing/client_secret.json` and
  six `token_*.json` are in plaintext inside the project tree. If that
  directory is ever committed, zipped or synced, those are live account
  credentials.
- **Does the ladder still read at 3 entries?** Worth one manual render
  before committing to 3 over 4.
