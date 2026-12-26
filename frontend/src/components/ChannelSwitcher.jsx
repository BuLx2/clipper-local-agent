import { useEffect, useState } from "react";

const API_URL = "http://localhost:8000";

// pipelineType: "podcast" | "movie" | "generate" -- the selection is
// STICKY: once you pick a channel here, it stays chosen for this tab
// (persisted server-side in pipeline_channel_selection) until you
// explicitly change it, including for Autopublish's own use of the
// same selection.
export default function ChannelSwitcher({ pipelineType }) {
  const [channels, setChannels] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [authorizing, setAuthorizing] = useState(false);
  const [error, setError] = useState(null);

  async function refresh() {
    const [channelsRes, selectionRes] = await Promise.all([
      fetch(`${API_URL}/channels`),
      fetch(`${API_URL}/channels/selection`),
    ]);
    if (channelsRes.ok) setChannels(await channelsRes.json());
    if (selectionRes.ok) {
      const selections = await selectionRes.json();
      setSelectedId(selections[pipelineType] ?? null);
    }
  }

  useEffect(() => {
    refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pipelineType]);

  async function handleSelect(channelId) {
    if (!channelId) return;
    setError(null);
    const res = await fetch(`${API_URL}/channels/selection/${pipelineType}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ channel_id: channelId }),
    });
    if (res.ok) {
      setSelectedId(channelId);
    } else {
      const body = await res.json().catch(() => ({}));
      setError(body.detail || "failed to select channel");
    }
  }

  async function handleAddChannel() {
    const label = window.prompt("Name this channel (e.g. \"Main channel\"):");
    if (!label) return;

    setAuthorizing(true);
    setError(null);
    try {
      // This opens a real browser window server-side for the OAuth
      // consent screen -- the fetch call itself just blocks until that
      // flow completes (or fails), same round-trip shape as any other
      // await-the-whole-thing route in this app.
      const res = await fetch(`${API_URL}/channels`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setError(body.detail || "channel authorization failed");
        return;
      }
      const newChannel = await res.json();
      await refresh();
      // Convenience: auto-select the channel you just added into THIS
      // tab, since adding one is almost always because you want to use
      // it right away -- still just a normal sticky selection you can
      // change afterward, not special-cased anywhere else.
      await handleSelect(newChannel.id);
    } finally {
      setAuthorizing(false);
    }
  }

  return (
    <div className="border border-console-border rounded-md p-3 flex flex-col gap-2 bg-console-panel">
      <p className="font-mono text-sm text-console-text font-semibold">YouTube channel</p>

      {channels.length === 0 ? (
        <p className="font-mono text-xs text-console-dim">
          No channels authorized yet.
        </p>
      ) : (
        <div className="flex flex-wrap gap-2">
          {channels.map((channel) => {
            const isSelected = channel.id === selectedId;
            return (
              <button
                key={channel.id}
                onClick={() => handleSelect(channel.id)}
                className={`px-3 py-1.5 rounded-full text-xs font-mono border transition ${
                  isSelected
                    ? "bg-tally text-console-bg border-tally font-semibold"
                    : "bg-console-bg text-console-dim border-console-border hover:text-console-text"
                }`}
              >
                {channel.label}
              </button>
            );
          })}
        </div>
      )}

      <button
        onClick={handleAddChannel}
        disabled={authorizing}
        className="self-start text-tally text-xs font-mono underline hover:brightness-110 disabled:opacity-40 disabled:no-underline"
      >
        {authorizing ? "waiting for browser authorization..." : "+ add another channel"}
      </button>

      {error && <p className="text-xs font-mono text-signal-error">{error}</p>}

      {!selectedId && channels.length > 0 && (
        <p className="text-[10px] font-mono text-signal-error">
          No channel selected for this tab -- publishing (manual or Autopublish) will be blocked until you pick one.
        </p>
      )}
    </div>
  );
}