import { useState } from "react";

const API_URL = "http://localhost:8000";

/**
 * Shared by both the Podcast Clipper and Movie Clipper tabs -- `mode`
 * and `placeholder` are the only things that differ between them.
 * Everything downstream (status table, clips panel, publish flow)
 * already works for both since it's keyed off job.mode, not a
 * separate code path.
 */
export default function JobForm({ onJobCreated, mode, placeholder }) {
  const [url, setUrl] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  async function handleSubmit(e) {
    e.preventDefault();
    if (!url.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/jobs`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: url.trim(), mode }),
      });
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        throw new Error(detail.detail || `Request failed (${res.status})`);
      }
      const job = await res.json();
      onJobCreated(job);
      setUrl("");
    } catch (err) {
      setError(err.message);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-2">
      <div className="flex gap-2">
        <input
          type="text"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder={placeholder}
          className="flex-1 bg-console-panel border border-console-border rounded-md px-3 py-2
                     text-sm font-mono text-console-text placeholder:text-console-dim
                     focus:outline-none focus:ring-1 focus:ring-tally focus:border-tally"
        />
        <button
          type="submit"
          disabled={submitting}
          className="px-4 py-2 rounded-md text-sm font-semibold bg-tally text-console-bg
                     hover:brightness-110 disabled:opacity-50 disabled:cursor-not-allowed
                     transition"
        >
          {submitting ? "Queuing…" : "Queue job"}
        </button>
      </div>
      {error && (
        <p className="text-xs font-mono text-signal-error">Couldn't queue job: {error}</p>
      )}
    </form>
  );
}