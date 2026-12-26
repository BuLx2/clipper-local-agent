import { useEffect, useRef, useState } from "react";
import SpriteCharacter from "./components/SpriteCharacter.jsx";
import TiledMap from "./components/TiledMap.jsx";

const API_URL = "http://localhost:8000";
const MAP_SCALE = 2; // display each Tiled tile at 2x its native pixel size

const AGENT_HUES = {
  scout: 90, echo: 190, ledger: 30, prose: 270, vox: 320,
  lens: 160, chip: 45, herald: 350, warden: 0,
};

function useFreeWander(agentId, statusRef, bounds) {
  const [pos, setPos] = useState({ x: bounds.width / 2, y: bounds.height / 2 });
  const [direction, setDirection] = useState("down");
  const [walking, setWalking] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let walkTimeoutId;

    function scheduleNextMove() {
      const period = 2200 + Math.random() * 2200;
      const timeoutId = setTimeout(() => {
        if (cancelled) return;
        const margin = 40;
        const target = {
          x: margin + Math.random() * (bounds.width - margin * 2),
          y: margin + Math.random() * (bounds.height - margin * 2),
        };
        setPos((prevPos) => {
          const dx = target.x - prevPos.x;
          const dy = target.y - prevPos.y;
          if (Math.abs(dx) > Math.abs(dy)) setDirection(dx > 0 ? "right" : "left");
          else setDirection(dy > 0 ? "down" : "up");
          return target;
        });
        setWalking(true);
        walkTimeoutId = setTimeout(() => !cancelled && setWalking(false), 1900);
        scheduleNextMove();
      }, period);
      return timeoutId;
    }
    const id = scheduleNextMove();
    return () => { cancelled = true; clearTimeout(id); clearTimeout(walkTimeoutId); };
  }, [agentId, statusRef, bounds.width, bounds.height]);

  return { pos, direction, walking };
}

function Villager({ agent, bounds }) {
  const statusRef = useRef(agent.status);
  statusRef.current = agent.status;
  const { pos, direction, walking } = useFreeWander(agent.id, statusRef, bounds);
  const isWorking = agent.status === "working";

  return (
    <div
      title={`${agent.name} -- ${agent.current_task}`}
      style={{
        position: "absolute", left: pos.x - 16, top: pos.y - 32,
        transition: "left 2s ease-in-out, top 2s ease-in-out", zIndex: 5,
        filter: isWorking ? "drop-shadow(0 0 8px #F2C14E)" : "none",
      }}
    >
      <SpriteCharacter direction={direction} moving={walking} working={isWorking} scale={1.4} tintHue={AGENT_HUES[agent.id] || 0} />
    </div>
  );
}

export default function VillagePage() {
  const [agentList, setAgentList] = useState([]);
  const [mapBounds, setMapBounds] = useState({ width: 960, height: 640 }); // sensible fallback so agents still render if the map fails to load

  useEffect(() => {
    async function refresh() {
      try {
        const res = await fetch(`${API_URL}/agents`);
        if (res.ok) setAgentList((await res.json()).agents || []);
      } catch {}
    }
    refresh();
    const interval = setInterval(refresh, 4000);
    return () => clearInterval(interval);
  }, []);

  return (
    <div style={{ minHeight: "100vh", padding: 24, fontFamily: "'JetBrains Mono', monospace", background: "#0B0F14" }}>
      <h1 style={{ color: "#F2E9D8", fontSize: 20, marginBottom: 16 }}>Agent Village</h1>

      <div style={{ position: "relative", display: "inline-block", border: "4px solid #1a2419", borderRadius: 8, overflow: "hidden" }}>
        <TiledMap
          mapUrl="/scenery/map.json"
          scale={MAP_SCALE}
          onLoaded={({ pixelWidth, pixelHeight }) => setMapBounds({ width: pixelWidth, height: pixelHeight })}
        />
        {agentList.map((agent) => (
          <Villager key={agent.id} agent={agent} bounds={mapBounds} />
        ))}
      </div>
    </div>
  );
}