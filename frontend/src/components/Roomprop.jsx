/**
 * Crops and displays ONE 32x32 tile from a real prop sheet (see
 * public/sprites/CREDITS.md for source/license) -- same
 * background-position slicing technique used for the character
 * sprites, just for static decoration instead of animation.
 *
 * `sheetWidth`/`sheetHeight` are the FULL sheet's native pixel
 * dimensions (needed to scale the background correctly) -- check the
 * actual file's size rather than guessing; a wrong value here crops
 * the wrong tile.
 */
export default function RoomProp({ sheetUrl, sheetWidth, sheetHeight, tileCol = 0, tileRow = 0, scale = 1.5 }) {
    const TILE = 32;
    const displayTile = TILE * scale;
  
    return (
      <div
        style={{
          width: displayTile,
          height: displayTile,
          imageRendering: "pixelated",
          backgroundImage: `url(${sheetUrl})`,
          backgroundRepeat: "no-repeat",
          backgroundSize: `${sheetWidth * scale}px ${sheetHeight * scale}px`,
          backgroundPosition: `-${tileCol * displayTile}px -${tileRow * displayTile}px`,
        }}
      />
    );
  }