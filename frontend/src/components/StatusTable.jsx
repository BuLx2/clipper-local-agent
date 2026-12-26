import { useState } from "react";
import ClipsPanel from "./ClipsPanel.jsx";

const STAGES = ["QUEUED", "DOWNLOADING", "TRANSCRIBING", "ANALYZING", "RENDERING", "DONE"];
const API_URL = "http://localhost:8000";

// Once a job is in one of these, none of the control buttons apply --
// STOPPED is permanent by design (see job_control.py/main.py), DONE and
// ERROR were already terminal before this change.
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

// Small pill next to the status text when a job is currently paused --
// deliberately distinct from StatusDot since `paused` is an independent
// flag from `status` now (a job can be e.g. RENDERING and paused=true
// at the same time -- see database.py's schema note on why they're
// separate columns).
function PausedBadge() {
  return (
    <span className="text-xs font-mono px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-400 border border-amber-500/30">
      paused
    </span>
  );
}

function JobControls({ job, busyId, setBusyId }) {
  const isTerminal = TERMINAL_STATUSES.has(job.status);
  const isBusy = busyId === job.id;

  async function callControl(action) {
    setBusyId(job.id);
    try {
      const res = await fetch(`${API_URL}/jobs/${job.id}/${action}`, { method: "POST" });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        console.error(`[jobs] ${action} failed:`, body.detail || res.statusText);
      }
      // No local state mutation here on purpose -- the backend broadcasts
      // a "status" WebSocket message for every pause/resume/stop, which
      // App.jsx's useWebSocket hook already turns into a refreshJobs()
      // call. Duplicating that update here would just be a second,
      // possibly-stale source of truth.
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
          // Stop is permanent (no undo route exists) -- a lightweight
          // confirm here matches that stakes level without a full modal.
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

export default function StatusTable({ jobs }) {
  const [expandedJobId, setExpandedJobId] = useState(null);
  const [busyId, setBusyId] = useState(null);

  if (jobs.length === 0) {
    return (
      <p className="text-sm text-console-dim font-mono py-6 text-center border border-dashed border-console-border rounded-md">
        No jobs yet. Queue a URL above to start the pipeline.
      </p>
    );
  }

  return (
    <div className="border border-console-border rounded-md overflow-hidden">
      <table className="w-full text-sm">
        <thead>
          <tr className="bg-console-panel text-console-dim text-xs uppercase tracking-wide">
            <th className="text-left font-medium px-3 py-2">Status</th>
            <th className="text-left font-medium px-3 py-2">Source</th>
            <th className="text-left font-medium px-3 py-2 w-64">Progress</th>
            <th className="text-left font-medium px-3 py-2">Job ID</th>
            <th className="text-left font-medium px-3 py-2">Controls</th>
            <th className="text-left font-medium px-3 py-2"></th>
          </tr>
        </thead>
        <tbody>
          {jobs.map((job) => {
            const idx = stageIndex(job.status);
            const isError = job.status === "ERROR";
            const isDone = job.status === "DONE";
            const isExpanded = expandedJobId === job.id;
            return (
              <>
                <tr key={job.id} className="border-t border-console-border hover:bg-console-panel/50">
                  <td className="px-3 py-2 align-top">
                    <div className="flex items-center gap-2">
                      <StatusDot status={job.status} />
                      <span
                        className={`font-mono text-xs ${
                          isError ? "text-signal-error" : "text-console-text"
                        }`}
                      >
                        {job.status}
                      </span>
                      {job.paused && <PausedBadge />}
                    </div>
                    {isError && job.error && (
                      <p className="text-xs text-signal-error/80 font-mono mt-1 max-w-xs">{job.error}</p>
                    )}
                  </td>
                  <td className="px-3 py-2 align-top max-w-xs truncate text-console-dim font-mono text-xs" title={job.url}>
                    {job.url}
                  </td>
                  <td className="px-3 py-2 align-top">
                    {!isError && (
                      <div className="flex gap-1">
                        {STAGES.map((stage, i) => (
                          <div
                            key={stage}
                            title={stage}
                            className={`h-1.5 flex-1 rounded-full ${
                              i <= idx ? "bg-tally" : "bg-console-border"
                            }`}
                          />
                        ))}
                      </div>
                    )}
                  </td>
                  <td className="px-3 py-2 align-top text-console-dim font-mono text-xs">
                    {job.id.slice(0, 8)}
                  </td>
                  <td className="px-3 py-2 align-top">
                    <JobControls job={job} busyId={busyId} setBusyId={setBusyId} />
                  </td>
                  <td className="px-3 py-2 align-top">
                    {isDone && (
                      <button
                        onClick={() => setExpandedJobId(isExpanded ? null : job.id)}
                        className="text-tally text-xs font-mono underline"
                      >
                        {isExpanded ? "hide clips" : "view clips"}
                      </button>
                    )}
                  </td>
                </tr>
                {isExpanded && (
                  <tr key={`${job.id}-clips`}>
                    <td colSpan={6} className="p-0">
                      <ClipsPanel jobId={job.id} />
                    </td>
                  </tr>
                )}
              </>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}