"""
config.py
---------
Single source of truth for paths and tunables.
"""

from pathlib import Path
import os
import shutil

BASE_DIR = Path(__file__).resolve().parent.parent

DATA_DIR = BASE_DIR / "data" / "jobs"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = BASE_DIR / "data" / "jobs.db"

# --- faster-whisper settings ---
WHISPER_MODEL_SIZE = "base"
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE_TYPE = "int8"

# --- segment picker heuristic tunables ---
# Soft cap (was a fixed 30s both ends): segment_picker's window-growing
# loop already supports a min..max range (it's how movie mode finds
# scene-appropriate lengths) -- CLIP_MIN==CLIP_MAX just never let a
# regular podcast/broll clip actually use it. Letting a clip land
# anywhere from 20-40s means it can stop growing once the moment's
# actually over instead of being forced to hit an exact length even if
# that means trailing off into empty filler.
CLIP_MIN_SECONDS = 20
CLIP_MAX_SECONDS = 40
SEGMENT_SCAN_STEP = 5
MIN_SEGMENT_SCORE_RATIO = 0.85
MAX_CLIPS_PER_JOB_SAFETY_CAP = 2

# A candidate's start/end are picked on the SEGMENT_SCAN_STEP grid above
# -- e.g. :00, :05, :10... with zero awareness of where a sentence
# actually begins or ends. Confirmed against real output: a selected
# clip's transcript started "...have no clue, but like..." (the actual
# subject got cut off) and ended "...it's only he's fluffy." trailing
# into nothing -- both classic symptoms of a grid cut landing mid-
# sentence. pick_segments() nudges each selected clip's start/end to the
# nearest real speech pause (see workers/scene_detector.detect_speech_
# pauses) within this many seconds, so it starts right after a pause and
# ends right before one instead. Purely additive to movie mode's own
# (video-scene-aware) end refinement, which runs after this and only
# ever improves on this snap's starting point.
SEGMENT_BOUNDARY_SNAP_SECONDS = 4.0

# --- LLM-scored segment picking (niches with scoring_mode == "llm", see
# niches/*.py) -- workers/llm_segment_scorer.py ---
# A dense 5s scan (SEGMENT_SCAN_STEP above) is cheap for the heuristic's
# plain arithmetic, but each LLM-scored candidate costs a real batched
# Ollama call -- the same stride produced 757 candidates / 95 batches on a
# 63-minute source video (near-unusable: hours of GPU-bound inference).
# Candidates for LLM scoring are spaced by the window's own minimum length
# instead -- windows still naturally overlap whenever growth (below)
# pushes one past the next candidate's start, so "overlapping windows" is
# preserved without the ~8x blowup a 5s stride causes on long videos.
LLM_SCORING_MAX_CANDIDATES = 150  # hard ceiling regardless of video length -- evenly subsampled if exceeded

# --- topic-relevance clip scoring (workers/topic_relevance_agent.py) ---
# Biases segment_picker's clip selection toward moments that actually
# discuss what the source video's own title/description is about,
# instead of scoring purely on how fast/loud a moment is. Gate exists
# for the same reason ENABLE_BROLL/ENABLE_BACKGROUND_MUSIC are gated:
# lets you turn off an LLM+network-dependent stage if it's ever slow or
# misbehaving, without touching the rest of the pipeline.
ENABLE_TOPIC_RELEVANCE = True
# How many Reddit/Google News hits per extracted key phrase to pull
# extra "how people are actually talking about this" vocabulary from.
TOPIC_KEYWORD_SEARCH_RESULTS = 5
# Only used when topic keywords were actually found for this job (see
# segment_picker.pick_segments) -- rebalanced so topic relevance gets
# the single largest share, since it's the signal that fixes "picked a
# perfectly fine but off-topic moment." Falls back to the plain
# DENSITY_WEIGHT/ENERGY_WEIGHT split below (unchanged) whenever no
# topic signal is available (local files, failed lookups, movie mode,
# Top 5 -- none of which pass topic_keywords at all).
TOPIC_DENSITY_WEIGHT = 0.3
TOPIC_ENERGY_WEIGHT = 0.3
TOPIC_WEIGHT = 0.4

# --- Top 5 / countdown pipeline (topfive_pipeline.py, workers/countdown_renderer.py) ---
# FIVE. Measured from the video that beat its channel by ~6x: five
# clips inside 17.8s. Three was chosen when the trim floor below was
# still 3.5s and five clips looked impossible; the floor was the wrong
# number, not the clip count. See docs/ranking-short-format.
TOPFIVE_CLIP_COUNT = 5
# A real min/max range (like CLIP_MIN/MAX_SECONDS above), NOT a fixed
# length -- source videos here are most likely clip-compilation videos,
# where individual moments are naturally different lengths already, so
# forcing every one to an identical fixed duration just chops real
# moments short or pads them past where they actually end. Letting
# segment_picker's density/energy/pause-aware growth (see
# workers/segment_picker.py) pick each moment's own natural length is
# both more accurate AND why this can safely fluctuate per clip -- no
# separate title-card segments eat into the budget either (this
# pipeline no longer uses any -- see countdown_renderer.
# overlay_countdown_hud), so TOPFIVE_CLIP_COUNT * TOPFIVE_CLIP_MAX_SECONDS
# is the true worst-case total.
# Measured clip lengths: 5.100 / 3.133 / 2.700 / 3.767 / 3.100 s.
TOPFIVE_CLIP_MIN_SECONDS = 2.5
TOPFIVE_CLIP_MAX_SECONDS = 5
# ACTUALLY ENFORCED now (see topfive_pipeline._fit_total_budget) -- it
# was previously just a comment describing a worst case, and real jobs
# hit that worst case: five 15s moments = a 75s "short". Clips are
# scaled proportionally to fit this, never capped to a fixed length, so
# per-moment variation survives.
#
# 21s, down from 42. MEASURED, not guessed: the channel's own analytics
# show ~21s of absolute attention regardless of video length -- 31s
# videos averaged 20.7s watched at 68% AVP, 41s videos averaged 21.4s
# watched at 58.6% AVP. Running longer bought under a second of extra
# watch time and cost ~9 points of average view percentage. The
# reference channel (AuraShorts, 1.37M subs) posts at a 21s median and
# never exceeds 23s.
TOPFIVE_MAX_TOTAL_SECONDS = 21
# Never trim a moment below this -- past it a clip stops reading as a
# moment at all, however tight the budget.
# 2.7, matching the shortest clip in the reference edit. At 3.5 this
# floor sat ABOVE the reference's mean clip length (3.56s), so real
# pacing was unreachable.
TOPFIVE_CLIP_TRIM_FLOOR_SECONDS = 2.7
# Where a trimmed clip's payoff should sit inside the surviving window:
# 0.7 = 70% through, so the moment keeps its lead-in and lands with a
# short beat after the hit rather than cutting dead on it.
# Only consulted when trimming is actually needed AND a peak was found
# -- see topfive_pipeline._fit_total_budget.
TOPFIVE_PEAK_POSITION_RATIO = 0.7

# --- Semi-automated ranking pipeline (ranking_pipeline.py) ---
# Seconds of fade from black at the very start. 0 disables.
#
# OFF, and the reasoning that put it here was wrong. It was added on the
# theory that a beat of black lets the opening frame register. Measured
# across five uploads, the fade carries NO signal at all -- first-15-
# frame luminance ramps:
#
#   parkour      15,000 views   FADE  23 -> 117
#   dad reflexes 14,000 views   none 109 -> 102
#   supermarket   1,800 views   FADE  24 -> 115
#   bowling       1,700 views   FADE  25 -> 108
#   skateboard    1,400 views   FADE  16 -> 155
#
# The best video on the channel fades in almost identically to the worst
# three. So this is not why anything flopped and turning it off is not a
# fix. It is off because it spends 0.35s of an 18s video -- 2% of the
# runtime, at the exact moment the viewer decides to swipe -- to buy
# something that has never been shown to exist. Removing an unpaid-for
# cost, not applying a remedy. Set back to 0.35 to compare in motion.
RANKING_INTRO_FADE_SECONDS = 0.0
# The centre-slam name card. OFF: it was built from a different
# channel's videos, and the measured reference keeps its label beside
# the rung instead. Flip to True to compare them in motion.
RANKING_SHOW_NAME_POP = False

# --- Rank ladder geometry (cta-video/src/RankingAuto.tsx) ---
# MEASURED, not chosen. The reference CapCut project puts rank 1 at
# normalised y +0.256 and rank 5 at -0.443, which on a 1920-tall frame
# is 714px -> 1385px: rungs 168px apart, with the block as a whole
# sitting just below the vertical centre rather than in the upper
# third. The first version of RankingAuto stacked five 48px numbers
# from y=210 with an 18px gap, so the ladder ended around y=520 -- top
# quarter, small, and reading as page furniture instead of the thing
# the viewer is waiting on.
#
# CENTER_Y is a FRACTION of frame height for the ladder's midpoint, so
# a top-3 or top-7 job stays balanced without new numbers here. PITCH
# is the distance between rung centres, which is what the measurement
# actually pins down -- deriving spacing from font size plus a gap
# makes the rungs move every time the size is nudged.
#
# REVISED against the OTHER winner. The numbers above came from the
# 0822 CapCut project (dad reflexes, 14,475 views), whose ladder is
# font_size 15. The 0824 project (parkour, 15,524 views -- the better
# performer) uses font_size 20 for the same element, ~33% larger, with
# rungs 200px apart spanning almost the full frame height. Both beat
# the channel; the bigger one beat it by more, and the pipeline's own
# first upload (0826, skateboard, 1,418 views) was the SMALLEST of the
# four at a 48px equivalent. Sizing to the larger winner.
#
# CapCut font_size -> CSS px on a 1080-wide canvas is ~4.8x, measured
# off rendered frames: size 20 gives a ~70px digit cap height, which is
# a ~96px font. Labels sit at 0.75x the number, the same ratio CapCut's
# 15-against-20 produces -- the old 0.5x made them unreadable on a
# phone over busy footage.
RANKING_LADDER_FONT_SIZE = 96
RANKING_LADDER_PITCH = 200
RANKING_LADDER_LABEL_FONT_SIZE = 72
RANKING_LADDER_LEFT = 40
RANKING_LADDER_CENTER_Y = 0.546

# Title bar. Both winners set their title INSIDE the frame in stroked
# white with no backing plate; RankingAuto drew it at 46px over a
# near-opaque black gradient, which costs ~90px of picture at the top
# of every frame and reads as a letterbox. Stroke instead of a plate.
RANKING_TITLE_FONT_SIZE = 76
RANKING_TITLE_TOP = 120

# --- Pacing curve (ranking_pipeline._fit_budget_curve) ---
# MEASURED off the three uploads that have YouTube retention data.
# Retention loss per clip, against each project's real cut timings:
#
#   parkour   12,015 views   5.13 1.74 3.50 1.73 2.53 3.20   tail mean 2.54s
#   dad refl  11,356 views   5.10 3.13 2.70 3.77 3.10        tail mean 3.18s
#   supermkt   1,407 views   5.00 3.80 3.80 4.47 2.80        tail mean 3.72s
#
# Two things fall out of the per-clip numbers. First, all three open
# with a ~5s clip and lose 25-31% during it no matter what -- that cost
# is the price of admission, not a defect. Second, CLIP 2 IS THE KILL
# ZONE: every video bleeds at 7-9% per second through it, roughly
# double the rate of any later clip, and the loss is therefore close to
# proportional to how long clip 2 runs. Parkour lost 12.4% there
# because its clip 2 is 1.74s; supermarket lost 29.3% because its clip
# 2 is 3.80s. After ~9 seconds the rate settles to 1.4-2.5%/s and
# length stops mattering much.
#
# So: spend seconds LATE, not early. A long opener, then sprint, then
# relax once the audience has committed.
#
# CAVEAT: three videos. The tail-mean ordering matches the view
# ordering perfectly, which on n=3 is as likely to be luck as law. The
# per-second loss rates are the sturdier part of this -- they are
# consistent across all three and are what the curve is built on.
# Updated from Oct 2026 viral CapCut drafts (1004 Volcano Drops 38.07s,
# 1018 Mario Kart 19.93s, 0929 Volcano 43.43s): natural clip breathing
# room with Rank #1 always longest, instead of crushing to 18s.
RANKING_TOTAL_SECONDS = 34.0
# The opener. Both winners run 5.1s here and it is the one length all
# three agree on.
RANKING_FIRST_CLIP_SECONDS = 5.5
# Parkour's clips 2 and 4 are 1.73s -- BELOW the old 2.5s minimum and
# 2.7s trim floor, which means the pipeline could not have produced
# the best-performing edit on the channel. That was the bug.
RANKING_CLIP_MIN_SECONDS = 3.0
RANKING_CLIP_TRIM_FLOOR_SECONDS = 2.8
# Clip 2's share of what an average tail clip gets. Measured as each
# video's clip-2 length over its own tail mean:
#     parkour  1.74 / 2.54 = 0.68   <- the winner, the only one under 1
#     dad refl 3.13 / 3.18 = 0.98
#     supermkt 3.80 / 3.72 = 1.02
# Set to parkour's ratio. Deliberately NOT a full per-position weight
# table: parkour's tail runs 1.74, 3.50, 1.73, 2.53, 3.20, which is
# variety rather than a ramp, and fitting a five-point curve to one
# video would be inventing precision the data does not contain. The
# clip-2 discount is the one position the loss rates justify singling
# out. 1.0 disables it.
RANKING_SECOND_CLIP_RATIO = 0.88

# Refuse a job that uses one TikTok account for more than one rank --
# see workers/clip_uploader.py for why perceptual hashing misses this.
# Set False to allow it through with a warning in the job log instead.
RANKING_BLOCK_REPEAT_UPLOADER = False

# --- Topic scout (workers/competitor_scout.py) ---
# Reference channels to mine for subjects. AuraShorts 67 is the format
# this channel was modelled on and every one of its titles is literally
# "Ranking <adjective> <subject> Moments", which makes topic extraction
# trivial and the comparison fair. Seeds the list; the app writes its
# own copy to data/content_jobs/competitor_channels.json once edited,
# and that copy wins from then on.
COMPETITOR_CHANNELS = ["@AuraShorts67"]
# Your channel, so a subject you have already covered stops being a
# "gap". Set to "" to disable the filter and just rank their catalogue.
COMPETITOR_OWN_CHANNEL = "@TheCliplessVault"
COMPETITOR_FETCH_LIMIT = 60
# A full refresh is one yt-dlp call per channel, ~10-20s each, so the
# panel serves the cache and only refetches on demand or after this.
COMPETITOR_CACHE_SECONDS = 60 * 60 * 6
# Drop one-word-after-filtering topics: "ranking best moments" reduces
# to nothing useful, and a single generic noun is not a video idea.
COMPETITOR_MIN_TOPIC_WORDS = 1

# --- Clip scout (workers/clip_scout.py) ---
# Reads the COMMENTS on already-viral ranking shorts to find which clip
# an audience actually reacted to. This is the step that produced the
# channel's best swipe-away rate (16.5% against a previous best of
# 24.6%) and it is the one signal here that is not a proxy -- every
# pixel heuristic tried on this channel was weaker.
CLIP_SCOUT_SEARCH_RESULTS = 20
# Each mined video is its own yt-dlp request (~8-15s), so this is the
# main cost knob. Three is enough to see agreement between videos.
CLIP_SCOUT_VIDEOS_TO_MINE = 3
CLIP_SCOUT_MAX_COMMENTS = 60
# Below this the comments are too thin to weigh, and a video that did
# not travel is not evidence of anything.
CLIP_SCOUT_MIN_VIEWS = 100_000

# --- Branded outro trimming (workers/end_card_trimmer.py) ---
# Reddit clips are frequently TikTok/Instagram reposts that carry the
# platform's end card (handle + logo on a near-still frame). Detected
# by stillness rather than by recognising any particular logo, so it
# keeps working when a platform restyles its outro.
ENABLE_END_CARD_TRIM = True
# Only the tail is inspected -- an outro is at the end by definition,
# and a still stretch mid-clip is content, not an outro.
END_CARD_MAX_SECONDS = 6.0
# Mean per-pixel frame-to-frame change (0-255) below which a frame
# counts as "not moving". Small but non-zero: even a still card has
# compression noise.
# Mean frame-to-frame pixel change (0-255) at or below which a frame
# counts as "not moving at all". This is deliberately near ZERO, not
# merely "low": measured across 118 real clips, genuine footage never
# drops below ~0.17 even on a locked-off security camera in near
# darkness, because sensor and compression noise keep every frame
# slightly different. A rendered end card is the same image repeated,
# so it measures 0.00. A merely-low threshold (this was 1.4) sits
# INSIDE the noise floor and trims real footage -- verified doing
# exactly that on static-camera and dark clips.
END_CARD_STILLNESS_THRESHOLD = 0.10
# An end card is CUT to, not settled into, so the change at its first
# frame is large. Requiring that spike separates a card from footage
# that merely happens to end on a held shot.
END_CARD_CUT_SPIKE = 3.0
# Ignore a still stretch shorter than this -- that is footage settling,
# not a card worth cutting.
END_CARD_MIN_SECONDS = 0.8
END_CARD_SAMPLE_FPS = 6

# Zoom for the blurred-letterbox render (workers/clipper.py's
# _build_blurred_letterbox_video): 1.0 = the original "show the full
# frame, nothing cropped" behavior; higher fills more of the vertical
# frame (less blurred padding, bigger/punchier subject) by cropping in
# on the sides. workers/zoom_agent.py picks the actual per-clip zoom,
# up to this cap, by checking every sampled frame's detected face stays
# safely inside the crop -- see that module for why a fixed zoom for
# every clip risks cropping someone out of frame entirely.
TOPFIVE_ZOOM_MAX = 2.2
TOPFIVE_ZOOM_CANDIDATES = [1.0, 1.15, 1.3, 1.5, 1.75, 2.0, TOPFIVE_ZOOM_MAX]
# Faces smaller than this fraction of the frame WIDTH are treated as
# background (a crowd in a grandstand, passers-by) rather than the
# subject. Without it, zoom_agent framed a motorsport crash around a
# spectator's head in the stands -- observed on a real job, not
# hypothetical. face_tracker's detector floor is minSize=(60,60), only
# ~5.5% of a 1080-wide frame, so it reports faces far too small to be
# what the clip is actually about.
TOPFIVE_MIN_SUBJECT_FACE_RATIO = 0.09
# When no subject-sized face exists (action footage, animals, gameplay)
# zoom_agent frames on MOTION instead. This is the fraction of total
# detected motion that must stay inside the crop -- lower allows a
# tighter zoom at the risk of clipping part of the action.
TOPFIVE_MOTION_KEEP_RATIO = 0.80

# --- Multi-source clip sourcing (workers/youtube_search.py) ---
# How many DISTINCT source videos a topfive job pulls from. 1 restores
# the old behavior (every ranked moment cut from one compilation, which
# made "Top 5" entries all look alike). Each extra source costs another
# download + transcription pass, so this trades runtime for variety.
TOPFIVE_SOURCE_VIDEO_COUNT = 5
# Hard cap on how many of the final ranked moments may come from the
# same source video -- the actual variety guarantee. Without it, one
# video with several strong moments could still supply the whole list.
TOPFIVE_MAX_CLIPS_PER_SOURCE = 2
# Differently-phrased searches surface genuinely different videos;
# paging one query mostly returns more of the same. "{topic}" is
# substituted in.
# Minimum 0-10 relevance a candidate source must score (see
# workers/topic_meaning_agent.py) to be downloaded.
#
# WHY 5 AND NOT 6: the model reserves 10/10 for titles phrased the way
# it expects and hedges to 5 ("plausible, can't tell") for titles that
# describe the identical footage in ordinary words -- it is judging
# familiarity of phrasing, not content. At 6 that discarded genuinely
# correct sources ("Camera guy nearly hit by flying tire at rally"
# scored 5), shrinking the candidate pool until the pipeline came up
# short and fell back.
#
# 5 is only safe BECAUSE TOPFIVE_TITLE_BLOCKLIST now rejects the
# dangerous cases deterministically. Before it existed this threshold
# was doing double duty -- keeping out both off-topic AND wrong-medium
# videos -- so it had to be strict. Now the score only has to catch
# plain topic mismatch, and a recap/animation/fatal title is refused
# regardless of what it scores.
TOPFIVE_MIN_RELEVANCE_SCORE = 5
# Minimum SOURCE height. Footage below this is visibly soft once
# cropped to 9:16 and scaled up to OUTPUT_HEIGHT -- a real job pulled
# in old broadcast motorsport coverage that was topically perfect and
# looked worse than anything it was competing against. Relevance says
# nothing about how a video will actually LOOK.
TOPFIVE_MIN_SOURCE_HEIGHT = 720
# Hard title rejection, independent of the LLM's relevance score.
# Recap/animation channels title their videos in a recognisable way,
# and they match the SUBJECT well enough to score highly -- a real job
# pulled in "Luckiest Cave Divers Who Escaped Death by a Miracle", an
# animated retelling of a fatal accident. Cheap, deterministic, and
# does not depend on the model noticing the medium.
TOPFIVE_TITLE_BLOCKLIST = [
    "animation", "animated", "cartoon", "reenact", "re-enact",
    "documentary", "explained", "the story of", "what really happened",
    "escaped death", "died", "death of", "tragedy", "fatal", "killed",
    "last moments", "final moments",
]

# --- Reddit clip sourcing (workers/reddit_source.py) ---
# Preferred over YouTube for this format: Reddit carries natively
# VERTICAL phone footage, one moment per post, so there is no
# letterboxing from cropping 16:9 and no long download+transcribe pass
# to find the good part. Tested alternatives that do NOT work: TikTok
# (yt-dlp blocked), Instagram (extractor fails), Reddit's JSON API (403,
# OAuth required), YouTube short-video search (returns landscape).
ENABLE_REDDIT_SOURCING = True
# RSS is the only public, unauthenticated Reddit surface left.
REDDIT_SORTS = ["top", "hot"]
# Browse a subreddit's own top posts as a real sourcing phase, not just
# a last resort when search returned literally nothing.
#
# WHY: find_clips was built around "SEARCH, not browse", on the
# reasoning that r/nextfuckinglevel's top posts are impressive but not
# necessarily the requested subject. That holds for a SPECIFIC subject
# ("people saving animals"). It is backwards for a GENRE topic, because
# r/nextfuckinglevel sorted by top IS "like a boss moments" -- the
# entire community is that genre. Searching inside it for "like a boss"
# narrows for no reason, and a live run got 0 posts from r/PublicFreakout
# doing exactly that.
#
# Browsing returns ~25 posts for one request and essentially never
# returns nothing. The LLM relevance gate downstream still rejects
# anything off-genre, so browse-then-filter is strictly more robust than
# search-then-filter: search can come back empty, browse cannot.
ENABLE_SUBREDDIT_BROWSE = True
# How many subreddits to browse when the targeted search came up short.
REDDIT_MAX_SUBREDDIT_BROWSES = 4
REDDIT_POSTS_PER_SUBREDDIT = 25
REDDIT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
# Reddit 429s aggressively on back-to-back RSS fetches. Spacing them is
# what keeps validation honest -- see reddit_source._throttle.
REDDIT_REQUEST_DELAY_SECONDS = 6.0
# Four, not two. A live run had THREE of its six subreddit searches
# rejected with HTTP 429 -- including r/nextfuckinglevel and
# r/instant_regret, the two best video communities in the list -- and
# gave up on each after two attempts. Reddit throttles harder when
# another subsystem (podcast_scout's research_agent) is querying it at
# the same time, and _throttle only spaces requests inside this module.
REDDIT_MAX_RETRIES = 4
# Phone footage is commonly 720x1280; 480 keeps decent 640x480-class
# uploads while dropping the 360p ones that look bad scaled up.
REDDIT_MIN_CLIP_HEIGHT = 480
REDDIT_MIN_CLIP_SECONDS = 4
REDDIT_MAX_CLIP_SECONDS = 60
# Used when the LLM's suggestions all fail validation -- broad, real
# communities that reliably carry short vertical clips.
# Minimum 0-10 title relevance for a Reddit post (scored by
# topic_meaning_agent against what the topic MEANS). Browsing a
# subreddit's top posts produced clips that were impressive but
# unrelated to the requested topic -- this is the gate that fixes that.
# 5 rather than 6 for the same reason as TOPFIVE_MIN_RELEVANCE_SCORE
# above: the model under-scores plainly-worded but correct titles, and
# REDDIT_TITLE_BLOCKLIST handles the unusable ones deterministically.
REDDIT_MIN_RELEVANCE_SCORE = 5
# Score given to a title the relevance model did not return a line for.
#
# This was 10 -- "unscored means keep it". But callers SORT by this
# number and take the best few, so an unscored title got the maximum
# rank and jumped ahead of everything the model had actually endorsed.
# A live "skateboard fails" job opened on a burning building and a
# volcano, both sitting at 10/10 because nothing scored them.
#
# 5 is the prompt's own "plausibly, can't tell from the title alone"
# value and equals the accept threshold above, so unscored titles are
# still KEPT -- they just can't outrank a deliberate high score.
UNSCORED_SCORE = 5
# How many differently-phrased searches to run per job.
REDDIT_MAX_SEARCH_QUERIES = 4
# How many subreddits to search inside before giving up. Tried in
# preference order (LLM suggestions first, curated fallbacks after) and
# stopped early once enough video candidates are pooled, so this is a
# ceiling on the bad case, not a cost paid every job.
REDDIT_MAX_SUBREDDIT_SEARCHES = 6
# Variety guarantee: no single community supplies the whole countdown.
REDDIT_MAX_CLIPS_PER_SUBREDDIT = 2
# Site-wide search returns text and link posts too (a news article
# turned up in testing). Cheap title-level rejection before spending a
# network probe on something that was never video.
REDDIT_TITLE_BLOCKLIST = ["[serious]", "discussion", "megathread", "ama", "[oc] art"]

# --- Source tiers (workers/clip_sourcer.py) ---
# Best first. "tiktok" is listed for intent only -- clip_sourcer filters
# it out because retrieval isn't solved (see reddit_source.py's
# docstring for what was tested). Reordering this reorders which tier
# fills a countdown first; it is NOT a scoring weight, because the
# tiers' scores are on different scales and are never compared to each
# other.
TOPFIVE_TIER_ORDER = ["reddit", "tiktok", "youtube"]

# --- Clip dedupe (workers/clip_dedupe.py) ---
# Re-running a proven format against the same subreddits with the same
# queries returns overlapping posts by construction. Without this, the
# second and third run of a format ship footage the first one already
# used -- which is the single most legible "content farm" tell there is.
ENABLE_CLIP_DEDUPE = True
# Frames sampled per clip for the perceptual signature. Eight is enough
# to separate different clips while staying cheap; the whole signature
# is 8 * 256 = 2048 bits.
DEDUPE_FRAME_COUNT = 8
# Frames are pulled at this rate and then evenly subsampled down to
# DEDUPE_FRAME_COUNT. Sampling the decoded stream rather than seeking
# DEDUPE_FRAME_COUNT times is one ffmpeg call instead of eight.
DEDUPE_SAMPLE_FPS = 4
# Each sampled frame is reduced to this square before thresholding.
DEDUPE_FRAME_EDGE = 16
# Fraction of the 2048 bits that may differ and still count as the same
# clip. Re-encodes and requantisation of identical footage land in the
# low single-digit percents; genuinely different clips sit near 50%.
# 0.12 leaves headroom for recompression without merging distinct
# moments.
DEDUPE_MAX_HAMMING_RATIO = 0.12
# Only compare against clips used within this window. A clip reused six
# months later is not the problem this gate exists for, and an unbounded
# comparison set grows without limit.
DEDUPE_LOOKBACK_SECONDS = 60 * 60 * 24 * 90  # 90 days
# Ask the sourcing layer for this many extra candidates so clips
# rejected as duplicates AFTER download don't leave the countdown short.
DEDUPE_OVERFETCH = 4
REDDIT_FALLBACK_SUBREDDITS = ["nextfuckinglevel", "PublicFreakout", "instant_regret", "Whatcouldgowrong"]
# How many of REDDIT_MAX_SUBREDDIT_SEARCHES are held for the curated
# list above, no matter how many subreddits the LLM suggests.
#
# MEASURED FAILURE this fixes: a job for "like a boss moments" got six
# LLM suggestions (DontTryThisAtHome, LifeHacks, ExplainLikeImFive,
# Overpowered, Impressive, CleverGIFS) and REDDIT_MAX_SUBREDDIT_SEARCHES
# is six -- so the search budget was gone before r/nextfuckinglevel or
# r/PublicFreakout, which sat at positions 7 and 8 of the resolved list,
# were ever queried. Every one of those six was a text or image
# community; the job found zero videos and errored.
#
# The suggestions still go first (they are genuinely better when the
# topic is specific -- r/AnimalRescue for a rescue topic), they just no
# longer get to spend the whole budget.
REDDIT_RESERVED_FALLBACK_SLOTS = 3
# Words that belong to the RANKING TITLE TEMPLATE rather than to the
# footage, stripped before a topic is used as a search query.
#
# MEASURED FAILURE this fixes: the topic "like a boss moments" was
# searched verbatim. "Moments" comes from this pipeline's own title
# shape ("Ranking [Adjective] [Noun] Moments" -- see
# topfive_pipeline._title_parts); no human titles a Reddit clip with it.
# So the primary query carried a word that could only ever reduce the
# match, in every single subreddit search. "like a boss moments"
# searches for "like a boss".
#
# Kept OUT of this list on purpose: "fails", "wins", "reactions" and
# similar. Those read like template words but people really do title
# posts with them ("epic fails"), so stripping them would lose signal.
TOPIC_FILLER_WORDS = {
    "moment", "moments", "clip", "clips", "video", "videos",
    "best", "worst", "funniest", "funny", "craziest", "crazy",
    "wildest", "wild", "insane", "greatest", "most", "epic",
    "top", "ranking", "ranked", "rank", "compilation", "comp", "ever",
}
# NOTE: "{topic} compilation" is deliberately NOT first, and no longer
# the dominant phrasing. Compilation uploads are by nature re-encoded
# copies of someone else's clips -- exactly the recycled, degraded
# footage the quality gate above then has to reject. The tutorial this
# format is modelled on says to source raw clips, not compilations.
TOPFIVE_SEARCH_QUERY_VARIANTS = [
    "{topic}",
    "{topic} moments",
    "best {topic}",
    "{topic} 4k",
    "{topic} compilation",
]
# Extra clearance required on each side of a detected face, as a
# fraction of the SOURCE frame's width -- keeps the chosen zoom from
# cropping right up against a face's edge even when it's technically
# "inside" the window.
TOPFIVE_ZOOM_FACE_MARGIN = 0.06

# Source-video candidate filtering (workers/youtube_search.py): the search
# used to blindly take the #1 hit, which was sometimes a YouTube Short or a
# vertical repost of a compilation -- already edited to 9:16 with a
# blurred/zoomed background filling the sides. clipper.render_clip crops a
# 9:16 window from whatever it's given; when the source is already close to
# 9:16 there's no room left to crop past that pre-baked blur border, so it
# rides straight through into the final Top 5 clip. Checking a few
# candidates' real duration+dimensions and picking the first genuine
# landscape one fixes this at the source.
TOPFIVE_SEARCH_CANDIDATE_COUNT = 5
TOPFIVE_SEARCH_MIN_DURATION_SECONDS = 90  # Shorts are capped at ~60s; real compilations never are

# Persistent on-screen HUD: a 3-line title ("TOP {n}" / topic (highlighted) /
# "MOMENTS") plus a left-side countdown list, both burned onto every
# segment throughout the whole video (not just an intro). Colors tuned
# to match a real "Ranking Top 5 ___ Moments" short: "TOP {n}" in
# yellow, the topic in blue, "MOMENTS" in white.
TOPFIVE_TITLE_RANK_LABEL_COLOR = "0xFFD11A"  # "TOP {n}" line -- yellow
TOPFIVE_TITLE_HIGHLIGHT_COLOR = "0x1AA7FF"  # the topic word's color, e.g. "FALLING" in blue
TOPFIVE_TITLE_NORMAL_COLOR = "white"  # "MOMENTS" line
TOPFIVE_RANK_COLORS = ["0xFF3B1A", "0xFF8C1A", "0xFFD11A", "white", "0xAAAAAA"]  # index 0 = rank 1 (best) .. 4 = rank 5
TOPFIVE_RANK_ACTIVE_FONTSIZE = 130
TOPFIVE_RANK_INACTIVE_FONTSIZE = 64
# Dedicated font list for the Top 5 HUD (title + countdown numbers) --
# separate from WINDOWS_FONT_CANDIDATES below so this doesn't also
# change movie mode's title font. These are heavy/condensed display
# faces already installed system-wide, picked to match the thick,
# all-caps look of real ranking-video templates -- no download needed.
TOPFIVE_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\Montserrat-Black.ttf",
    r"C:\Windows\Fonts\ariblk.ttf",
    r"C:\Windows\Fonts\impact.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
]

# Zoomed-out "blurred letterbox" render style for topfive clips
# (workers/clipper.py render_clip(..., blurred_letterbox=True)): the
# FULL source frame is shown (fit to width, nothing cropped away) with
# a blurred/darkened, cropped-to-fill copy of the same frame behind it
# filling the empty top/bottom space, instead of face-tracked crop-fill.
TOPFIVE_LETTERBOX_BLUR_SIGMA = 25
TOPFIVE_LETTERBOX_DARKEN = 0.35  # 0 = no darkening, 1 = fully black

# Background music for topfive clips always uses this vibe/folder
# directly (skips the LLM vibe classification other clip modes use) --
# these videos are meant to have a consistent soundtrack style, not a
# per-clip vibe match. Put your own licensed/owned audio file(s) in
# backend/music/<this folder name>/ (MUSIC_LIBRARY_DIR below).
# "Energetic", not "Aphex Twin": the countdown format is fast gag
# footage (fails, pranks, challenges) and wants drive under it. Aphex
# Twin is a mood piece -- it reads as ambient/uneasy against clips that
# are supposed to land as funny.
# BACK TO Aphex Twin. This was switched to "Energetic" on the theory
# that Aphex Twin is a mood mismatch for gag footage. The reference
# video's bed is QKThr.mp3 -- Aphex Twin -- sitting at 4% volume under
# full-volume source audio, and it is the best-performing upload on
# its channel. Sad piano under chaos is a meme register, not a
# mismatch. The original value was correct.
TOPFIVE_MUSIC_VIBE = "Aphex Twin"

# --- movie mode ---
WINDOWS_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
]
MOVIE_MIN_BAR_FRACTION = 0.14
MOVIE_CLIP_SECONDS = 60  # deprecated, unused by the pipeline
MOVIE_BAR_SHRINK = 0.5

# --- movie-mode SCENE-AWARE clip picking ---
MOVIE_SCENE_MIN_SECONDS = 30
MOVIE_SCENE_MAX_SECONDS = 58  # hard Shorts-safety ceiling
SCENE_CUT_THRESHOLD = 0.4
SCENE_PAUSE_MIN_GAP = 0.6
SCENE_BOUNDARY_MATCH_TOLERANCE = 1.5

# --- caption styling ---
CAPTION_FONT_CANDIDATES = [
    str(BASE_DIR / "backend" / "branding" / "caption_font.ttf"),
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
]
CAPTION_FONT_SIZE = 72
CAPTION_HIGHLIGHT_COLOR = (255, 209, 0)  # vivid yellow
ENABLE_CAPTION_EMPHASIS = True
CAPTION_EMPHASIS_RATIO = 7

# --- B-roll cutaways (mode="podcast_broll") ---
SENTENCE_PAUSE_GAP = 0.5
BROLL_NO_CUTAWAY_ZONE = 2.0
BROLL_MIN_GAP_SECONDS = 6.0  # legacy, unused by current continuous-coverage design
BROLL_MAX_PER_CLIP = 4       # legacy, unused by current continuous-coverage design
BROLL_DURATION = 1.2         # legacy, unused by current continuous-coverage design
BROLL_SOURCE_SKIP_SECONDS = 1.0
BROLL_MAX_ANCHOR_OFFSET_SECONDS = 4.0  # legacy, unused by current continuous-coverage design

# Master on/off switch for B-roll coverage. When False, mode=
# "podcast_broll" jobs render identically to plain "podcast" mode.
ENABLE_BROLL = False

# Title styling (workers/title_image.py)
TITLE_FONT_SIZE = 48
TITLE_HIGHLIGHT_COLOR = (240, 220, 60)
TITLE_NORMAL_COLOR = (255, 255, 255)

LOGO_PATH = Path(__file__).resolve().parent / "branding" / "logo.png"
LOGO_MAX_WIDTH = 160

# --- audio energy config ---
ENERGY_WINDOW_SECONDS = 1.0
DENSITY_WEIGHT = 0.5
ENERGY_WEIGHT = 0.5
# Transient/onset detection (audio_energy.find_transient_peak) uses a
# much finer window than the 1.0s profile above. A 1s window is the
# right resolution for "is this stretch of a podcast loud", but it
# cannot locate an impact inside a 7-second gag clip -- the whole
# payoff fits in one bucket. 50ms resolves the hit itself.
PEAK_WINDOW_SECONDS = 0.05
# A rise must exceed this multiple of the window's median level to count
# as a real onset rather than noise floor wobble. Below it,
# find_transient_peak returns None and callers fall back.
PEAK_MIN_RISE_RATIO = 1.5

# --- face-tracking crop tunables ---
FACE_SAMPLE_INTERVAL = 0.5
FACE_JUMP_THRESHOLD = 0.25
MIN_SHOT_DURATION = 3.0

# --- ffmpeg / output video settings ---
OUTPUT_WIDTH = 1080
OUTPUT_HEIGHT = 1920

# --- Content-generation pipeline ---
CONTENT_DATA_DIR = BASE_DIR / "data" / "content_jobs"
CONTENT_DATA_DIR.mkdir(parents=True, exist_ok=True)

VOICES_DIR = BASE_DIR / "backend" / "voices"
VOICES_DIR.mkdir(parents=True, exist_ok=True)

OLLAMA_URL = "http://localhost:11434/api/generate"
OLLAMA_MODEL = "llama3.1:8b"
# Every topic_meaning_agent caller fails SOFT (a failed relevance score
# becomes "keep everything"), so one transient error quietly disables
# filtering rather than announcing itself. One retry is cheap insurance.
# Titles scored per LLM call. Small on purpose: asked to score 45 at
# once, llama3.1:8b loses count and returns the wrong number of scores.
SCORE_BATCH_SIZE = 12
OLLAMA_MAX_ATTEMPTS = 2
OLLAMA_RETRY_DELAY_SECONDS = 3.0

# NOTE: these fall back to a literal key when the env var isn't set --
# convenient, but means the key lives in this file in plaintext. Worth
# moving to env-var-only (no fallback) and regenerating both keys once
# everything's confirmed working, since this file has been pasted into
# chat multiple times today.
PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY", "TMl8Zvn2ZLLqNQWGr97IlDjmotpi0BmvkhuEamsiqtrwAb72qcHHN8za")
PIXABAY_API_KEY = os.environ.get("PIXABAY_API_KEY", "")

RESEARCH_CANDIDATE_COUNT = 8
SCRIPT_TARGET_WORDS = 130

# --- Speaker diarization ---
TURN_MERGE_GAP_SECONDS = 1.5

# --- B-roll coverage mode (mode="podcast_broll") ---
BROLL_MAX_SEGMENT_SECONDS = 6.0  # legacy, see note above
BROLL_FALLBACK_QUERIES = [
    "podcast microphone",
    "people talking",
    "conversation",
    "city street",
    "hands typing",
    "coffee cup",
]

# --- Giphy (primary B-roll source, workers/giphy_source.py) ---
GIPHY_API_KEY = os.environ.get("GIPHY_API_KEY", "cNhIzDsEyZiL4P7GQXk6s65VZgtsJNY9")
GIPHY_SEARCH_LIMIT = 15
GIPHY_ASSUMED_FPS = 12
GIPHY_WEIGHT_RELEVANCE = 0.5
GIPHY_WEIGHT_DURATION = 0.3
GIPHY_WEIGHT_QUALITY = 0.2
GIPHY_IDEAL_HEIGHT = 480
GIPHY_MIN_RELEVANCE = 0.34
GIPHY_MIN_DURATION = 1.0

BROLL_MAX_SLOWDOWN = 1.5

# --- Enhance title card (workers/clip_enhancer.py) -- reuses the exact
# chained-per-line drawtext-with-box technique already proven in
# workers/countdown_renderer.py's overlay_countdown_hud(), and
# TOPFIVE_FONT_CANDIDATES (the same heavy display font), rather than the
# never-finished title_image.py PNG-overlay path. ---
ENHANCE_TITLE_LINE1_COLOR = "0x22E3F5"   # cyan -- matches Aquamarine's own accent color
ENHANCE_TITLE_LINE2_COLOR = "0xFF3DA6"   # magenta/pink, for the highlighted phrase
ENHANCE_TITLE_CITATION_COLOR = "white"
ENHANCE_TITLE_LINE_FONTSIZE = 46
ENHANCE_TITLE_CITATION_FONTSIZE = 26

# --- ElevenLabs (optional paid TTS engine for the Top 5 pipeline --
# workers/elevenlabs_tts.py). Piper (above) stays the default/free
# engine everywhere; ElevenLabs only runs when a job explicitly opts
# in via voice_engine="elevenlabs", so an unset key here just means
# that option is unavailable rather than breaking anything else. ---
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
# "Adam", a stock premade ElevenLabs voice -- used only if a topfive
# job is created with voice_engine="elevenlabs" but no voice_id.
ELEVENLABS_DEFAULT_VOICE_ID = "pNInz6obpgDQGcFmaJgB"

# --- Background music (workers/music_library.py, workers/music_mixer.py,
# workers/music_vibe_agent.py) ---
# Master switch -- when False, Podcast/Broll clips render with no
# music pass at all.
ENABLE_BACKGROUND_MUSIC = True
# Local folder containing one SUBFOLDER per mood -- see
# MUSIC_VIBE_CATEGORIES below, which must match these folder names
# exactly. Put your own cleared/licensed audio files inside each mood
# subfolder (.mp3, .wav, .m4a, .flac, .ogg).
MUSIC_LIBRARY_DIR = str(BASE_DIR / "backend" / "music")
# The exact set of mood subfolders the LLM is allowed to choose from --
# must match real folder names on disk. "Magic Clients" was excluded
# from your actual folder listing since it doesn't read as a mood
# category the same way the others do -- add it back here (with the
# exact folder name) if it's meant to be a real selectable vibe.
MUSIC_VIBE_CATEGORIES = [
    "Calm",
    "Curious-Interesting",
    "Emotional",
    "Energetic",
    "Funny",
    "Gangster",
    "Happy",
    "Inspiring",
    "Motivation",
    "Sad",
    "Story",
    "Weird-Mysterious",
]
# Used as the fallback vibe when classification fails, and as the
# first fallback if the classified vibe's folder is empty. "Story"
# fits your actual content niche (people talking about stories) better
# than a generic mood would.
MUSIC_DEFAULT_VIBE = "Story"
# Subfolder to try as a last-resort catch-all if BOTH the classified
# vibe and MUSIC_DEFAULT_VIBE come up empty. Matches your "ALL SONGS"
# folder. Set to None/"" to disable this final fallback instead.
MUSIC_CATCHALL_SUBFOLDER = "ALL SONGS"
# How much quieter the music is than the clip's own audio, in dB.
MUSIC_VOLUME_DB = -14
# Fade in/out duration at the very start/end of the music track.
MUSIC_FADE_SECONDS = 1.5

# --- Sound effects (workers/sfx_library.py) ---
# Flat folder (no mood subfolders -- unlike MUSIC_LIBRARY_DIR, these are
# short one-shot hits picked by keyword, not a whole-track mood match).
# Put your own cleared/licensed effects here (.mp3, .wav, .m4a, .flac,
# .ogg); sfx_library.py matches a requested kind (e.g. "whoosh", "pop",
# "ding") against filenames via substring search.
SFX_LIBRARY_DIR = str(BASE_DIR / "backend" / "sfx")
# How loud one-shot SFX play relative to the clip's own audio, in dB.
# Louder than background music (MUSIC_VOLUME_DB) on purpose -- these are
# meant to be heard as a hit, not sit underneath everything else.
SFX_VOLUME_DB = -6
# A transition hit must be a HIT. The library's "whoosh" matches range
# from 0.4s to 11s, and a randomly-picked long one plays from the cut
# well into the middle of the clip -- and over the start of the next.
SFX_MAX_ONESHOT_SECONDS = 2.0

# --- Remotion renderer (workers/remotion_renderer.py) ---
# When True, topfive jobs assemble their final video through the
# Remotion project (freeze-frame + zoom, pull-in transitions, animated
# ladder, SFX hits -- see cta-video/src/RankingAuto.tsx) instead of
# countdown_renderer.py's static ffmpeg HUD burn-in. Set False to fall
# back to the original renderer (no Node/Remotion dependency needed).
# Every rendered clip is normalised to this frame rate (see
# workers/clipper.py). Multi-source jobs pull footage at 24, 25
# and 29.97 fps; one composition cannot honour all three, so
# clips are made uniform at encode time instead.
OUTPUT_FPS = 30

TOPFIVE_USE_REMOTION = True
REMOTION_PROJECT_DIR = str(BASE_DIR / "cta-video")
REMOTION_RANKING_COMPOSITION = "RankingAuto"
# A ~40s vertical render with video layers takes minutes, not seconds --
# this is a runaway guard, not an expected duration.
REMOTION_RENDER_TIMEOUT_SECONDS = 1800

# --- upload_watchdog.py: "this channel hasn't uploaded in a while" alerts ---
# A channel is stale once this many hours pass since its last published
# video (across ANY pipeline type -- see database.get_channel_upload_status's
# docstring for why this is per real channel, not per pipeline).
CHANNEL_ALERT_THRESHOLD_HOURS = 12
# How often the background loop re-checks every channel.
CHANNEL_ALERT_POLL_SECONDS = 900  # 15 min
# Once a channel is flagged stale, don't re-fire the alert again until
# this much time has passed -- still stale after 15 minutes is not new
# information; still stale after another 6 hours is worth a fresh nudge.
CHANNEL_ALERT_REPEAT_HOURS = 6

# --- podcast_scout.py: recommends which source podcast to clip next,
# per destination YouTube channel (one of YOUR OWN authorized publish
# channels), inferred from what's already been published there -- see
# that module's docstring. No manually-typed watchlist. ---
# How many of a channel's most recent uploads to pull for its own
# baseline (average views) -- "deduce from the channel's previous
# posts," per the original ask, rather than judging against some fixed
# global view-count number that means nothing for a small vs. huge
# channel.
PODCAST_SCOUT_BASELINE_VIDEO_COUNT = 15
# Of those, how many of the NEWEST ones actually get scored/surfaced as
# candidates -- older ones in the baseline batch exist only to establish
# what "normal" looks like for this channel.
PODCAST_SCOUT_CANDIDATE_COUNT = 5
# How often the background loop re-checks every destination channel.
PODCAST_SCOUT_POLL_INTERVAL_SECONDS = 3600  # 1 hour
# Recency + velocity + topic-heat weights, summing to 1.0.
PODCAST_SCOUT_RECENCY_WEIGHT = 0.35
PODCAST_SCOUT_VELOCITY_WEIGHT = 0.35
PODCAST_SCOUT_TOPIC_WEIGHT = 0.30
# How many of a destination channel's most recently PUBLISHED clips to
# trace back to their source channel when inferring that destination's
# niche.
PODCAST_SCOUT_HISTORY_LOOKBACK = 20
# Of the source channels found via that trace-back, how many of the
# most-recurring ones to actually track as "this destination's niche."
PODCAST_SCOUT_INFERRED_SOURCE_COUNT = 2
# For a destination channel with NO publish history yet: how many
# results to resolve channels from when searching its one-time
# bootstrap niche (see database.set_podcast_scout_channel_niche).
PODCAST_SCOUT_BOOTSTRAP_SEARCH_COUNT = 5

# --- Channel Replicator (channel_replicator.py, workers/channel_scraper.py,
# workers/channel_niche_agent.py) -- one-shot "analyze any public channel's
# niche/formula" report, distinct from podcast_scout's own-channel-only
# ongoing watch loop. ---
# How many of a channel's most recent uploads to pull for the flat
# breadth pass (title/views/duration, one request, no auth).
CHANNEL_REPLICATOR_VIDEO_BATCH_COUNT = 20
# Of those, how many (the highest-viewed) get a targeted non-flat
# resolve for thumbnail/description/upload date -- same "cheap breadth,
# targeted depth for just the finalists" cost tradeoff as
# PODCAST_SCOUT_CANDIDATE_COUNT above.
CHANNEL_REPLICATOR_DETAIL_COUNT = 8

# --- yt-dlp download quality (workers/yt_dlp_download.py) ---
# Which browser's YouTube login session to borrow for authenticated
# downloads -- fixes YouTube's anonymous-request signature/PO-token 403
# block at the actual root cause (see that module's docstring) instead
# of just working around it with a lower-quality client. Firefox
# specifically, confirmed by direct testing on this machine: Chromium-
# based browsers (Chrome/Brave/Edge) encrypt their cookie store in a
# way yt-dlp currently can't decrypt here even on the latest version
# ("Failed to decrypt with DPAPI" -- a known, unresolved yt-dlp/Windows
# issue, github.com/yt-dlp/yt-dlp/issues/10927). Firefox doesn't use
# that encryption scheme and worked reliably in testing. Requires being
# logged into youtube.com in this browser.
YT_DLP_COOKIES_BROWSER = "firefox"
# yt-dlp now needs an actual JS runtime + challenge-solver script to
# resolve YouTube's current obfuscated format URLs AT ALL -- a separate
# requirement from the 403/cookie story above; without it, formats
# silently go missing (confirmed: "Only images are available for
# download" with no runtime configured). Deno installed via `winget
# install DenoLand.Deno`. PATH lookup first (works once a fresh
# process picks up winget's PATH change); falls back to winget's own
# known install location otherwise, since THIS process's PATH won't
# see that change until restarted.
YT_DLP_DENO_PATH = shutil.which("deno") or str(
    Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "deno.exe"
)
# The JS runtime alone isn't enough -- yt-dlp fetches the actual
# challenge-solving script itself from a "remote component" source on
# first use (then caches it). "ejs:github" pulls it from the yt-dlp-ejs
# GitHub releases, the option yt-dlp's own warning message recommends.
YT_DLP_REMOTE_COMPONENTS = ["ejs:github"]