// Renders public/icon.svg into the PNG icons the manifest and iOS need. Rerun after editing the SVG:
// `node scripts/icons.mjs`. sharp comes in through miniflare; the PNGs are committed, so builds never run this.
// The glyph stays inside the maskable safe zone (a centred circle of 40% radius) and the background is opaque,
// so one image serves as the plain icon, the maskable icon and the apple-touch-icon.
import { readFileSync } from "node:fs";
import sharp from "sharp";

const svg = readFileSync(new URL("../public/icon.svg", import.meta.url));
const out = (name) => new URL(`../public/${name}`, import.meta.url).pathname;

for (const [name, size] of [
  ["icon-192.png", 192],
  ["icon-512.png", 512],
  ["apple-touch-icon.png", 180],
]) {
  await sharp(svg, { density: 72 * (size / 512) * 4 })
    .resize(size, size)
    .flatten({ background: "#111114" })
    .png()
    .toFile(out(name));
  console.log(name, size);
}
