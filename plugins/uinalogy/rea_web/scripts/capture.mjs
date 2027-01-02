#!/usr/bin/env node
// Captures the reference for a public page through the Context.dev scrape API:
// full-page screenshots per viewport, plus copy, rendered HTML, image inventory, and metadata.
import { mkdir, writeFile } from 'node:fs/promises';
import { basename, dirname, extname, join, resolve } from 'node:path';
import { parseArgs } from 'node:util';
import {
  fail,
  formatBytes,
  loadApiKey,
  parseHttpUrl,
  pngSize,
  resolveViewports,
} from './lib/common.mjs';

const HELP = `Usage: node capture.mjs <url> [options]

Captures full-page reference screenshots and page evidence with Context.dev.
Needs CONTEXT_DEV_API_KEY in the environment or in .rea/.env.

Options:
  --out <dir>            Output directory (default: .rea/reference)
  --viewports <list>     Comma list of desktop,tablet,mobile (default: desktop,mobile)
  --desktop <WxH>        Desktop viewport (default: 1440x900)
  --tablet <WxH>         Tablet viewport (default: 834x1112)
  --mobile <WxH>         Mobile viewport (default: 390x844)
  --theme <light|dark>   Force a color scheme
  --wait-for <ms|css>    Milliseconds (0-30000) or a CSS selector to wait for (default: 2000)
  --scroll               Scroll the whole page before capture so lazy sections load.
                         Uses browser actions, which need a paid Context.dev plan.
  --dismiss-popups       Also close non-cookie popups
  --keep-cookie-banner   Leave the cookie banner in the screenshot
  --country <code>       Fetch from a country, for example us
  --max-age-ms <n>       Accept cached captures up to this age (default: 0, always fresh)
  --timeout <ms>         API deadline per request (default: 120000)
  --no-assets            Do not download the page's images
  --max-assets <n>       Maximum images to download (default: 80)
  --env-file <path>      File that holds CONTEXT_DEV_API_KEY
  -h, --help             Show this help
`;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    out: { type: 'string', default: '.rea/reference' },
    viewports: { type: 'string', default: 'desktop,mobile' },
    desktop: { type: 'string' },
    tablet: { type: 'string' },
    mobile: { type: 'string' },
    theme: { type: 'string' },
    'wait-for': { type: 'string', default: '2000' },
    scroll: { type: 'boolean', default: false },
    'dismiss-popups': { type: 'boolean', default: false },
    'keep-cookie-banner': { type: 'boolean', default: false },
    country: { type: 'string' },
    'max-age-ms': { type: 'string', default: '0' },
    timeout: { type: 'string', default: '120000' },
    'no-assets': { type: 'boolean', default: false },
    'max-assets': { type: 'string', default: '80' },
    'env-file': { type: 'string' },
    help: { type: 'boolean', short: 'h', default: false },
  },
});

if (values.help || positionals.length === 0) {
  console.log(HELP);
  process.exit(values.help ? 0 : 1);
}

const API_BASE = (process.env.CONTEXT_DEV_API_URL ?? 'https://api.context.dev/v1').replace(/\/+$/, '');
const SIGNUP_URL = 'https://link.context.dev/athrix';
const MAX_ASSET_BYTES = 15 * 1024 * 1024;

const target = parseHttpUrl(positionals[0], 'The website URL');
const viewports = resolveViewports(values.viewports, {
  desktop: values.desktop,
  tablet: values.tablet,
  mobile: values.mobile,
});
if (values.theme && !['light', 'dark'].includes(values.theme)) fail('--theme must be light or dark');

const timeoutMs = toInteger(values.timeout, '--timeout', 5000, 300000);
const maxAgeMs = toInteger(values['max-age-ms'], '--max-age-ms', 0, 31536000000);
const maxAssets = toInteger(values['max-assets'], '--max-assets', 0, 500);
const waitFor = /^\d+$/.test(values['wait-for'])
  ? toInteger(values['wait-for'], '--wait-for', 0, 30000)
  : values['wait-for'];

const credentials = loadApiKey(values['env-file']);
if (!credentials) {
  fail(
    [
      'no Context.dev API key found.',
      `For signup, send only this URL: ${SIGNUP_URL}`,
      'Ask the user for their key, then save it as',
      '  CONTEXT_DEV_API_KEY=<key>',
      'in .rea/.env, or export CONTEXT_DEV_API_KEY in the shell. Never commit or print the key.',
    ].join('\n'),
    2,
  );
}

function toInteger(value, label, min, max) {
  const number = Number(value);
  if (!Number.isInteger(number) || number < min || number > max) {
    fail(`${label} must be a whole number between ${min} and ${max}`);
  }
  return number;
}

function buildBody(viewport, withEvidence) {
  const sharedParams = {
    viewport: { width: viewport.width, height: viewport.height },
    waitFor,
    dismissCookies: !values['keep-cookie-banner'],
    dismissPopups: values['dismiss-popups'],
  };
  if (values.theme) sharedParams.theme = values.theme;
  if (values.country) sharedParams.country = values.country;
  if (values.scroll) {
    sharedParams.actions = [
      { type: 'scroll', direction: 'down', amount: 'viewport', maxScrolls: 40 },
      { type: 'scroll', direction: 'up', amount: 'max' },
      { type: 'wait', milliseconds: 800 },
    ];
  }
  const body = {
    url: target.href,
    formats: { screenshot: true },
    screenshotParams: { area: 'fullPage', format: 'png' },
    sharedParams,
    maxAgeMs,
    timeoutOpts: { milliseconds: timeoutMs, behavior: 'fail' },
  };
  if (withEvidence) {
    Object.assign(body.formats, { markdown: true, html: true, images: true });
    body.imageParams = { enrich: ['dimensions', 'classification'], dedupe: 'visual' };
  }
  return body;
}

function explainHttpError(status, payload) {
  const code = payload?.error_code ?? payload?.code ?? '';
  const message = payload?.message ?? 'no message';
  if (status === 401) {
    return `Context.dev rejected the API key (${code || 401}): ${message}\nAsk the user to check the key at https://context.dev/dashboard and update .rea/.env.`;
  }
  if (status === 403 && /PAID_PLAN/i.test(code)) {
    return `Context.dev refused this request on the current plan (${code}): ${message}\n--scroll uses browser actions, which need a paid plan. Run the capture again without --scroll.`;
  }
  if (status === 403) return `Context.dev denied the request (${code || 403}): ${message}`;
  if (status === 408) {
    return `Context.dev timed out (${code || 408}): ${message}\nRaise --timeout or lower --wait-for.`;
  }
  if (status === 429) return `Context.dev rate limit or credit limit reached (${code || 429}): ${message}`;
  return `Context.dev returned HTTP ${status} (${code || 'no code'}): ${message}`;
}

async function scrape(body) {
  const attempts = 3;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    let response;
    try {
      response = await fetch(`${API_BASE}/web/scrape`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${credentials.key}`,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs + 30000),
      });
    } catch (error) {
      if (attempt === attempts) fail(`could not reach Context.dev: ${error.message}`);
      await pause(attempt);
      continue;
    }
    const raw = await response.text();
    let payload = null;
    try {
      payload = JSON.parse(raw);
    } catch {
      // Non-JSON bodies only show up for gateway errors; handled through the status below.
    }
    if (response.ok && payload) return payload;
    const retryable = response.status >= 500 || response.status === 429;
    if (!retryable || attempt === attempts) fail(explainHttpError(response.status, payload));
    await pause(attempt);
  }
  return null;
}

function pause(attempt) {
  return new Promise((done) => setTimeout(done, 1500 * attempt));
}

function explainOutputFailure(name, output) {
  const hint = {
    WEBSITE_BLOCKED: 'The site blocked the capture. Retry later or with --country us.',
    CONTENT_TOO_LARGE:
      'The page is too tall for one screenshot (limit 20 MiB and 40 megapixels). Retry with a narrower viewport, for example --desktop 1280x800.',
    REQUEST_TIMEOUT: 'Raise --timeout or lower --wait-for.',
    ACTION_FAILED: 'The scroll action failed. Retry without --scroll.',
    NOT_FOUND: 'The page returned 404. Check the URL with the user.',
    INTERNAL_ERROR: 'Temporary Context.dev failure. Run the capture again.',
  }[output?.error_code];
  return `${name} failed (${output?.error_code ?? 'unknown'}): ${output?.message ?? 'no message'}${hint ? `\n${hint}` : ''}`;
}

function isPrivateHost(hostname) {
  return (
    hostname === 'localhost' ||
    hostname.endsWith('.local') ||
    hostname.endsWith('.internal') ||
    /^(127\.|10\.|192\.168\.|169\.254\.|0\.|172\.(1[6-9]|2\d|3[01])\.)/.test(hostname) ||
    hostname === '[::1]'
  );
}

const EXTENSION_BY_TYPE = {
  'image/png': '.png',
  'image/jpeg': '.jpg',
  'image/webp': '.webp',
  'image/avif': '.avif',
  'image/gif': '.gif',
  'image/svg+xml': '.svg',
  'image/x-icon': '.ico',
  'image/vnd.microsoft.icon': '.ico',
};

function assetName(index, url, contentType) {
  const type = contentType.split(';')[0].trim().toLowerCase();
  const pathName = url.protocol === 'data:' ? '' : decodeURIComponent(basename(url.pathname));
  const stem =
    pathName
      .replace(extname(pathName), '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 48) || 'image';
  const extension = EXTENSION_BY_TYPE[type] ?? (extname(pathName).toLowerCase() || '.bin');
  return `${String(index + 1).padStart(3, '0')}-${stem}${extension}`;
}

async function downloadAsset(image, index, directory) {
  const record = { ...image, file: null };
  let url;
  try {
    url = new URL(image.url);
  } catch {
    return { ...record, error: 'invalid URL' };
  }
  try {
    let bytes;
    let contentType;
    if (url.protocol === 'data:') {
      const match = /^data:([^;,]*)((?:;[^,]*)*),(.*)$/s.exec(image.url);
      if (!match) return { ...record, error: 'unreadable data URL' };
      contentType = match[1] || 'application/octet-stream';
      bytes = /;base64/i.test(match[2])
        ? Buffer.from(match[3], 'base64')
        : Buffer.from(decodeURIComponent(match[3]), 'utf8');
      record.url = `data:${contentType} (inline, ${bytes.length} bytes)`;
    } else {
      if (!['http:', 'https:'].includes(url.protocol)) return { ...record, error: 'unsupported scheme' };
      if (isPrivateHost(url.hostname)) return { ...record, error: 'private host skipped' };
      const response = await fetch(url, {
        headers: { 'User-Agent': 'Mozilla/5.0 (compatible; rea-website-capture/1.0)', Referer: target.origin },
        signal: AbortSignal.timeout(30000),
      });
      if (!response.ok) return { ...record, error: `HTTP ${response.status}` };
      contentType = response.headers.get('content-type') ?? 'application/octet-stream';
      bytes = Buffer.from(await response.arrayBuffer());
    }
    if (!/^image\//i.test(contentType)) return { ...record, error: `not an image (${contentType})` };
    if (bytes.length > MAX_ASSET_BYTES) return { ...record, error: 'larger than 15 MB, skipped' };
    const file = assetName(index, url, contentType);
    await writeFile(join(directory, file), bytes);
    return { ...record, file: `assets/${file}`, bytes: bytes.length, contentType };
  } catch (error) {
    return { ...record, error: error.message };
  }
}

async function downloadAssets(images, outDir) {
  const directory = join(outDir, 'assets');
  await mkdir(directory, { recursive: true });
  const queue = images.slice(0, maxAssets).map((image, index) => ({ image, index }));
  const results = new Array(queue.length);
  const workers = Array.from({ length: Math.min(6, queue.length) }, async () => {
    for (let job = queue.shift(); job; job = queue.shift()) {
      results[job.index] = await downloadAsset(job.image, job.index, directory);
    }
  });
  await Promise.all(workers);
  return results;
}

const outDir = values.out;
await mkdir(outDir, { recursive: true });
// Keeps a key saved in .rea/.env out of version control.
const workspace = dirname(resolve(outDir));
if (basename(workspace) === '.rea') {
  await writeFile(join(workspace, '.gitignore'), '.env\n', { flag: 'wx' }).catch(() => {});
}

console.log(`Capturing ${target.href}`);
console.log(`API key: found in ${credentials.source}`);

const manifest = {
  sourceUrl: target.href,
  finalUrl: null,
  capturedAt: new Date().toISOString(),
  provider: 'Context.dev POST /v1/web/scrape',
  options: {
    waitFor,
    theme: values.theme ?? null,
    scroll: values.scroll,
    dismissCookies: !values['keep-cookie-banner'],
    dismissPopups: values['dismiss-popups'],
    country: values.country ?? null,
    maxAgeMs,
  },
  viewports: [],
  evidence: {},
  creditsConsumed: 0,
  warnings: [],
};

for (const [index, viewport] of viewports.entries()) {
  const withEvidence = index === 0;
  process.stdout.write(`- ${viewport.name} ${viewport.width}x${viewport.height} full page ... `);
  const page = await scrape(buildBody(viewport, withEvidence));

  const shot = page.screenshot;
  if (!shot?.success || typeof shot.data !== 'string') {
    console.log('failed');
    fail(explainOutputFailure(`${viewport.name} screenshot`, shot));
  }
  const bytes = Buffer.from(shot.data.slice(shot.data.indexOf(',') + 1), 'base64');
  const size = pngSize(bytes);
  if (!size) fail(`${viewport.name} screenshot is not a PNG. Context.dev returned ${shot.data.slice(0, 30)}...`);
  const file = `${viewport.name}.png`;
  await writeFile(join(outDir, file), bytes);
  console.log(`${size.width}x${size.height}, ${formatBytes(bytes.length)}`);

  manifest.finalUrl ??= page.url ?? null;
  manifest.creditsConsumed += Number(page.key_metadata?.credits_consumed ?? 0);
  manifest.viewports.push({
    name: viewport.name,
    width: viewport.width,
    height: viewport.height,
    file,
    imageWidth: size.width,
    imageHeight: size.height,
    // Above 1 means the capture is denser than CSS pixels; compare.mjs rescales the build to match.
    scale: Number((size.width / viewport.width).toFixed(3)),
    requestId: page.request_id ?? null,
    cache: page.cache_metadata?.status ?? null,
  });
  if (page.isPartial) {
    manifest.warnings.push(`${viewport.name}: Context.dev marked the capture as partial; some content may not have rendered.`);
  }
  if (size.height <= viewport.height) {
    manifest.warnings.push(`${viewport.name}: the screenshot is only one viewport tall. Confirm the page really is that short.`);
  }

  if (!withEvidence) continue;

  if (page.markdown?.success) {
    await writeFile(join(outDir, 'page.md'), page.markdown.data);
    manifest.evidence.markdown = 'page.md';
  } else {
    manifest.warnings.push(explainOutputFailure('markdown', page.markdown));
  }
  if (page.html?.success) {
    await writeFile(join(outDir, 'page.html'), page.html.data);
    manifest.evidence.html = 'page.html';
  } else {
    manifest.warnings.push(explainOutputFailure('html', page.html));
  }
  await writeFile(join(outDir, 'metadata.json'), `${JSON.stringify(page.metadata ?? {}, null, 2)}\n`);
  manifest.evidence.metadata = 'metadata.json';

  if (page.images?.success && Array.isArray(page.images.data)) {
    let images = page.images.data;
    if (!values['no-assets'] && maxAssets > 0 && images.length > 0) {
      process.stdout.write(`- downloading up to ${Math.min(images.length, maxAssets)} of ${images.length} images ... `);
      const downloaded = await downloadAssets(images, outDir);
      images = [...downloaded, ...images.slice(maxAssets).map((image) => ({ ...image, file: null, error: 'over --max-assets' }))];
      const saved = downloaded.filter((image) => image.file).length;
      console.log(`${saved} saved, ${downloaded.length - saved} skipped`);
      manifest.evidence.assets = { directory: 'assets', saved, skipped: images.length - saved };
    }
    await writeFile(join(outDir, 'images.json'), `${JSON.stringify(images, null, 2)}\n`);
    manifest.evidence.images = 'images.json';
  } else {
    manifest.warnings.push(explainOutputFailure('images', page.images));
  }
}

await writeFile(join(outDir, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);

console.log(`\nReference saved to ${outDir}`);
console.log(`Final URL: ${manifest.finalUrl ?? target.href}`);
if (manifest.creditsConsumed) console.log(`Context.dev credits used: ${manifest.creditsConsumed}`);
for (const warning of manifest.warnings) console.log(`warning: ${warning}`);
console.log('Next: slice each screenshot with slice.mjs and inspect every tile.');
