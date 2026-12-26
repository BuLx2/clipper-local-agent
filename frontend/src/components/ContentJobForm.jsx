import { useEffect, useState } from "react";

const API_URL = "http://localhost:8000";

// pipelineType: "generate" (default, Content Engine's own niche-prompt
// pipeline) or "topfive" (topfive_pipeline.py -- the prompt doubles as
// the countdown topic). "generate" always renders with Piper only
// (the backend ignores voice_engine for that pipeline_type regardless
// of what's sent); "topfive" additionally lets you pick the narration
// engine, including "none" (no narration -- clips keep their own audio).
export default function ContentJobForm({ onJobCreated, pipelineType = "generate" }) {
  const isTopFive = pipelineType === "topfive";

  const [nichePrompt, setNichePrompt] = useState("");
  const [piperVoices, setPiperVoices] = useState([]);
  const [elevenlabsVoices, setElevenlabsVoices] = useState([]);
  const [voiceEngine, setVoiceEngine] = useState("piper");
  const [voiceId, setVoiceId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    fetch(`${API_URL}/voices`)
      .then((res) => res.json())
      .then((data) => {
        setPiperVoices(data.piper_voices || []);
        setElevenlabsVoices(data.elevenlabs_voices || []);
        if (data.piper_voices?.length) setVoiceId(data.piper_voices[0]);
      })
      .catch(() => setError("Couldn't load voice list -- is the backend running?"));
  }, []);

  // Switching narration engine swaps which voice list applies -- keep
  // the selected voice_id in sync so it's never left pointing at a
  // voice from the other engine's list.
  function handleVoiceEngineChange(next) {
    setVoiceEngine(next);
    if (next === "piper") setVoiceId(piperVoices[0] || "");
    else if (next === "elevenlabs") setVoiceId(elevenlabsVoices[0]?.voice_id || elevenlabsVoices[0] || "");
    else setVoiceId("");
  }

  const needsVoicePick = !isTopFive || voiceEngine !== "none";
  const activeVoices = isTopFive && voiceEngine === "elevenlabs" ? elevenlabsVoices : piperVoices;
  const canSubmit = nichePrompt.trim() && (!needsVoicePick || voiceId);

  async function handleSubmit(e) {
    e.preventDefault();
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await fetch(`${API_URL}/content-jobs`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          niche_prompt: nichePrompt.trim(),
          voice_id: voiceId || "none",
          pipeline_type: pipelineType,
          voice_engine: isTopFive ? voiceEngine : "piper",
        }),
      });
      if (!res.ok) {
        const detail = await res.json().catch(() => ({}));
        throw new Error(detail.detail || `Request failed (${res.status})`);
      }
      const job = await res.json();
      onJobCreated(job);
      setNichePrompt("");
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
          value={nichePrompt}
          onChange={(e) => setNichePrompt(e.target.value)}
          placeholder={
            isTopFive
              ? "Countdown topic, e.g. 'cat fails' or 'wrestling moments'"
              : "Niche or topic prompt, e.g. 'gaming lore' or 'financial markets'"
          }
          className="flex-1 bg-console-panel border border-console-border rounded-md px-3 py-2
                     text-sm font-mono text-console-text placeholder:text-console-dim
                     focus:outline-none focus:ring-1 focus:ring-tally focus:border-tally"
        />
        {isTopFive && (
          <select
            value={voiceEngine}
            onChange={(e) => handleVoiceEngineChange(e.target.value)}
            className="bg-console-panel border border-console-border rounded-md px-3 py-2
                       text-sm font-mono text-console-text
                       focus:outline-none focus:ring-1 focus:ring-tally focus:border-tally"
          >
            <option value="piper">Narration: Piper (free)</option>
            <option value="elevenlabs">Narration: ElevenLabs (paid)</option>
            <option value="none">No narration</option>
          </select>
        )}
        {needsVoicePick && (
          <select
            value={voiceId}
            onChange={(e) => setVoiceId(e.target.value)}
            className="bg-console-panel border border-console-border rounded-md px-3 py-2
                       text-sm font-mono text-console-text
                       focus:outline-none focus:ring-1 focus:ring-tally focus:border-tally"
          >
            {activeVoices.length === 0 && <option value="">No voices found</option>}
            {activeVoices.map((v) => {
              const value = typeof v === "string" ? v : v.voice_id;
              const label = typeof v === "string" ? v : v.name || v.voice_id;
              return (
                <option key={value} value={value}>{label}</option>
              );
            })}
          </select>
        )}
        <button
          type="submit"
          disabled={submitting || !canSubmit}
          className="px-4 py-2 rounded-md text-sm font-semibold bg-tally text-console-bg
                     hover:brightness-110 disabled:opacity-50 disabled:cursor-not-allowed
                     transition whitespace-nowrap"
        >
          {submitting ? "Starting…" : isTopFive ? "Generate Top 5" : "Generate video"}
        </button>
      </div>
      {needsVoicePick && activeVoices.length === 0 && !error && (
        <p className="text-xs font-mono text-console-dim">
          {isTopFive && voiceEngine === "elevenlabs"
            ? "No ElevenLabs voices found -- is ELEVENLABS_API_KEY set?"
            : "No voice models found in backend/voices/ -- add a Piper .onnx + .onnx.json pair there first."}
        </p>
      )}
      {error && (
        <p className="text-xs font-mono text-signal-error">Couldn't start job: {error}</p>
      )}
    </form>
  );
}
