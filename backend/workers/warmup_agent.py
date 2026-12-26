"""
workers/warmup_agent.py
---------------------------
channel_warmup.py's judgment steps: what daily engagement tasks make
sense for a channel's intended niche, and whether its logged activity
so far looks like enough to call it "warmed up." Same "ask for one
structured JSON response, tolerate preamble/fences, fail soft to a
fixed non-LLM fallback" shape as every other *_agent.py in this
codebase (workers/countdown_agent.py, workers/channel_niche_agent.py).

GROUNDED IN REAL RESEARCH, NOT INVENTED (this revision) -- see
docs/channel_warmup_research.md for the full cited writeup (YouTube's
own Spam/Deceptive Practices policy, YouTube Partner Program
requirements, and a creator-community "warm-up" guide). The numeric
anchors below (15-30 min/day, 5-10 likes, 5-10 subs, ~5 days as a
rough floor) and the two things this app specifically needs to worry
about that a generic "look like a person" checklist wouldn't --
YouTube's own policy explicitly names "automated/synthetic
mass-production" AND "coordinated networks of channels" as violations,
and this app runs an automated pipeline across multiple channels --
all come from that document, not from general reasoning.

HONESTY NOTE (still matters, unchanged): neither this module nor
anything else in this app can see YouTube's actual internal trust/spam
signals -- assess_warmup_progress is a best-effort read on consistency
of logged activity, account-age context, and how many OTHER channels
are being warmed up the same way right now, not a guarantee your
channel won't get flagged. The prompt says so explicitly so the LLM's
own phrasing doesn't overclaim either.
"""

import json
import requests

from config import OLLAMA_URL, OLLAMA_MODEL

# Matches the real anchors in docs/channel_warmup_research.md Section 2
# (inreels.ai's day-1-3 routine), not invented numbers.
_FALLBACK_TASKS = [
    "Watch 15-30 minutes of YouTube content in this niche, ideally from your phone",
    "Like 5-10 videos or Shorts you'd genuinely enjoy",
    "Subscribe to 5-10 channels that genuinely interest you in this niche",
    "Leave a real, specific comment on 1-2 videos (not generic praise)",
]


def _call_ollama(prompt: str) -> str:
    response = requests.post(
        OLLAMA_URL,
        json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
        timeout=120,
    )
    response.raise_for_status()
    return response.json()["response"]


def _extract_json(raw: str, opener: str, closer: str) -> str | None:
    start = raw.find(opener)
    end = raw.rfind(closer)
    if start == -1 or end == -1 or end <= start:
        return None
    return raw[start:end + 1]


def generate_daily_tasks(niche_prompt: str, log, variation_seed: str | None = None) -> list[str]:
    """Returns 4-6 concrete, niche-specific engagement tasks. Falls
    back to a fixed generic list (same shape, no niche awareness) if
    Ollama's unreachable or returns something unusable -- never blocks
    starting/continuing warmup.

    `variation_seed` (e.g. the channel's own id/label) nudges the LLM
    to produce a DIFFERENT-shaped routine per channel even for the
    same niche -- see docs/channel_warmup_research.md: YouTube's own
    policy explicitly flags "coordinated networks of channels" as a
    violation, and clusters of channels with near-identical behavior
    patterns are specifically what gets detected. Two channels both
    warming up in "gaming clips" running the IDENTICAL routine is
    exactly the pattern to avoid, even though each one individually
    would look fine in isolation.
    """
    variation_line = (
        f"Internally use \"{variation_seed}\" only to pick a DIFFERENT structure/wording/specific "
        "numbers than a generic template would give -- running the identical routine across "
        "multiple channels is itself a pattern YouTube can detect. Do NOT mention, quote, or "
        "reference that seed value anywhere in your actual output text.\n"
        if variation_seed else ""
    )
    prompt = f"""You're suggesting a daily YouTube engagement routine for someone
warming up a new channel whose content niche will be: "{niche_prompt}"

The goal: real, manual activity (they do this themselves, nothing
automated) that makes the account look like an ordinary, organic viewer
in this niche BEFORE it starts posting heavily -- not generic YouTube
advice, specific to this niche.

Real reference points to anchor around (from actual creator guidance,
not made up): roughly 15-30 minutes per day of genuine watching,
liking around 5-10 videos, subscribing to around 5-10 channels in the
niche, done from a phone where practical (mobile activity reads as
more organic than desktop). Favor a mix of watching, liking,
subscribing, and a genuine comment on 1-2 videos -- not the exact same
four verbs every single day.
{variation_line}
Write 4-6 short, concrete daily tasks (e.g. "Watch 15-20 minutes of
{{niche}} Shorts on your phone, actually watching the ones that hook
you" or "Subscribe to 3-5 channels in this space that genuinely
interest you"). Each one sentence, imperative, specific to the niche
above -- not generic filler like "be active on YouTube."

Respond with ONLY a valid JSON array of strings, no other text:
["...", "...", ...]"""

    try:
        log(f"[warmup] asking local LLM for a daily task list ({niche_prompt})...")
        raw = _call_ollama(prompt)
    except requests.exceptions.ConnectionError:
        log("[warmup] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- using generic tasks")
        return list(_FALLBACK_TASKS)
    except Exception as e:
        log(f"[warmup] WARNING: Ollama call failed ({e}) -- using generic tasks")
        return list(_FALLBACK_TASKS)

    candidate = _extract_json(raw, "[", "]")
    try:
        if candidate is None:
            raise ValueError("no JSON array found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, list) or not parsed:
            raise ValueError("expected a non-empty JSON array")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[warmup] WARNING: model didn't return usable JSON ({e}) -- using generic tasks")
        return list(_FALLBACK_TASKS)

    tasks = [str(t) for t in parsed if t]
    if not tasks:
        return list(_FALLBACK_TASKS)
    log(f"[warmup] generated {len(tasks)} task(s)")
    return tasks


def infer_niche_from_titles(titles: list[str], log) -> str | None:
    """Best-effort niche auto-detect for channel_warmup.detect(), for a
    channel with real videos already public (channel_scraper.
    fetch_video_batch) but no Aquamarine publish history to read a
    niche_prompt from directly. Deliberately lighter-weight than
    workers/channel_niche_agent.py's full replication analysis -- this
    just needs a short phrase to seed the warmup task-list prompt, not a
    content strategy breakdown. Returns None (never a placeholder
    string) if there's nothing to infer from or the LLM call fails, so
    callers can tell "genuinely nothing to infer" apart from "here's an
    answer.\""""
    if not titles:
        return None
    listing = "\n".join(f'- "{t}"' for t in titles[:20])
    prompt = f"""Here are recent video titles from a YouTube channel:

{listing}

In one short phrase (5-10 words, like you'd type into a search box),
what is this channel's content niche? Respond with ONLY that phrase,
no quotes, no other text."""

    try:
        log("[warmup] asking local LLM to infer niche from video titles...")
        raw = _call_ollama(prompt)
    except requests.exceptions.ConnectionError:
        log("[warmup] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- can't infer niche")
        return None
    except Exception as e:
        log(f"[warmup] WARNING: Ollama call failed ({e}) -- can't infer niche")
        return None

    niche = raw.strip().strip('"').strip()
    if not niche or len(niche) > 200:
        return None
    return niche


def _summarize_days(day_logs: list[dict]) -> dict:
    total_days = len(day_logs)
    fully_done = 0
    partially_done = 0
    for d in day_logs:
        tasks_done = d.get("tasks_done", [])
        if tasks_done and all(tasks_done):
            fully_done += 1
        elif any(tasks_done):
            partially_done += 1

    streak = 0
    for d in reversed(day_logs):
        tasks_done = d.get("tasks_done", [])
        if tasks_done and all(tasks_done):
            streak += 1
        else:
            break

    return {"total_days": total_days, "fully_done": fully_done, "partially_done": partially_done, "streak": streak}


def _heuristic_assessment(summary: dict) -> dict:
    """Used when Ollama's unreachable -- a plain, honest heuristic
    (not pretending to be smarter than it is): consistent activity for
    a while looks "ready," anything thinner is still "warming.\""""
    if summary["total_days"] >= 10 and summary["fully_done"] >= summary["total_days"] * 0.7:
        return {
            "status": "ready",
            "reasoning": f"{summary['fully_done']} of {summary['total_days']} tracked days fully completed "
                         f"(streak: {summary['streak']}) -- consistent enough to look organic.",
            "suggestion": "Keep the same activity level going as you start posting more.",
        }
    return {
        "status": "warming",
        "reasoning": f"Only {summary['fully_done']} of {summary['total_days']} tracked days fully completed so far.",
        "suggestion": "Keep at the daily checklist a while longer before ramping up posting.",
    }


def assess_warmup_progress(channel_label: str, niche_prompt: str, account_age_hint: str | None,
                            day_logs: list[dict], log, other_active_channels_count: int = 0) -> dict:
    """
    `day_logs`: [{"date": "2026-08-01", "tasks_done": [True, False, ...]}, ...],
    chronological.
    `other_active_channels_count`: how many OTHER channels currently have
    warmup running -- see docs/channel_warmup_research.md: YouTube's
    policy names "coordinated networks of channels" as a violation
    distinct from any single channel's own behavior, which matters
    specifically because this app manages multiple channels.

    Returns {"status": "warming"|"ready", "reasoning": "...", "suggestion": "..."}.
    Falls back to a plain heuristic (see _heuristic_assessment) if
    Ollama's unreachable or returns something unusable.
    """
    summary = _summarize_days(day_logs)
    if summary["total_days"] == 0:
        return {
            "status": "warming",
            "reasoning": "No activity logged yet.",
            "suggestion": "Start today's checklist to begin building history.",
        }

    age_text = account_age_hint.strip() if account_age_hint and account_age_hint.strip() else "not provided (assume brand new)"
    days_listing = "\n".join(
        f"- {d['date']}: {sum(1 for x in d.get('tasks_done', []) if x)}/{len(d.get('tasks_done', []))} tasks done"
        for d in day_logs
    )
    other_channels_line = (
        f"\nThis person is also warming up {other_active_channels_count} other channel(s) at the same time -- "
        "if this one's routine looks identical to a typical checklist rather than distinctly its own, flag that "
        "as a real reason for caution regardless of how many days are logged, since a NETWORK of channels "
        "behaving identically is its own detection risk, separate from any one channel's own history.\n"
        if other_active_channels_count > 0 else ""
    )

    prompt = f"""You're assessing whether a YouTube channel's warmup activity looks
sufficient before it starts posting more heavily through an automated
pipeline. This is YOUR best-effort read on consistency and context --
you have no visibility into YouTube's actual internal trust/spam
signals, so don't claim certainty either way. That said, you MUST give
an actual verdict, not hedge forever.

Real reference point (from actual creator guidance, not invented):
roughly 5 days of consistent daily activity is a commonly-cited rough
floor for a brand-new account before its first upload; a well-
established account (years old) needs much less, sometimes none.
Treat that as a MINIMUM floor, not a target -- more consistent history
is better, and thinner/spottier activity needs more time regardless of
day-count. Adjust up or down by the real account age and how
consistent the logged activity actually is. If activity has been
genuinely consistent for a couple of weeks or more and the account
isn't brand new, it is reasonable and EXPECTED to answer "ready" --
don't default to "warming" out of pure caution when the evidence
actually supports readiness.
{other_channels_line}
Channel: "{channel_label}"
Intended content niche: "{niche_prompt}"
Real account age (self-reported by the owner): {age_text}

Daily checklist completion so far ({summary['total_days']} day(s) tracked,
current streak of fully-completed days: {summary['streak']}):
{days_listing}

Judge whether this channel's activity pattern looks like enough
consistent, organic-looking engagement to reasonably start posting more
through the app -- weigh the logged consistency, the real account age,
and (if mentioned above) the multi-channel risk.

Respond with ONLY valid JSON in exactly this shape, no other text:
{{"status": "warming" or "ready", "reasoning": "1-2 sentences, specific
to the numbers above", "suggestion": "1 concrete next step"}}"""

    try:
        log(f"[warmup] asking local LLM to assess warmup progress for \"{channel_label}\"...")
        raw = _call_ollama(prompt)
    except requests.exceptions.ConnectionError:
        log("[warmup] WARNING: couldn't reach Ollama (is `ollama serve` running?) -- using heuristic assessment")
        return _heuristic_assessment(summary)
    except Exception as e:
        log(f"[warmup] WARNING: Ollama call failed ({e}) -- using heuristic assessment")
        return _heuristic_assessment(summary)

    candidate = _extract_json(raw, "{", "}")
    try:
        if candidate is None:
            raise ValueError("no JSON object found in response")
        parsed = json.loads(candidate)
        if not isinstance(parsed, dict):
            raise ValueError("extracted value was not a JSON object")
        status = str(parsed.get("status", "")).strip().lower()
        if status not in ("warming", "ready"):
            raise ValueError(f"unexpected status {status!r}")
    except (json.JSONDecodeError, ValueError) as e:
        log(f"[warmup] WARNING: model didn't return usable JSON ({e}) -- using heuristic assessment")
        return _heuristic_assessment(summary)

    result = {
        "status": status,
        "reasoning": str(parsed.get("reasoning") or ""),
        "suggestion": str(parsed.get("suggestion") or ""),
    }
    log(f"[warmup] assessment: {result['status']}")
    return result
