import { useEffect, useRef, useState } from "react";

const WS_URL = "ws://localhost:8000/ws/logs";
const MAX_LOG_LINES = 500; // cap so a long-running job doesn't grow the DOM unbounded

/**
 * Owns the single WebSocket connection for the whole dashboard.
 *
 * WHY one hook, one connection, shared at the App level (not one per
 * job row): the backend's ConnectionManager broadcasts every message
 * to every connected client -- there's no per-job subscription concept
 * on the wire. So it's simplest, and matches the backend's actual
 * model, to open ONE socket and let React distribute the resulting
 * state (logs, statusUpdates) to whichever components need it.
 *
 * WHY manual reconnect-with-backoff instead of a library: the reconnect
 * logic here is ~10 lines. Pulling in a dependency for something this
 * small would be the wrong tradeoff for a $0/local, dependency-light
 * project -- another example of matching tool weight to problem weight.
 */
export function useWebSocket() {
  const [connected, setConnected] = useState(false);
  const [logs, setLogs] = useState([]); // [{id, job_id, message}]
  const [lastStatusUpdate, setLastStatusUpdate] = useState(null);
  const wsRef = useRef(null);
  const reconnectDelay = useRef(1000);

  useEffect(() => {
    let cancelled = false;

    function connect() {
      const ws = new WebSocket(WS_URL);
      wsRef.current = ws;

      ws.onopen = () => {
        if (cancelled) return;
        setConnected(true);
        reconnectDelay.current = 1000; // reset backoff after a successful connect
      };

      ws.onmessage = (event) => {
        const data = JSON.parse(event.data);
        if (data.type === "log") {
          setLogs((prev) => {
            const next = [...prev, { id: crypto.randomUUID(), ...data }];
            // Trim from the front so memory/DOM size stays bounded on
            // long jobs -- we only need recent history for a live console.
            return next.length > MAX_LOG_LINES ? next.slice(next.length - MAX_LOG_LINES) : next;
          });
        } else if (data.type === "status") {
          setLastStatusUpdate(data); // App.jsx watches this to refresh the job table
        }
      };

      ws.onclose = () => {
        if (cancelled) return;
        setConnected(false);
        // Exponential backoff, capped at 10s, so a backend restart
        // during dev doesn't spam reconnect attempts.
        setTimeout(connect, reconnectDelay.current);
        reconnectDelay.current = Math.min(reconnectDelay.current * 2, 10000);
      };

      ws.onerror = () => ws.close();
    }

    connect();
    return () => {
      cancelled = true;
      wsRef.current?.close();
    };
  }, []);

  return { connected, logs, lastStatusUpdate };
}
