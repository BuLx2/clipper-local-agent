import { useEffect, useState } from "react";
import JobForm from "./components/JobForm.jsx";
import StatusTable from "./components/StatusTable.jsx";
import ConsoleLog from "./components/ConsoleLog.jsx";
import ContentJobForm from "./components/ContentJobForm.jsx";
import ContentJobsTable from "./components/ContentJobsTable.jsx";
import AutopublishSwitch from "./components/AutopublishSwitch.jsx";
import ChannelSwitcher from "./components/ChannelSwitcher.jsx";
import { useWebSocket } from "./hooks/useWebSocket.js";

const API_URL = "http://localhost:8000";

const TABS = [
  { id: "podcast", label: "Podcast Clipper" },
  { id: "podcast_broll", label: "Broll Clipper" },
  { id: "movie", label: "Movie Clipper" },
  { id: "generate", label: "Content Engine" },
  { id: "topfive", label: "Top 5" },
];

export default function App() {
  const [activeTab, setActiveTab] = useState("podcast");

  const [jobs, setJobs] = useState([]);
  const [contentJobs, setContentJobs] = useState([]);
  const { connected, logs, lastStatusUpdate } = useWebSocket();

  async function refreshJobs() {
    const res = await fetch(`${API_URL}/jobs`);
    if (res.ok) setJobs(await res.json());
  }

  async function refreshContentJobs() {
    const res = await fetch(`${API_URL}/content-jobs`);
    if (res.ok) setContentJobs(await res.json());
  }

  useEffect(() => {
    refreshJobs();
    refreshContentJobs();
  }, []);

  useEffect(() => {
    if (lastStatusUpdate) {
      refreshJobs();
      refreshContentJobs();
    }
  }, [lastStatusUpdate]);

  function handleJobCreated(job) {
    setJobs((prev) => [job, ...prev]);
  }

  function handleContentJobCreated(job) {
    setContentJobs((prev) => [job, ...prev]);
  }

  // All three clipper tabs share the same jobs table/pipeline --
  // they're distinguished purely by job.mode, set at creation time by
  // which tab's form you submitted. Filtering client-side here is
  // simpler than separate API endpoints for what's really one pipeline
  // with a mode flag.
  //
  // NOTE: these filters are now EXPLICIT rather than "everything that
  // isn't movie" -- with podcast_broll added, a `mode !== "movie"`
  // check would have silently dumped Broll jobs into the Podcast tab.
  const podcastJobs = jobs.filter((j) => j.mode === "podcast" || j.mode === "vertical");
  const brollJobs = jobs.filter((j) => j.mode === "podcast_broll");
  const movieJobs = jobs.filter((j) => j.mode === "movie");

  // Content jobs split the same way -- "generate" and "topfive" share
  // one API/table, distinguished by job.pipeline_type, each with its
  // own tab now so a topfive job isn't mixed into the Content Engine
  // list (or vice versa).
  const generateJobs = contentJobs.filter((j) => j.pipeline_type !== "topfive");
  const topFiveJobs = contentJobs.filter((j) => j.pipeline_type === "topfive");

  return (
    <div className="min-h-screen px-6 py-8 max-w-5xl mx-auto">
      <header className="mb-8 flex items-baseline justify-between">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-console-text">
            Clipper <span className="text-tally">//</span> local console
          </h1>
          <p className="text-sm text-console-dim mt-1">
            Fully local pipelines. $0 cost, nothing leaves this machine.
          </p>
        </div>
      </header>

      <div className="flex gap-1 mb-6 border-b border-console-border">
        {TABS.map((tab) => (
          <button
            key={tab.id}
            onClick={() => setActiveTab(tab.id)}
            className={`px-4 py-2 text-sm font-mono border-b-2 -mb-px transition ${
              activeTab === tab.id
                ? "border-tally text-console-text"
                : "border-transparent text-console-dim hover:text-console-text"
            }`}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {activeTab === "podcast" && (
        <>
          <section className="mb-6">
            <JobForm
              onJobCreated={handleJobCreated}
              mode="podcast"
              placeholder="Paste a VOD URL -- face-tracked vertical crop"
            />
          </section>
          <section className="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
            <ChannelSwitcher pipelineType="podcast" />
            <AutopublishSwitch pipelineType="podcast" />
          </section>
          <section className="mb-6">
            <h2 className="text-xs font-mono uppercase tracking-wide text-console-dim mb-2">Jobs</h2>
            <StatusTable jobs={podcastJobs} />
          </section>
        </>
      )}

      {activeTab === "podcast_broll" && (
        <>
          <section className="mb-6">
            <JobForm
              onJobCreated={handleJobCreated}
              mode="podcast_broll"
              placeholder="Paste a VOD URL -- face-tracked crop + AI-chosen B-roll cutaways"
            />
          </section>
          <section className="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
            <ChannelSwitcher pipelineType="podcast" />
            <AutopublishSwitch pipelineType="podcast" />
          </section>
          <section className="mb-6">
            <h2 className="text-xs font-mono uppercase tracking-wide text-console-dim mb-2">Jobs</h2>
            <StatusTable jobs={brollJobs} />
          </section>
          <p className="text-[10px] font-mono text-console-dim mb-6">
            Requires PEXELS_API_KEY to be set. Cutaways are sparse by design -- expect 1-2 per clip,
            sometimes none if nothing in the transcript is concrete enough to illustrate well.
          </p>
        </>
      )}

      {activeTab === "movie" && (
        <>
          <section className="mb-6">
            <JobForm
              onJobCreated={handleJobCreated}
              mode="movie"
              placeholder="Local file path to your own movie -- letterboxed, no crop"
            />
          </section>
          <section className="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
            <ChannelSwitcher pipelineType="movie" />
            <AutopublishSwitch pipelineType="movie" />
          </section>
          <section className="mb-6">
            <h2 className="text-xs font-mono uppercase tracking-wide text-console-dim mb-2">Jobs</h2>
            <StatusTable jobs={movieJobs} />
          </section>
        </>
      )}

      {activeTab === "generate" && (
        <>
          <section className="mb-6">
            <ContentJobForm onJobCreated={handleContentJobCreated} pipelineType="generate" />
          </section>
          <section className="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
            <ChannelSwitcher pipelineType="generate" />
            <AutopublishSwitch pipelineType="generate" />
          </section>
          <section className="mb-6">
            <h2 className="text-xs font-mono uppercase tracking-wide text-console-dim mb-2">
              Generated videos
            </h2>
            <ContentJobsTable jobs={generateJobs} />
          </section>
        </>
      )}

      {activeTab === "topfive" && (
        <>
          <section className="mb-6">
            <ContentJobForm onJobCreated={handleContentJobCreated} pipelineType="topfive" />
          </section>
          <section className="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
            <ChannelSwitcher pipelineType="topfive" />
            <AutopublishSwitch pipelineType="topfive" />
          </section>
          <section className="mb-6">
            <h2 className="text-xs font-mono uppercase tracking-wide text-console-dim mb-2">
              Top 5 videos
            </h2>
            <ContentJobsTable jobs={topFiveJobs} />
          </section>
        </>
      )}

      <section>
        <ConsoleLog logs={logs} connected={connected} />
      </section>
    </div>
  );
}