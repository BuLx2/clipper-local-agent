import { useEffect, useState } from "react";

const API_URL = "http://localhost:8000";

// pipelineType: "podcast" | "movie" | "generate" -- each tab's switch is
// now fully independent (separate DB row, separate background-loop
// check in autopublish.py). This component only ever reads/writes the
// ONE settings row for the type it's given.
export default function AutopublishSwitch({ pipelineType }) {
  const [settings, setSettings] = useState(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setSettings(null); // avoid a flash of the previous tab's stale settings while this tab's fetch is in flight
    fetch(`${API_URL}/autopublish/settings/${pipelineType}`)
      .then((res) => res.json())
      .then(setSettings);
  }, [pipelineType]);

  async function save(next) {
    setSaving(true);
    try {
      const res = await fetch(`${API_URL}/autopublish/settings/${pipelineType}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          enabled: next.enabled,
          max_clips: next.max_clips,
          cooldown_seconds: next.cooldown_seconds,
        }),
      });
      const data = await res.json();
      setSettings(data);
    } finally {
      setSaving(false);
    }
  }

  if (!settings) return null;

  return (
    <div className="border border-console-border rounded-md p-3 flex flex-col gap-2 bg-console-panel">
      <div className="flex items-center justify-between">
        <div>
          <p className="font-mono text-sm text-console-text font-semibold">Autopublish</p>
          <p className="font-mono text-xs text-console-dim">
            {settings.enabled
              ? "ON -- running in the background, publishing finished items automatically"
              : "OFF -- finished items wait for manual publish"}
          </p>
        </div>
        <button
          onClick={() => save({ ...settings, enabled: !settings.enabled })}
          disabled={saving}
          className={`px-4 py-1.5 rounded-full text-xs font-mono font-semibold transition ${
            settings.enabled
              ? "bg-signal-done text-console-bg"
              : "bg-console-border text-console-dim"
          }`}
        >
          {settings.enabled ? "ON" : "OFF"}
        </button>
      </div>

      <div className="flex gap-4 mt-1">
        <label className="flex flex-col gap-1 text-xs font-mono text-console-dim">
          Max items per cycle
          <input
            type="number"
            min={1}
            value={settings.max_clips}
            onChange={(e) => setSettings({ ...settings, max_clips: parseInt(e.target.value, 10) || 1 })}
            onBlur={() => save(settings)}
            className="bg-console-bg border border-console-border rounded px-2 py-1 w-24 text-console-text"
          />
        </label>
        <label className="flex flex-col gap-1 text-xs font-mono text-console-dim">
          Cooldown between items (seconds)
          <input
            type="number"
            min={0}
            value={settings.cooldown_seconds}
            onChange={(e) => setSettings({ ...settings, cooldown_seconds: parseInt(e.target.value, 10) || 0 })}
            onBlur={() => save(settings)}
            className="bg-console-bg border border-console-border rounded px-2 py-1 w-28 text-console-text"
          />
        </label>
      </div>
      <p className="text-[10px] font-mono text-console-dim">
        Checks for new finished items every 60s. Publishes up to "max items" of them per check, waiting the cooldown between each. This switch only affects this tab.
      </p>
    </div>
  );
}