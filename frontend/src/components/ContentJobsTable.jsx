import { useState } from "react";

const STAGES = ["RESEARCHING", "SCRIPTING", "VOICEOVER", "SOURCING_VISUALS", "ASSEMBLING", "DONE"];
const API_URL = "http://localhost:8000";

const TERMINAL_STATUSES = new Set(["DONE", "ERROR", "STOPPED"]);

function stageIndex(status) {
  return STAGES.indexOf(status);
}

function StatusDot({ status }) {
  if (status === "DONE") return <span className="w-2 h-2 rounded-full bg-signal-done inline-block" />;
  if (status === "ERROR") return <span className="w-2 h-2 rounded-full bg-signal-error inline-block" />;
  if (status === "STOPPED") return <span className="w-2 h-2 rounded-full bg-console-dim inline-block" />;
  return <span className="w-2 h-2 rounded-full bg-tally inline-block tally-dot" />;
}

function PausedBadge() {
  return (
    <span className="text-xs font-mono px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-400 border border-amber-500/30">
      paused
    </span>
  );
}

function ContentJobControls({ job, busyId, setBusyId }) {
  const isTerminal = TERMINAL_STATUSES.has(job.status);
  const isBusy = busyId === job.id;

  async function callControl(action) {
    setBusyId(job.id);
    try {
      const res = await fetch(`${API_URL}/content-jobs/${job.id}/${action}`, { method: "POST" });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        console.error(`[content-jobs] ${action} failed:`, body.detail || res.statusText);
      }
    } finally {
      setBusyId(null);
    }
  }

  if (isTerminal) {
    return <span className="text-console-dim text-xs font-mono">—</span>;
  }

  return (
    <div className="flex gap-2">
      {job.paused ? (
        <button
          onClick={() => callControl("resume")}
          disabled={isBusy}
          className="text-signal-done text-xs font-mono underline hover:brightness-110 disabled:opacity-40 disabled:no-underline"
        >
          resume
        </button>
      ) : (
        <button
          onClick={() => callControl("pause")}
          disabled={isBusy}
          className="text-tally text-xs font-mono underline hover:brightness-110 disabled:opacity-40 disabled:no-underline"
        >
          pause
        </button>
      )}
      <button
        onClick={() => {
          if (window.confirm("Stop this job? This cannot be undone or resumed.")) {
            callControl("stop");
          }
        }}
        disabled={isBusy}
        className="text-signal-error text-xs font-mono underline hover:brightness-110 disabled:opacity-40 disabled:no-underline"
      >
        stop
      </button>
    </div>
  );
}

function ContentPublishForm({ job, onDone, onPublished }) {
  const [title, setTitle] = useState(job.title || "");
  const [description, setDescription] = useState(job.description || "");
  const [hashtags, setHashtags] = useState((job.hashtags || []).join(", "));
  const [submitting, setSubmitting] = useState(false);
  const [autofilling, setAutofilling] = useState(false);
  const [result, setResult] = useState(null);

  async function handleAutofill() {
    setAutofilling(true);
    setResult(null);
    try {
      const res = await fetch(`${API_URL}/content-jobs/${job.id}/autofill-metadata`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
      setTitle(data.title || "");
      setDescription(data.description || "");
      setHashtags((data.hashtags || []).join(", "));
    } catch (err) {
      setResult({ error: `Autofill failed: ${err.message}` });
    } finally {
      setAutofilling(false);
    }
  }

  async function handleSubmit(e) {
    e.preventDefault();
    if (!title.trim() || !description.trim()) {
      setResult({ error: "Title and Description are both required." });
      return;
    }
    setSubmitting(true);
    setResult(null);
    try {
      const res = await fetch(`${API_URL}/content-jobs/${job.id}/publish`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: title.trim(),
          description: description.trim(),
          hashtags: hashtags.split(",").map((h) => h.trim()).filter(Boolean),
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
      setResult(data);
      if (data.youtube?.success) onPublished();
    } catch (err) {
      setResult({ error: err.message });
    } finally {
      setSubmitting(false);
    }
  }

  if (result && !result.error) {
    const youtube = result.youtube;
    return (
      <div className="mt-2 p-2 bg-console-bg rounded text-xs font-mono">
        {youtube?.success ? (
          <p className="text-signal-done">
            Published:{" "}
            <a
              href={`https://youtube.com/shorts/${youtube.id_or_url}`}
              target="_blank"
              rel="noreferrer"
              className="underline text-tally"
            >
              youtube.com/shorts/{youtube.id_or_url}
            </a>
          </p>
        ) : (
          <p className="text-signal-error">YouTube upload failed: {youtube?.error}</p>
        )}
        <button onClick={onDone} className="text-console-dim underline mt-1">
          close
        </button>
      </div>
    );
  }

  return (
    <form onSubmit={handleSubmit} className="mt-2 p-2 bg-console-bg rounded flex flex-col gap-1.5">
      <button
        type="button"
        onClick={handleAutofill}
        disabled={autofilling || submitting}
        title="Ask the local LLM for an optimized title (with hashtags baked in), description, and tags"
        className="self-start px-2 py-1 rounded text-xs font-semibold bg-console-panel border border-tally/50 text-tally hover:brightness-110 disabled:opacity-50"
      >
        {autofilling ? "Finding the perfect title…" : "✨ Autofill title + hashtags"}
      </button>
      <input
        type="text"
        placeholder="Title"
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        className="bg-console-panel border border-console-border rounded px-2 py-1 text-xs font-mono text-console-text placeholder:text-console-dim"
      />
      <textarea
        placeholder="Description"
        value={description}
        onChange={(e) => setDescription(e.target.value)}
        rows={2}
        className="bg-console-panel border border-console-border rounded px-2 py-1 text-xs font-mono text-console-text placeholder:text-console-dim resize-none"
      />
      <input
        type="text"
        placeholder="Hashtags, comma separated"
        value={hashtags}
        onChange={(e) => setHashtags(e.target.value)}
        className="bg-console-panel border border-console-border rounded px-2 py-1 text-xs font-mono text-console-text placeholder:text-console-dim"
      />
      {result?.error && <p className="text-signal-error text-xs">{result.error}</p>}
      <div className="flex gap-2">
        <button
          type="submit"
          disabled={submitting}
          className="px-3 py-1 rounded text-xs font-semibold bg-tally text-console-bg hover:brightness-110 disabled:opacity-50"
        >
          {submitting ? "Publishing… (this can take a while for the actual upload)" : "Publish to YouTube"}
        </button>
        <button type="button" onClick={onDone} className="text-console-dim text-xs underline">
          cancel
        </button>
      </div>
    </form>
  );
}

export default function ContentJobsTable({ jobs, onJobsChanged }) {
  const [busyId, setBusyId] = useState(null);
  const [publishingJobId, setPublishingJobId] = useState(null);

  if (jobs.length === 0) {
    return (
      <p className="text-sm text-console-dim font-mono py-6 text-center border border-dashed border-console-border rounded-md">
        No content jobs yet. Enter a niche prompt above to generate a video.
      </p>
    );
  }

  return (
    <div className="border border-console-border rounded-md overflow-hidden">
      <table className="w-full text-sm">
        <thead>
          <tr className="bg-console-panel text-console-dim text-xs uppercase tracking-wide">
            <th className="text-left font-medium px-3 py-2">Status</th>
            <th className="text-left font-medium px-3 py-2">Title / Prompt</th>
            <th className="text-left font-medium px-3 py-2 w-56">Progress</th>
            <th className="text-left font-medium px-3 py-2">Voice</th>
            <th className="text-left font-medium px-3 py-2">Controls</th>
            <th className="text-left font-medium px-3 py-2">Video</th>
            <th className="text-left font-medium px-3 py-2">Publish</th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => {
            const idx = stageIndex(job.status);
            const isError = job.status === "ERROR";
            const isDone = job.status === "DONE";
            const isPublishing = publishingJobId === job.id;
            return (
              <tr key={job.id} className="border-t border-console-border hover:bg-console-panel/50 align-top">
                <td className="px-3 py-2 align-top">
                  <div className="flex items-center gap-2">
                    <StatusDot status={job.status} />
                    <span className="font-mono text-xs">
                      {job.status}
                    </span>
                    {job.paused && <PausedBadge />}
                  </div>
                  {isError && job.error && (
                    <p className="text-xs text-signal-error/80 font-mono mt-1 max-w-xs">{job.error}</p>
                  )}
                </td>
                <td className="px-3 py-2 align-top max-w-xs">
                  <p className="text-console-text text-xs">{job.title || job.niche_prompt}</p>
                  {isPublishing && (
                    <ContentPublishForm
                      job={job}
                      onDone={() => setPublishingJobId(null)}
                      onPublished={() => onJobsChanged?.()}
                    />
                  )}
                </td>
                <td className="px-3 py-2 align-top">
                  {!isError && (
                    <div className="flex gap-1">
                      {STAGES.map((stage, i) => (
                        <div
                          key={stage}
                          title={stage}
                          className={i <= idx ? "h-1.5 flex-1 rounded-full bg-tally" : "h-1.5 flex-1 rounded-full bg-console-border"}
                        />
                      ))}
                    </div>
                  )}
                </td>
                <td className="px-3 py-2 align-top text-console-dim font-mono text-xs">
                  {job.voice_id}
                </td>
                <td className="px-3 py-2 align-top">
                  <ContentJobControls job={job} busyId={busyId} setBusyId={setBusyId} />
                </td>
                <td className="px-3 py-2 align-top">
                  {isDone ? (
                    <button
                      onClick={() => window.open(API_URL + "/content-jobs/" + job.id + "/video", "_blank")}
                      className="text-tally text-xs font-mono underline hover:brightness-110"
                    >
                      View / download
                    </button>
                  ) : (
                    <span className="text-console-dim text-xs font-mono">—</span>
                  )}
                </td>
                <td className="px-3 py-2 align-top">
                  {job.published_at ? (
                    <a
                      href={`https://youtube.com/shorts/${job.youtube_video_id}`}
                      target="_blank"
                      rel="noreferrer"
                      className="text-signal-done text-xs font-mono underline"
                    >
                      ✓ published
                    </a>
                  ) : isDone ? (
                    <button
                      onClick={() => setPublishingJobId(isPublishing ? null : job.id)}
                      className="text-tally text-xs font-mono underline"
                    >
                      {isPublishing ? "close" : "publish"}
                    </button>
                  ) : (
                    <span className="text-console-dim text-xs font-mono">—</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}