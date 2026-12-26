import { useEffect, useRef } from "react";

/**
 * Renders the raw WebSocket log feed as a terminal box, auto-scrolling
 * to the newest line unless the user has scrolled up to read history
 * (a common terminal-UI convention -- don't yank someone back to the
 * bottom while they're reading).
 */
export default function ConsoleLog({ logs, connected }) {
  const scrollRef = useRef(null);
  const stickToBottom = useRef(true);

  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickToBottom.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logs]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickToBottom.current = distanceFromBottom < 40;
  }

  return (
    <div className="border border-console-border rounded-md bg-console-panel overflow-hidden flex flex-col">
      <div className="flex items-center justify-between px-3 py-2 border-b border-console-border">
        <span className="text-xs font-mono uppercase tracking-wide text-console-dim">
          Live console
        </span>
        <span className="flex items-center gap-1.5 text-xs font-mono">
          <span
            className={`w-1.5 h-1.5 rounded-full ${
              connected ? "bg-signal-done" : "bg-signal-error"
            }`}
          />
          <span className={connected ? "text-signal-done" : "text-signal-error"}>
            {connected ? "connected" : "reconnecting…"}
          </span>
        </span>
      </div>
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="scanlines h-72 overflow-y-auto px-3 py-2 font-mono text-xs leading-relaxed"
      >
        {logs.length === 0 && (
          <p className="text-console-dim">Waiting for pipeline activity…</p>
        )}
        {logs.map((line) => (
          <div key={line.id} className="text-console-text/90">
            <span className="text-console-dim">[{line.job_id.slice(0, 8)}]</span> {line.message}
          </div>
        ))}
      </div>
    </div>
  );
}
