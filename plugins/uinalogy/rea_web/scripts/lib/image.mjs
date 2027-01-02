import sharp from 'sharp';
import { fail } from './common.mjs';

// Full-page captures routinely exceed sharp's default pixel limit.
const OPEN = { limitInputPixels: false };

/** Marks rows that exist in one image but not the other, so missing content reads as a mismatch. */
export const FILLER = [255, 0, 255, 255];

export function open(file) {
  return sharp(file, OPEN);
}

export async function describe(file) {
  let meta;
  try {
    meta = await open(file).metadata();
  } catch (error) {
    fail(`cannot read image ${file}: ${error.message}`);
  }
  return { file, width: meta.width, height: meta.height };
}

/**
 * Returns an RGBA buffer of exactly width x height for the band starting at row y.
 * Rows past the end of the image are filled with FILLER.
 */
export async function readBand(image, y, height) {
  const { width } = image;
  const band = Buffer.alloc(width * height * 4);
  for (let offset = 0; offset < band.length; offset += 4) {
    band[offset] = FILLER[0];
    band[offset + 1] = FILLER[1];
    band[offset + 2] = FILLER[2];
    band[offset + 3] = FILLER[3];
  }
  const available = Math.min(height, image.height - y);
  if (available > 0) {
    const pixels = await open(image.file)
      .flatten({ background: '#ffffff' })
      .ensureAlpha()
      .extract({ left: 0, top: y, width, height: available })
      .raw()
      .toBuffer();
    pixels.copy(band, 0);
  }
  return band;
}

export function fromRaw(buffer, width, height) {
  return sharp(buffer, { raw: { width, height, channels: 4 }, ...OPEN });
}

export function escapeXml(value) {
  return String(value).replace(/[<>&"']/g, (char) => `&#${char.charCodeAt(0)};`);
}

/** A dark caption strip rendered as PNG. Text is skipped silently when the machine has no fonts. */
export async function caption(width, height, labels) {
  const texts = labels
    .map(
      ({ x, text }) =>
        `<text x="${x + 10}" y="${Math.round(height * 0.68)}" font-family="Helvetica, Arial, sans-serif" font-size="14" font-weight="600" fill="#ffffff">${escapeXml(text)}</text>`,
    )
    .join('');
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}"><rect width="100%" height="100%" fill="#111111"/>${texts}</svg>`;
  return sharp(Buffer.from(svg)).png().toBuffer();
}

/**
 * Lays labelled images out in a grid: one caption strip above each image, `columns` cells per row.
 * Images wider than `cellWidth` are scaled down; smaller ones keep their size.
 */
export async function contactSheet(items, file, { columns = 3, cellWidth = 480, gap = 12 } = {}) {
  if (items.length === 0) return null;
  const captionHeight = 24;
  const cells = await Promise.all(
    items.map(async ({ label, buffer }) => {
      const { data, info } = await sharp(buffer, OPEN)
        .resize({ width: cellWidth, withoutEnlargement: true })
        .png()
        .toBuffer({ resolveWithObject: true });
      return { label, data, width: info.width, height: info.height };
    }),
  );
  const composites = [];
  let top = gap;
  for (let start = 0; start < cells.length; start += columns) {
    const row = cells.slice(start, start + columns);
    for (const [column, cell] of row.entries()) {
      const left = gap + column * (cellWidth + gap);
      composites.push({ input: await caption(cellWidth, captionHeight, [{ x: 0, text: cell.label }]), left, top });
      composites.push({ input: cell.data, left, top: top + captionHeight });
    }
    top += captionHeight + Math.max(...row.map((cell) => cell.height)) + gap;
  }
  const used = Math.min(columns, cells.length);
  await sharp({
    create: { width: gap + used * (cellWidth + gap), height: top, channels: 4, background: '#2a2a2a' },
    limitInputPixels: false,
  })
    .composite(composites)
    .png()
    .toFile(file);
  return file;
}
