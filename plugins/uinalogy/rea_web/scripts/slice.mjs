#!/usr/bin/env node
// Cuts a tall full-page screenshot into viewport-sized tiles that can be inspected at full detail.
import { mkdir, writeFile } from 'node:fs/promises';
import { basename, dirname, extname, join } from 'node:path';
import { parseArgs } from 'node:util';
import { fail } from './lib/common.mjs';
import { describe, open } from './lib/image.mjs';

const HELP = `Usage: node slice.mjs <screenshot.png> [options]

Options:
  --out <dir>        Output directory (default: <screenshot name>-tiles next to the file)
  --height <px>      Tile height (default: 900)
  --overlap <px>     Rows shared by neighboring tiles so nothing is cut at a seam (default: 80)
  --overview <px>    Width of the downscaled whole-page overview (default: 480)
  -h, --help         Show this help
`;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    out: { type: 'string' },
    height: { type: 'string', default: '900' },
    overlap: { type: 'string', default: '80' },
    overview: { type: 'string', default: '480' },
    help: { type: 'boolean', short: 'h', default: false },
  },
});

if (values.help || positionals.length === 0) {
  console.log(HELP);
  process.exit(values.help ? 0 : 1);
}

const source = positionals[0];
const tileHeight = Number(values.height);
const overlap = Number(values.overlap);
const overviewWidth = Number(values.overview);
if (!Number.isInteger(tileHeight) || tileHeight < 100) fail('--height must be a whole number of at least 100');
if (!Number.isInteger(overlap) || overlap < 0 || overlap >= tileHeight) {
  fail('--overlap must be a whole number smaller than --height');
}
if (!Number.isInteger(overviewWidth) || overviewWidth < 100) fail('--overview must be a whole number of at least 100');

const image = await describe(source);
const outDir = values.out ?? join(dirname(source), `${basename(source, extname(source))}-tiles`);
await mkdir(outDir, { recursive: true });

const tiles = [];
const step = tileHeight - overlap;
for (let y = 0, index = 1; y < image.height; y += step, index += 1) {
  const height = Math.min(tileHeight, image.height - y);
  const file = `tile-${String(index).padStart(2, '0')}.png`;
  await open(source).extract({ left: 0, top: y, width: image.width, height }).png().toFile(join(outDir, file));
  tiles.push({ index, file, y, height });
  if (y + height >= image.height) break;
}

const overview = await open(source)
  .resize({ width: Math.min(overviewWidth, image.width) })
  .png()
  .toFile(join(outDir, 'overview.png'));

await writeFile(
  join(outDir, 'tiles.json'),
  `${JSON.stringify({ source, width: image.width, height: image.height, tileHeight, overlap, overview: 'overview.png', tiles }, null, 2)}\n`,
);

console.log(`${source}: ${image.width}x${image.height}`);
console.log(`Wrote ${tiles.length} tiles and overview.png (${overview.width}x${overview.height}) to ${outDir}`);
for (const tile of tiles) console.log(`  ${tile.file}  y ${tile.y}-${tile.y + tile.height}`);
