import { useEffect, useState } from "react";

const API_URL = "http://localhost:8000";

function PublishForm({ jobId, clip, onDone }) {
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [hashtags, setHashtags] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState(null);

  async function handleSubmit(e) {
    e.preventDefault();
    if (!title.trim() || !description.trim()) {
      setResult({ error: "Title and Description are both required." });
      return;
    }
    setSubmitting(true);
    setResult(null);
    try {
      const res = await fetch(`${API_URL}/jobs/${jobId}/clips/${clip.id}/publish`, {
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
        placeholder="Hashtags, comma separated (e.g. gaming, funny)"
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

export default function ClipsPanel({ jobId }) {
  const [clips, setClips] = useState([]);
  const [loading, setLoading] = useState(true);
  const [publishingClipId, setPublishingClipId] = useState(null);

  useEffect(() => {
    fetch(`${API_URL}/jobs/${jobId}/clips`)
      .then((res) => res.json())
      .then((data) => setClips(data))
      .finally(() => setLoading(false));
  }, [jobId]);

  if (loading) return <p className="text-xs text-console-dim font-mono px-3 py-2">Loading clips…</p>;
  if (clips.length === 0) return <p className="text-xs text-console-dim font-mono px-3 py-2">No clips found.</p>;

  return (
    <div className="px-3 py-2 bg-console-bg/50 border-t border-console-border">
      {clips.map((clip) => (
        <div key={clip.id} className="py-2 border-b border-console-border last:border-b-0">
          <div className="flex items-center justify-between">
            <div className="font-mono text-xs text-console-text">
              {clip.start_seconds.toFixed(0)}s–{clip.end_seconds.toFixed(0)}s
              <span className="text-console-dim ml-2">score {clip.score.toFixed(2)}</span>
            </div>
            <div className="flex gap-3 items-center">
              <a
                href={`${API_URL}/clips/${jobId}/${clip.file_path?.split(/[\\/]/).pop()}`}
                target="_blank"
                rel="noreferrer"
                className="text-tally text-xs font-mono underline"
              >
                view
              </a>
              {clip.published_at ? (
                <a
                  href={`https://youtube.com/shorts/${clip.youtube_video_id}`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-signal-done text-xs font-mono underline"
                >
                  ✓ published
                </a>
              ) : (
                <button
                  onClick={() => setPublishingClipId(publishingClipId === clip.id ? null : clip.id)}
                  className="text-tally text-xs font-mono underline"
                >
                  {publishingClipId === clip.id ? "close" : "publish"}
                </button>
              )}
            </div>
          </div>
          {publishingClipId === clip.id && (
            <PublishForm jobId={jobId} clip={clip} onDone={() => setPublishingClipId(null)} />
          )}
        </div>
      ))}
    </div>
  );
}