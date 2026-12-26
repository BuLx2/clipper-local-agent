import { useEffect, useState } from "react";

const FRAME_SIZE = 64;
const ROW_FOR_DIRECTION = { up: 0, left: 1, down: 2, right: 3 };

const ANIMATIONS = {
  walk: { framesPerRow: 9, body: "/sprites/body_walk.png", head: "/sprites/head_walk.png" },
  work: { framesPerRow: 6, body: "/sprites/body_slash.png", head: "/sprites/head_slash.png" },
};

function Layer({ sheetUrl, row, frame, displaySize, framesPerRow }) {
  return (
    <div
      style={{
        position: "absolute",
        inset: 0,
        backgroundImage: `url(${sheetUrl})`,
        backgroundRepeat: "no-repeat",
        backgroundSize: `${FRAME_SIZE * framesPerRow * (displaySize / FRAME_SIZE)}px auto`,
        backgroundPosition: `-${frame * displaySize}px -${row * displaySize}px`,
      }}
    />
  );
}

export default function SpriteCharacter({
  direction = "down",
  moving = false,
  working = false,
  scale = 1,
  tintHue = 0,
}) {
  const animationName = moving ? "walk" : working ? "work" : "walk";
  const isAnimating = moving || working;
  const anim = ANIMATIONS[animationName];

  const [frame, setFrame] = useState(0);

  useEffect(() => {
    if (!isAnimating) {
      setFrame(0);
      return;
    }
    const interval = setInterval(() => {
      setFrame((f) => (f + 1) % anim.framesPerRow);
    }, 100);
    return () => clearInterval(interval);
  }, [isAnimating, anim.framesPerRow]);

  const row = ROW_FOR_DIRECTION[direction] ?? 2;
  const displaySize = FRAME_SIZE * scale;

  return (
    <div
      style={{
        width: displaySize,
        height: displaySize,
        position: "relative",
        overflow: "hidden",
        imageRendering: "pixelated",
        filter: tintHue ? `hue-rotate(${tintHue}deg)` : "none",
      }}
    >
      <Layer sheetUrl={anim.body} row={row} frame={frame} displaySize={displaySize} framesPerRow={anim.framesPerRow} />
      <Layer sheetUrl={anim.head} row={row} frame={frame} displaySize={displaySize} framesPerRow={anim.framesPerRow} />
    </div>
  );
}