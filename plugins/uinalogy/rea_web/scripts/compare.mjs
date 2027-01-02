#!/usr/bin/env node
// Compares a reference screenshot with a build screenshot: side-by-side tiles, a pixel-diff
// heatmap per tile, and a report that ranks the tiles from worst to best.
import { mkdir, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { parseArgs } from 'node:util';
import pixelmatch from 'pixelmatch';
import sharp from 'sharp';
import { fail } from './lib/common.mjs';
import { caption, describe, fromRaw, open, readBand } from './lib/image.mjs';

const HELP = `Usage: node compare.mjs <reference.png> <build.png> [options]

Options:
  --out <dir>          Output directory (default: .rea/compare)
  --tile <px>          Tile height in reference pixels (default: 900)
  --panel <px>         Width of each panel in the side-by-side images (default: 760)
  --threshold <0-1>    Per-pixel color tolerance; lower is stricter (default: 0.1)
  --crop <x,y,w,h>     Only write one full-resolution side-by-side of this reference region,
                       for close inspection of type, icons, and spacing
  --fail-above <pct>   Exit with code 1 when the overall mismatch is above this percentage
  -h, --help           Show this help

A build with a different width is rescaled to the reference width first. Rows that exist in
only one image are painted magenta and count as mismatched.
`;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    out: { type: 'string', default: '.rea/compare' },
    tile: { type: 'string', default: '900' },
    panel: { type: 'string', default: '760' },
    threshold: { type: 'string', default: '0.1' },
    crop: { type: 'string' },
    'fail-above': { type: 'string' },
    help: { type: 'boolean', short: 'h', default: false },
  },
});

if (values.help || positionals.length < 2) {
  console.log(HELP);
  process.exit(values.help ? 0 : 1);
}

const tileHeight = Number(values.tile);
const panelWidth = Number(values.panel);
const threshold = Number(values.threshold);
if (!Number.isInteger(tileHeight) || tileHeight < 100) fail('--tile must be a whole number of at least 100');
if (!Number.isInteger(panelWidth) || panelWidth < 100) fail('--panel must be a whole number of at least 100');
if (!(threshold >= 0 && threshold <= 1)) fail('--threshold must be between 0 and 1');
const failAbove = values['fail-above'] === undefined ? null : Number(values['fail-above']);
if (failAbove !== null && !(failAbove >= 0 && failAbove <= 100)) fail('--fail-above must be between 0 and 100');

const GUTTER = 16;
const CAPTION = 28;
const outDir = values.out;
await mkdir(outDir, { recursive: true });

const reference = await describe(positionals[0]);
const original = await describe(positionals[1]);
let build = original;
const normalized = join(outDir, '.build-normalized.png');
if (original.width !== reference.width) {
  const info = await open(original.file).resize({ width: reference.width }).png().toFile(normalized);
  build = { file: normalized, width: info.width, height: info.height };
}

const width = reference.width;
const height = Math.max(reference.height, build.height);

/** Places two same-sized RGBA bands next to each other (or stacked when they are wide) under a caption. */
async function sideBySide(left, right, bandWidth, bandHeight, scaledWidth, labels) {
  const scaledHeight = Math.max(1, Math.round((bandHeight * scaledWidth) / bandWidth));
  const resize = (band) =>
    fromRaw(band, bandWidth, bandHeight).resize({ width: scaledWidth, height: scaledHeight, fit: 'fill' }).png().toBuffer();
  const [leftPanel, rightPanel] = await Promise.all([resize(left), resize(right)]);
  const canvasWidth = scaledWidth * 2 + GUTTER;
  const strip = await caption(canvasWidth, CAPTION, [
    { x: 0, text: labels[0] },
    { x: scaledWidth + GUTTER, text: labels[1] },
  ]);
  return sharp({
    create: { width: canvasWidth, height: CAPTION + scaledHeight, channels: 4, background: '#111111' },
    limitInputPixels: false,
  })
    .composite([
      { input: strip, left: 0, top: 0 },
      { input: leftPanel, left: 0, top: CAPTION },
      { input: rightPanel, left: scaledWidth + GUTTER, top: CAPTION },
    ])
    .png();
}

if (values.crop) {
  const parts = values.crop.split(',').map(Number);
  if (parts.length !== 4 || parts.some((part) => !Number.isInteger(part) || part < 0)) {
    fail('--crop must be x,y,w,h in whole reference pixels, for example 0,0,1440,600');
  }
  const [x, y, w, h] = parts;
  if (w === 0 || h === 0 || x + w > width || y + h > height) {
    fail(`--crop is outside the ${width}x${height} comparison area`);
  }
  const cut = async (image) => {
    const band = await readBand(image, y, h);
    return fromRaw(band, width, h).extract({ left: x, top: 0, width: w, height: h }).raw().toBuffer();
  };
  const [left, right] = await Promise.all([cut(reference), cut(build)]);
  const file = join(outDir, `crop-${x}-${y}-${w}-${h}.png`);
  const image = await sideBySide(left, right, w, h, w, [`REFERENCE  x ${x} y ${y}`, `BUILD  ${w}x${h}`]);
  await image.toFile(file);
  await rm(normalized, { force: true });
  console.log(`Wrote ${file}`);
  process.exit(0);
}

const tiles = [];
let mismatchedTotal = 0;
for (let y = 0, index = 1; y < height; y += tileHeight, index += 1) {
  const bandHeight = Math.min(tileHeight, height - y);
  const [left, right] = await Promise.all([readBand(reference, y, bandHeight), readBand(build, y, bandHeight)]);
  const diff = Buffer.alloc(width * bandHeight * 4);
  const mismatched = pixelmatch(left, right, diff, width, bandHeight, {
    threshold,
    includeAA: false,
    alpha: 0.25,
    diffColor: [255, 0, 80],
  });
  mismatchedTotal += mismatched;

  const name = `tile-${String(index).padStart(2, '0')}`;
  const range = `y ${y}-${y + bandHeight}`;
  const image = await sideBySide(left, right, width, bandHeight, Math.min(panelWidth, width), [
    `REFERENCE  ${range}`,
    `BUILD  ${range}`,
  ]);
  await image.toFile(join(outDir, `${name}.png`));
  await fromRaw(diff, width, bandHeight).png().toFile(join(outDir, `${name}-diff.png`));

  tiles.push({
    index,
    y,
    height: bandHeight,
    mismatchPercent: Number(((mismatched / (width * bandHeight)) * 100).toFixed(2)),
    sideBySide: `${name}.png`,
    diff: `${name}-diff.png`,
  });
}

// One glance at the whole page: section order, section heights, and overall rhythm.
const overviewWidth = Math.min(360, width);
const overviewScale = overviewWidth / width;
const fit = async (image) => {
  const scaled = await open(image.file)
    .flatten({ background: '#ffffff' })
    .resize({ width: overviewWidth })
    .png()
    .toBuffer();
  return { input: scaled, height: Math.round(image.height * overviewScale) };
};
const [overviewLeft, overviewRight] = await Promise.all([fit(reference), fit(build)]);
const overviewStrip = await caption(overviewWidth * 2 + GUTTER, CAPTION, [
  { x: 0, text: `REFERENCE  ${reference.width}x${reference.height}` },
  { x: overviewWidth + GUTTER, text: `BUILD  ${build.width}x${build.height}` },
]);
await sharp({
  create: {
    width: overviewWidth * 2 + GUTTER,
    height: CAPTION + Math.max(overviewLeft.height, overviewRight.height),
    channels: 4,
    background: '#ff00ff',
  },
  limitInputPixels: false,
})
  .composite([
    { input: overviewStrip, left: 0, top: 0 },
    { input: overviewLeft.input, left: 0, top: CAPTION },
    { input: overviewRight.input, left: overviewWidth + GUTTER, top: CAPTION },
  ])
  .png()
  .toFile(join(outDir, 'overview.png'));

await rm(normalized, { force: true });

const overall = Number(((mismatchedTotal / (width * height)) * 100).toFixed(2));
const worstFirst = [...tiles].sort((a, b) => b.mismatchPercent - a.mismatchPercent);
const firstDivergence = tiles.find((tile) => tile.mismatchPercent >= 1) ?? null;
const report = {
  comparedAt: new Date().toISOString(),
  reference: { file: reference.file, width: reference.width, height: reference.height },
  build: {
    file: original.file,
    width: original.width,
    height: original.height,
    rescaledToReferenceWidth: original.width !== reference.width,
    heightAtReferenceWidth: build.height,
  },
  heightDeltaPx: build.height - reference.height,
  threshold,
  overallMismatchPercent: overall,
  firstDivergingTile: firstDivergence?.index ?? null,
  overview: 'overview.png',
  tiles,
  worstTiles: worstFirst.slice(0, 5).map((tile) => tile.index),
};
await writeFile(join(outDir, 'report.json'), `${JSON.stringify(report, null, 2)}\n`);

console.log(`Reference ${reference.width}x${reference.height}  Build ${original.width}x${original.height}`);
if (report.build.rescaledToReferenceWidth) {
  console.log(`Build rescaled to ${build.width}x${build.height} to match the reference width.`);
}
console.log(`Height delta: ${report.heightDeltaPx > 0 ? '+' : ''}${report.heightDeltaPx}px (build minus reference)`);
console.log(`Overall mismatch: ${overall}%`);
console.log('\nTile  y-range          mismatch');
for (const tile of tiles) {
  const range = `${tile.y}-${tile.y + tile.height}`.padEnd(16);
  console.log(`${String(tile.index).padStart(4)}  ${range} ${tile.mismatchPercent.toFixed(2).padStart(6)}%`);
}
if (firstDivergence) {
  console.log(
    `\nStart with tile ${firstDivergence.index}: it is the first one that diverges, and a height error there shifts everything below it.`,
  );
}
console.log(`Worst tiles: ${report.worstTiles.join(', ')}`);
console.log(`Open overview.png first, then the side-by-side tiles in ${outDir}`);

if (failAbove !== null && overall > failAbove) {
  console.error(`error: overall mismatch ${overall}% is above --fail-above ${failAbove}%`);
  process.exit(1);
}
