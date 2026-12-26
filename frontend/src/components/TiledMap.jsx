import { useEffect, useRef, useState } from "react";

const REDRAW_INTERVAL_MS = 100;

export default function TiledMap({ mapUrl, scale = 1, onLoaded }) {
  const canvasRef = useRef(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    let intervalId;

    async function setup() {
      try {
        const mapRes = await fetch(mapUrl);
        if (!mapRes.ok) throw new Error(`Couldn't load ${mapUrl} (${mapRes.status})`);
        const map = await mapRes.json();

        const mapBaseUrl = mapUrl.substring(0, mapUrl.lastIndexOf("/") + 1);

        for (const ts of map.tilesets) {
          if (ts.source && !ts.image) {
            throw new Error(
              `Tileset "${ts.source}" is EXTERNAL (not embedded). In Tiled, right-click ` +
              `the tileset in the Tilesets panel and choose "Embed Tileset", then re-export.`
            );
          }
          if (!ts.image && ts.tiles && ts.tiles.some((t) => t.image)) {
            throw new Error(
              `Tileset appears to be a "Collection of Images" type. This renderer currently ` +
              `only supports single-sheet tilesets -- tell Claude to extend it if needed.`
            );
          }
        }

        const tilesets = await Promise.all(
          map.tilesets.map(
            (ts) =>
              new Promise((resolve, reject) => {
                const img = new Image();
                const filename = ts.image.split(/[\\/]/).pop();
                img.onload = () => resolve({ ...ts, imageEl: img });
                img.onerror = () => reject(new Error(`Couldn't load tileset image: ${filename}`));
                img.src = mapBaseUrl + filename;
              })
          )
        );
        tilesets.sort((a, b) => b.firstgid - a.firstgid);

        function tilesetForGid(gid) {
          return tilesets.find((ts) => gid >= ts.firstgid);
        }

        for (const ts of tilesets) {
          ts.animations = {};
          if (ts.tiles) {
            for (const tileDef of ts.tiles) {
              if (tileDef.animation) {
                const totalDuration = tileDef.animation.reduce((sum, f) => sum + f.duration, 0);
                ts.animations[tileDef.id] = { frames: tileDef.animation, totalDuration };
              }
            }
          }
        }

        if (cancelled) return;

        const canvas = canvasRef.current;
        const pixelWidth = map.width * map.tilewidth * scale;
        const pixelHeight = map.height * map.tileheight * scale;
        canvas.width = pixelWidth;
        canvas.height = pixelHeight;
        const ctx = canvas.getContext("2d");
        ctx.imageSmoothingEnabled = false;

        function resolveEffectiveLocalId(gid, ts, elapsedMs) {
          const localId = gid - ts.firstgid;
          const anim = ts.animations[localId];
          if (!anim) return localId;
          const cyclePos = elapsedMs % anim.totalDuration;
          let acc = 0;
          for (const frame of anim.frames) {
            acc += frame.duration;
            if (cyclePos < acc) return frame.tileid;
          }
          return anim.frames[anim.frames.length - 1].tileid;
        }

        function drawFrame(elapsedMs) {
          ctx.clearRect(0, 0, pixelWidth, pixelHeight);
          for (const layer of map.layers) {
            if (layer.type !== "tilelayer" || !layer.visible) continue;
            for (let row = 0; row < layer.height; row++) {
              for (let col = 0; col < layer.width; col++) {
                const gid = layer.data[row * layer.width + col];
                if (gid === 0) continue;
                const ts = tilesetForGid(gid);
                if (!ts) continue;
                const effectiveLocalId = resolveEffectiveLocalId(gid, ts, elapsedMs);
                const cols = ts.columns;
                const srcCol = effectiveLocalId % cols;
                const srcRow = Math.floor(effectiveLocalId / cols);
                ctx.drawImage(
                  ts.imageEl,
                  srcCol * ts.tilewidth, srcRow * ts.tileheight, ts.tilewidth, ts.tileheight,
                  col * map.tilewidth * scale, row * map.tileheight * scale,
                  map.tilewidth * scale, map.tileheight * scale
                );
              }
            }
          }
        }

        const startTime = performance.now();
        drawFrame(0);
        intervalId = setInterval(() => {
          if (cancelled) return;
          drawFrame(performance.now() - startTime);
        }, REDRAW_INTERVAL_MS);

        if (onLoaded) onLoaded({ pixelWidth, pixelHeight, tileWidth: map.tilewidth * scale, tileHeight: map.tileheight * scale });
      } catch (err) {
        if (!cancelled) setError(err.message);
      }
    }

    setup();
    return () => { cancelled = true; clearInterval(intervalId); };
  }, [mapUrl, scale, onLoaded]);

  if (error) {
    return <p style={{ color: "#F0554A", fontFamily: "monospace", fontSize: 12 }}>Map failed to load: {error}</p>;
  }

  return <canvas ref={canvasRef} style={{ imageRendering: "pixelated", display: "block" }} />;
}