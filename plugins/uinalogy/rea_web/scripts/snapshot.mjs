#!/usr/bin/env node
// Screenshots the local build under the same conditions as the reference capture.
import { mkdir, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { parseArgs } from 'node:util';
import sharp from 'sharp';
import { launchBrowser } from './lib/browser.mjs';
import { fail, parseHttpUrl, resolveViewports } from './lib/common.mjs';

const HELP = `Usage: node snapshot.mjs <local-url> [options]

Takes full-page screenshots of the running build, for example http://localhost:3000.

Options:
  --out <dir>            Output directory (default: .rea/build)
  --viewports <list>     Comma list of desktop,tablet,mobile (default: desktop,mobile)
  --desktop <WxH>        Desktop viewport (default: 1440x900)
  --tablet <WxH>         Tablet viewport (default: 834x1112)
  --mobile <WxH>         Mobile viewport (default: 390x844)
  --theme <light|dark>   Emulated color scheme (default: light)
  --wait-for <ms|css>    Extra wait in milliseconds or a CSS selector that must be visible
  --reduced-motion       Emulate prefers-reduced-motion: reduce
  --no-scroll            Skip the scroll pass that triggers lazy content
  -h, --help             Show this help

Use the same viewport sizes that capture.mjs used, or the comparison is meaningless.
`;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    out: { type: 'string', default: '.rea/build' },
    viewports: { type: 'string', default: 'desktop,mobile' },
    desktop: { type: 'string' },
    tablet: { type: 'string' },
    mobile: { type: 'string' },
    theme: { type: 'string', default: 'light' },
    'wait-for': { type: 'string' },
    'reduced-motion': { type: 'boolean', default: false },
    'no-scroll': { type: 'boolean', default: false },
    help: { type: 'boolean', short: 'h', default: false },
  },
});

if (values.help || positionals.length === 0) {
  console.log(HELP);
  process.exit(values.help ? 0 : 1);
}

// Chromium cannot rasterize arbitrarily tall surfaces in one shot, so tall pages are captured in bands.
const BAND_HEIGHT = 4000;

const target = parseHttpUrl(positionals[0], 'The build URL');
const viewports = resolveViewports(values.viewports, {
  desktop: values.desktop,
  tablet: values.tablet,
  mobile: values.mobile,
});
if (!['light', 'dark'].includes(values.theme)) fail('--theme must be light or dark');

async function scrollThrough(page) {
  await page.evaluate(async () => {
    const pause = (ms) => new Promise((done) => setTimeout(done, ms));
    const step = Math.max(200, Math.floor(window.innerHeight * 0.8));
    for (let y = 0; y < document.documentElement.scrollHeight; y += step) {
      window.scrollTo(0, y);
      await pause(120);
    }
    window.scrollTo(0, 0);
    await pause(250);
  });
}

async function capture(page, viewport) {
  const pageHeight = await page.evaluate(() =>
    Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight ?? 0),
  );
  const height = Math.max(pageHeight, viewport.height);
  const bands = [];
  for (let y = 0; y < height; y += BAND_HEIGHT) {
    const bandHeight = Math.min(BAND_HEIGHT, height - y);
    const input = await page.screenshot({
      fullPage: true,
      clip: { x: 0, y, width: viewport.width, height: bandHeight },
      animations: 'disabled',
      caret: 'hide',
      scale: 'css',
      type: 'png',
    });
    bands.push({ input, left: 0, top: y });
  }
  if (bands.length === 1) return { buffer: bands[0].input, height };
  const buffer = await sharp({
    create: { width: viewport.width, height, channels: 4, background: '#ffffff' },
    limitInputPixels: false,
  })
    .composite(bands)
    .png()
    .toBuffer();
  return { buffer, height };
}

await mkdir(values.out, { recursive: true });
const browser = await launchBrowser();
const report = { url: target.href, capturedAt: new Date().toISOString(), theme: values.theme, viewports: [] };
let failed = false;

try {
  for (const viewport of viewports) {
    const context = await browser.newContext({
      viewport: { width: viewport.width, height: viewport.height },
      deviceScaleFactor: 1,
      colorScheme: values.theme,
      reducedMotion: values['reduced-motion'] ? 'reduce' : 'no-preference',
    });
    const page = await context.newPage();
    const consoleErrors = [];
    const failedRequests = [];
    page.on('console', (message) => {
      if (message.type() === 'error') consoleErrors.push(message.text());
    });
    page.on('pageerror', (error) => consoleErrors.push(String(error)));
    page.on('requestfailed', (request) => {
      failedRequests.push(`${request.url()} ${request.failure()?.errorText ?? ''}`.trim());
    });
    page.on('response', (response) => {
      if (response.status() >= 400) failedRequests.push(`${response.url()} HTTP ${response.status()}`);
    });

    process.stdout.write(`- ${viewport.name} ${viewport.width}x${viewport.height} ... `);
    try {
      const response = await page.goto(target.href, { waitUntil: 'load', timeout: 60000 });
      if (response && response.status() >= 400) {
        throw new Error(`the build answered HTTP ${response.status()}`);
      }
      await page.waitForLoadState('networkidle', { timeout: 15000 }).catch(() => {});
      if (!values['no-scroll']) await scrollThrough(page);
      if (values['wait-for']) {
        if (/^\d+$/.test(values['wait-for'])) await page.waitForTimeout(Number(values['wait-for']));
        else await page.waitForSelector(values['wait-for'], { state: 'visible', timeout: 30000 });
      }
      await page.waitForLoadState('networkidle', { timeout: 10000 }).catch(() => {});
      const fonts = await page.evaluate(async () => {
        await document.fonts.ready;
        return [...document.fonts]
          .filter((face) => face.status === 'loaded')
          .map((face) => `${face.family} ${face.weight} ${face.style}`);
      });
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      const { buffer, height } = await capture(page, viewport);
      const file = `${viewport.name}.png`;
      await writeFile(join(values.out, file), buffer);
      console.log(`${viewport.width}x${height}`);
      report.viewports.push({
        name: viewport.name,
        width: viewport.width,
        height: viewport.height,
        file,
        imageWidth: viewport.width,
        imageHeight: height,
        horizontalOverflowPx: Math.max(0, overflow),
        loadedFonts: [...new Set(fonts)],
        consoleErrors,
        failedRequests: [...new Set(failedRequests)],
      });
      if (overflow > 0) console.log(`  warning: the page overflows horizontally by ${overflow}px`);
      if (consoleErrors.length) console.log(`  warning: ${consoleErrors.length} console error(s), see snapshot.json`);
      if (failedRequests.length) console.log(`  warning: ${failedRequests.length} failed request(s), see snapshot.json`);
    } catch (error) {
      failed = true;
      console.log('failed');
      console.error(`error: ${viewport.name}: ${error.message.split('\n')[0]}`);
      if (/ERR_CONNECTION_REFUSED/.test(error.message)) {
        console.error(`Nothing is listening at ${target.origin}. Start the dev server first.`);
      }
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}

await writeFile(join(values.out, 'snapshot.json'), `${JSON.stringify(report, null, 2)}\n`);
if (failed) process.exit(1);
console.log(`\nBuild screenshots saved to ${values.out}`);
