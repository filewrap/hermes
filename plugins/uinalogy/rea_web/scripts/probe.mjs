#!/usr/bin/env node
// Records how a page moves and what works on it: load and scroll animations, looping motion,
// hover and press states, and interactive widgets (tabs, accordions, carousels, media).
// Run it on the original site for evidence and on the build for verification.
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { parseArgs } from 'node:util';
import { launchBrowser } from './lib/browser.mjs';
import { fail, parseHttpUrl, parseSize } from './lib/common.mjs';
import { contactSheet } from './lib/image.mjs';

const HELP = `Usage: node probe.mjs <url> [options]

Observes motion and interaction on a page in a local headless browser.

Options:
  --out <dir>          Output directory (default: .rea/motion/reference)
  --viewport <WxH>     Viewport (default: 1440x900)
  --max-hover <n>      Interactive elements to hover (default: 40)
  --no-interact        Do not click tabs, accordions, or carousel buttons
  --reduced-motion     Emulate prefers-reduced-motion: reduce
  --against <file>     A report.json from another probe run; prints a count comparison
  -h, --help           Show this help

Writes report.json, summary.md, and contact sheets: load-filmstrip.png, scroll-reveals.png,
hover-states.png, tabs-N.png, accordion-N.png, carousel-N.png.

The probe only reads. After the page has loaded it blocks every non-GET request, never
submits forms, and never follows links.
`;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: {
    out: { type: 'string', default: '.rea/motion/reference' },
    viewport: { type: 'string', default: '1440x900' },
    'max-hover': { type: 'string', default: '40' },
    'no-interact': { type: 'boolean', default: false },
    'reduced-motion': { type: 'boolean', default: false },
    against: { type: 'string' },
    help: { type: 'boolean', short: 'h', default: false },
  },
});

if (values.help || positionals.length === 0) {
  console.log(HELP);
  process.exit(values.help ? 0 : 1);
}

const target = parseHttpUrl(positionals[0], 'The page URL');
const viewport = parseSize(values.viewport, '--viewport');
const maxHover = Number(values['max-hover']);
if (!Number.isInteger(maxHover) || maxHover < 0 || maxHover > 200) fail('--max-hover must be a whole number from 0 to 200');
const outDir = values.out;

let baseline = null;
if (values.against) {
  try {
    baseline = JSON.parse(await readFile(values.against, 'utf8'));
  } catch (error) {
    fail(`cannot read --against ${values.against}: ${error.message}`);
  }
}

/** Runs inside the page before any of its scripts. Everything here must be self-contained. */
function installProbe() {
  if (window.__rea) return;
  const STYLE_KEYS = [
    'color', 'backgroundColor', 'backgroundImage', 'backgroundPosition', 'backgroundSize',
    'borderTopColor', 'borderBottomColor', 'borderTopWidth', 'boxShadow', 'outlineColor', 'outlineWidth',
    'transform', 'translate', 'scale', 'rotate', 'opacity', 'filter', 'backdropFilter', 'clipPath',
    'textDecorationLine', 'textDecorationColor', 'letterSpacing', 'fill', 'stroke', 'width', 'height',
  ];
  const INTERACTIVE = 'a[href], button, [role="button"], [role="tab"], summary, input[type="submit"], input[type="button"], [class*="card" i], [class*="btn" i]';
  const nodes = [];
  const styleMutations = new Map();
  const round = (value) => Math.round(value * 10) / 10;

  new MutationObserver((records) => {
    for (const record of records) {
      const style = record.target.getAttribute('style') || '';
      if (/transform|opacity|clip-path|translate|scale|rotate/.test(style)) {
        styleMutations.set(record.target, (styleMutations.get(record.target) || 0) + 1);
      }
    }
  }).observe(document, { attributes: true, attributeFilter: ['style'], subtree: true });

  function selectorOf(element) {
    if (!(element instanceof Element)) return null;
    const parts = [];
    for (let node = element; node && node.nodeType === 1 && parts.length < 5; node = node.parentElement) {
      if (node.id && /^[A-Za-z][\w-]*$/.test(node.id)) {
        parts.unshift(`#${node.id}`);
        break;
      }
      const tag = node.tagName.toLowerCase();
      const parent = node.parentElement;
      if (!parent) {
        parts.unshift(tag);
        break;
      }
      const twins = [...parent.children].filter((child) => child.tagName === node.tagName);
      parts.unshift(twins.length > 1 ? `${tag}:nth-of-type(${twins.indexOf(node) + 1})` : tag);
    }
    return parts.join(' > ');
  }

  function labelOf(element) {
    const text = element.getAttribute('aria-label') || element.innerText || element.textContent || element.getAttribute('alt') || '';
    return text.replace(/\s+/g, ' ').trim().slice(0, 60);
  }

  function describe(element) {
    if (!(element instanceof Element)) return null;
    const box = element.getBoundingClientRect();
    return {
      tag: element.tagName.toLowerCase(),
      role: element.getAttribute('role'),
      label: labelOf(element),
      selector: selectorOf(element),
      rect: {
        x: round(box.left + window.scrollX),
        y: round(box.top + window.scrollY),
        width: round(box.width),
        height: round(box.height),
      },
    };
  }

  function isVisible(element) {
    const box = element.getBoundingClientRect();
    if (box.width < 8 || box.height < 8) return false;
    const style = getComputedStyle(element);
    return style.visibility !== 'hidden' && style.display !== 'none' && Number(style.opacity) > 0.05;
  }

  function styleOf(element) {
    const computed = getComputedStyle(element);
    const picked = {};
    for (const key of STYLE_KEYS) picked[key] = computed[key];
    return picked;
  }

  function register(element) {
    const existing = nodes.indexOf(element);
    if (existing >= 0) return existing;
    nodes.push(element);
    return nodes.length - 1;
  }

  /** Splits a CSS list on commas that are not inside parentheses, so cubic-bezier(...) stays whole. */
  function splitList(value) {
    const items = [];
    let depth = 0;
    let current = '';
    for (const char of String(value)) {
      if (char === '(') depth += 1;
      if (char === ')') depth -= 1;
      if (char === ',' && depth === 0) {
        items.push(current.trim());
        current = '';
      } else current += char;
    }
    if (current.trim()) items.push(current.trim());
    return items;
  }

  // The effect's own easing is always "linear" for CSS-driven motion; the authored curve lives in the computed style.
  function authoredEasing(animation, effect, fallback) {
    try {
      const style = getComputedStyle(effect.target, effect.pseudoElement || undefined);
      const pick = (names, easings, name) => {
        const list = splitList(names);
        const curves = splitList(easings);
        const at = Math.max(0, list.indexOf(name) >= 0 ? list.indexOf(name) : list.indexOf('all'));
        return curves[at % curves.length] || fallback;
      };
      if (animation.transitionProperty) return pick(style.transitionProperty, style.transitionTimingFunction, animation.transitionProperty);
      if (animation.animationName) return pick(style.animationName, style.animationTimingFunction, animation.animationName);
    } catch {
      // Detached targets cannot be styled; fall through to the effect's value.
    }
    return fallback;
  }

  function animations() {
    return document
      .getAnimations()
      .map((animation) => {
        const effect = animation.effect;
        if (!effect || !(effect.target instanceof Element)) return null;
        const timing = effect.getComputedTiming();
        let keyframes = [];
        try {
          keyframes = effect
            .getKeyframes()
            .slice(0, 8)
            .map((frame) => {
              const entry = {};
              for (const [key, value] of Object.entries(frame)) {
                if (key === 'composite' || key === 'offset') continue;
                if (key === 'computedOffset') entry.offset = value;
                else entry[key] = String(value).slice(0, 160);
              }
              return entry;
            });
        } catch {
          // Some effects refuse to expose keyframes; timing alone is still useful.
        }
        const kind = animation.constructor.name;
        const name = animation.animationName || animation.transitionProperty || animation.id || 'script';
        return {
          kind,
          name,
          target: describe(effect.target),
          pseudo: effect.pseudoElement || null,
          durationMs: typeof timing.duration === 'number' ? round(timing.duration) : String(timing.duration),
          delayMs: round(timing.delay),
          iterations: timing.iterations === Infinity ? 'infinite' : timing.iterations,
          direction: timing.direction,
          fill: timing.fill,
          easing: authoredEasing(animation, effect, timing.easing),
          keyframes,
          key: `${kind}|${name}|${selectorOf(effect.target)}|${effect.pseudoElement || ''}`,
        };
      })
      .filter(Boolean);
  }

  function scriptDriven(minimum) {
    return [...styleMutations]
      .filter(([element, count]) => count >= minimum && element.isConnected)
      .sort((a, b) => b[1] - a[1])
      .slice(0, 25)
      .map(([element, count]) => ({
        target: describe(element),
        styleWrites: count,
        inlineStyle: (element.getAttribute('style') || '').slice(0, 180),
      }));
  }

  function libraries() {
    const found = [];
    const check = (name, test) => {
      try {
        if (test()) found.push(name);
      } catch {
        // A hostile getter on window must not stop the probe.
      }
    };
    const has = (selector) => !!document.querySelector(selector);
    check('GSAP', () => !!window.gsap || !!window.TweenMax);
    check('GSAP ScrollTrigger', () => !!window.ScrollTrigger);
    check('Lenis smooth scroll', () => !!window.lenis || document.documentElement.classList.contains('lenis'));
    check('Locomotive Scroll', () => has('[data-scroll-container]'));
    check('Motion (Framer Motion)', () => has('[data-projection-id], [data-framer-appear-id], [data-framer-name]'));
    check('AOS', () => has('[data-aos]'));
    check('anime.js', () => !!window.anime);
    check('Swiper', () => has('.swiper, .swiper-container'));
    check('Embla', () => has('.embla, [class*="embla__"]'));
    check('Splide', () => has('.splide'));
    check('Slick', () => has('.slick-slider'));
    check('Flickity', () => has('.flickity-enabled'));
    check('Keen Slider', () => has('.keen-slider'));
    check('Lottie', () => !!window.lottie || has('lottie-player, dotlottie-player, dotlottie-wc'));
    check('Rive', () => !!window.rive);
    check('Spline', () => has('spline-viewer'));
    check('Three.js', () => !!window.THREE);
    check('Webflow interactions', () => !!window.Webflow);
    check('Barba page transitions', () => !!window.barba);
    return found;
  }

  function stickyBars() {
    return [...document.querySelectorAll('header, nav, [class*="header" i], [class*="navbar" i], body > div, body > div > div')]
      .filter((element) => {
        const style = getComputedStyle(element);
        const box = element.getBoundingClientRect();
        return (
          (style.position === 'fixed' || style.position === 'sticky') &&
          box.top < 200 &&
          box.height < 300 &&
          box.width > window.innerWidth * 0.4 &&
          isVisible(element)
        );
      })
      .slice(0, 3)
      .map((element) => ({ index: register(element), target: describe(element), styles: styleOf(element) }));
  }

  function hoverCandidates(limit) {
    const groups = new Map();
    const LOOSE = '[class*="card" i], [class*="btn" i]';
    for (const element of document.querySelectorAll(INTERACTIVE)) {
      if (!isVisible(element)) continue;
      // A wrapper such as ".cards" matches the loose class test but is not itself interactive.
      if (!element.matches('a, button, [role], summary, input') && element.querySelectorAll(LOOSE).length >= 2) continue;
      const className = typeof element.className === 'string' ? element.className : '';
      const group = `${element.tagName}|${className}`;
      if (!groups.has(group)) groups.set(group, element);
    }
    return [...groups.values()].slice(0, limit).map((element) => {
      const style = getComputedStyle(element);
      return {
        index: register(element),
        ...describe(element),
        cursor: style.cursor,
        transition: {
          property: style.transitionProperty,
          duration: style.transitionDuration,
          easing: style.transitionTimingFunction,
          delay: style.transitionDelay,
        },
      };
    });
  }

  function snap(index) {
    const element = nodes[index];
    const parts = [...element.querySelectorAll('svg, img, span, i, p, div')].slice(0, 12);
    return {
      self: styleOf(element),
      parts: parts.map((part) => ({ selector: selectorOf(part), styles: styleOf(part) })),
    };
  }

  function center(index) {
    const element = nodes[index];
    element.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    const box = element.getBoundingClientRect();
    const x = box.left + box.width / 2;
    const y = box.top + box.height / 2;
    const hit = document.elementFromPoint(x, y);
    return {
      x: box.left,
      y: box.top,
      width: box.width,
      height: box.height,
      reachable: !!hit && (hit === element || element.contains(hit) || hit.contains(element)),
    };
  }

  function commonAncestor(a, b) {
    for (let node = a; node; node = node.parentElement) if (node.contains(b)) return node;
    return a;
  }

  function signature(index) {
    const element = nodes[index];
    const scrollers = [element, ...element.querySelectorAll('*')]
      .slice(0, 400)
      .filter((node) => node.scrollWidth > node.clientWidth + 20)
      .map((node) => Math.round(node.scrollLeft));
    const transforms = [element.firstElementChild, element.firstElementChild?.firstElementChild]
      .filter(Boolean)
      .map((node) => getComputedStyle(node).transform);
    const active = [...element.querySelectorAll('[aria-selected="true"], [aria-current="true"], [aria-expanded="true"], [open], [data-state="active"], [data-state="open"], .swiper-slide-active, .is-active, .is-selected')]
      .map((node) => selectorOf(node));
    const visibleText = [...element.querySelectorAll('*')]
      .slice(0, 600)
      .filter((node) => node.children.length === 0 && isVisible(node))
      .map((node) => (node.textContent || '').trim())
      .join(' ')
      .replace(/\s+/g, ' ')
      .slice(0, 800);
    return JSON.stringify([visibleText, active, scrollers, transforms, Math.round(element.getBoundingClientRect().height)]);
  }

  function widgets() {
    const tablists = [...document.querySelectorAll('[role="tablist"]')]
      .filter(isVisible)
      .map((list) => {
        const tabs = [...list.querySelectorAll('[role="tab"]')].filter(isVisible);
        if (tabs.length < 2) return null;
        const selected = tabs.find((tab) => tab.getAttribute('aria-selected') === 'true') || tabs[0];
        const panelId = selected.getAttribute('aria-controls');
        const panel = (panelId && document.getElementById(panelId)) || list.parentElement?.querySelector('[role="tabpanel"]');
        const region = panel ? commonAncestor(list, panel) : list.parentElement || list;
        return {
          index: register(list),
          regionIndex: register(region),
          target: describe(list),
          orientation: list.getAttribute('aria-orientation') || 'horizontal',
          hasPanel: !!panel,
          tabs: tabs.map((tab) => ({
            index: register(tab),
            label: labelOf(tab),
            selected: tab.getAttribute('aria-selected') === 'true',
          })),
        };
      })
      .filter(Boolean);

    const disclosureButtons = [...document.querySelectorAll('button[aria-expanded][aria-controls], [role="button"][aria-expanded][aria-controls]')]
      .filter((button) => isVisible(button) && !button.closest('header, nav') && !button.hasAttribute('aria-haspopup'))
      .map((button) => ({
        kind: 'aria',
        index: register(button),
        regionIndex: register(button.parentElement?.parentElement || button.parentElement || button),
        label: labelOf(button),
        expanded: button.getAttribute('aria-expanded') === 'true',
      }));
    const detailsItems = [...document.querySelectorAll('details > summary')]
      .filter(isVisible)
      .map((summary) => ({
        kind: 'details',
        index: register(summary),
        regionIndex: register(summary.parentElement),
        label: labelOf(summary),
        expanded: summary.parentElement.open,
      }));

    const carouselSelector = '[aria-roledescription="carousel"], .swiper, .swiper-container, .embla, .splide, .slick-slider, .keen-slider, .flickity-enabled, [data-carousel]';
    const snapScrollers = [...document.querySelectorAll('div, ul, ol, section')].filter((element) => {
      if (element.scrollWidth <= element.clientWidth + 40) return false;
      return getComputedStyle(element).scrollSnapType !== 'none' && isVisible(element);
    });
    const carouselRoots = [...new Set([...document.querySelectorAll(carouselSelector), ...snapScrollers])]
      .filter(isVisible)
      .filter((element, _, all) => !all.some((other) => other !== element && other.contains(element)));
    const carousels = carouselRoots.map((root) => {
      const scope = root.matches(carouselSelector) ? root : root.parentElement || root;
      const buttons = [...scope.querySelectorAll('button, [role="button"]')].filter(isVisible);
      const named = (pattern) => buttons.find((button) => pattern.test(`${button.getAttribute('aria-label') || ''} ${button.className} ${button.textContent}`));
      const next = named(/next|forward|right/i);
      const previous = named(/prev|back|left/i);
      const track = snapScrollers.find((scroller) => root.contains(scroller) || scroller === root) || root;
      return {
        index: register(scope),
        target: describe(scope),
        slides: track.children.length > 1 ? track.children.length : track.firstElementChild?.children.length || 0,
        scrollSnap: getComputedStyle(track).scrollSnapType !== 'none',
        nextIndex: next ? register(next) : null,
        hasPrevious: !!previous,
        dots: scope.querySelectorAll('[role="tab"], [class*="dot" i], [class*="bullet" i]').length,
      };
    });

    const videos = [...document.querySelectorAll('video')].map((video) => ({
      target: describe(video),
      autoplay: video.autoplay,
      loop: video.loop,
      muted: video.muted,
      controls: video.controls,
      playsInline: video.playsInline,
      poster: video.poster || null,
      source: video.currentSrc || video.querySelector('source')?.src || null,
    }));
    const embeds = [...document.querySelectorAll('iframe')]
      .filter(isVisible)
      .map((frame) => {
        let host = null;
        try {
          host = new URL(frame.src, location.href).hostname;
        } catch {
          // An iframe without a usable src is still worth listing.
        }
        return { target: describe(frame), host };
      });
    const canvases = [...document.querySelectorAll('canvas, lottie-player, dotlottie-player, dotlottie-wc, spline-viewer')]
      .filter(isVisible)
      .map((element) => describe(element));
    const menus = [...document.querySelectorAll('header [aria-haspopup], nav [aria-haspopup], header [aria-expanded], nav [aria-expanded]')]
      .filter(isVisible)
      .slice(0, 12)
      .map((element) => ({ label: labelOf(element), selector: selectorOf(element) }));
    const count = (selector) => [...document.querySelectorAll(selector)].filter(isVisible).length;

    return {
      tablists,
      disclosures: [...disclosureButtons, ...detailsItems],
      carousels,
      videos,
      embeds,
      canvases,
      menus,
      controls: {
        textInputs: count('input:not([type]), input[type="text"], input[type="email"], input[type="search"], textarea'),
        switches: count('[role="switch"], input[type="checkbox"]'),
        radioGroups: count('[role="radiogroup"]'),
        rangeSliders: count('input[type="range"], [role="slider"]'),
        selects: count('select, [role="combobox"]'),
        forms: count('form'),
      },
    };
  }

  window.__rea = {
    animations,
    scriptDriven,
    scriptWrites: () => [...styleMutations.values()].reduce((sum, count) => sum + count, 0),
    libraries,
    stickyBars,
    hoverCandidates,
    snap,
    center,
    signature,
    widgets,
    node: (index) => nodes[index],
    styles: (indexes) => indexes.map((index) => styleOf(nodes[index])),
    attribute: (index, name) => nodes[index].getAttribute(name),
    isOpen: (index) => {
      const element = nodes[index];
      return element.tagName === 'SUMMARY' ? element.parentElement.open : element.getAttribute('aria-expanded') === 'true';
    },
    focusMoved: (index) => document.activeElement !== nodes[index] && document.activeElement?.getAttribute('role') === 'tab',
  };
}

function diffStyles(before, after) {
  const changed = {};
  for (const key of Object.keys(after)) {
    if (before[key] !== after[key]) changed[key] = { from: before[key], to: after[key] };
  }
  return changed;
}

/** Drops properties that only changed because they inherit the text color (borders, outline, underline, fill). */
function withoutColorEchoes(changes) {
  const color = changes.color;
  if (!color) return changes;
  return Object.fromEntries(
    Object.entries(changes).filter(([key, change]) => key === 'color' || change.from !== color.from || change.to !== color.to),
  );
}

function hasKeys(object) {
  return Object.keys(object).length > 0;
}

const pause = (ms) => new Promise((done) => setTimeout(done, ms));

await mkdir(outDir, { recursive: true });
const browser = await launchBrowser();
const context = await browser.newContext({
  viewport,
  deviceScaleFactor: 1,
  reducedMotion: values['reduced-motion'] ? 'reduce' : 'no-preference',
});
await context.addInitScript(installProbe);
const page = await context.newPage();
page.on('popup', (popup) => popup.close().catch(() => {}));
page.on('dialog', (dialog) => dialog.dismiss().catch(() => {}));

const inPage = (fn, arg) => page.evaluate(fn, arg);
const report = {
  url: target.href,
  probedAt: new Date().toISOString(),
  viewport,
  reducedMotion: values['reduced-motion'],
  warnings: [],
};
const sheets = {};

async function clipShot(rect, pad = 14) {
  const x = Math.max(0, Math.floor(rect.x - pad));
  const y = Math.max(0, Math.floor(rect.y - pad));
  const width = Math.min(viewport.width - x, Math.ceil(rect.width + pad * 2));
  const height = Math.min(viewport.height - y, Math.ceil(rect.height + pad * 2));
  if (width < 8 || height < 8) return null;
  return page.screenshot({ clip: { x, y, width, height }, type: 'png', caret: 'hide' });
}

async function saveSheet(name, items, options) {
  const usable = items.filter((item) => item.buffer);
  if (usable.length === 0) return;
  const file = `${name}.png`;
  await contactSheet(usable, join(outDir, file), options);
  sheets[name] = file;
}

const leftPage = () => page.url().split('#')[0] !== report.finalUrl.split('#')[0];

try {
  // --- Load: what plays when the page first appears -------------------------------------------
  process.stdout.write('- loading and recording the first seconds ... ');
  let response;
  try {
    response = await page.goto(target.href, { waitUntil: 'commit', timeout: 60000 });
  } catch (error) {
    await browser.close();
    fail(
      /ERR_CONNECTION_REFUSED/.test(error.message)
        ? `nothing is listening at ${target.origin}. Start the dev server first.`
        : `could not open ${target.href}: ${error.message.split('\n')[0]}`,
    );
  }
  if (response && response.status() >= 400) {
    await browser.close();
    fail(
      `${target.href} answered HTTP ${response.status()} to a local browser.\n` +
        'If this is the original site, it may be blocking automated browsers. Do not try to get around that.\n' +
        'Build motion from the screenshots and page.html instead, and record it as inferred.',
    );
  }
  const committed = Date.now();
  const frames = [];
  const onLoad = new Map();
  for (const mark of [150, 450, 900, 1500, 2300, 3300]) {
    await pause(Math.max(0, mark - (Date.now() - committed)));
    const buffer = await page.screenshot({ type: 'png', caret: 'hide' }).catch(() => null);
    frames.push({ label: `${Date.now() - committed} ms after navigation`, buffer });
    const running = await inPage(() => window.__rea?.animations() ?? []).catch(() => []);
    for (const animation of running) if (!onLoad.has(animation.key)) onLoad.set(animation.key, animation);
  }
  await page.waitForLoadState('load', { timeout: 30000 }).catch(() => {});
  await page.waitForLoadState('networkidle', { timeout: 8000 }).catch(() => {});
  report.finalUrl = page.url();
  console.log(`${onLoad.size} animation(s)`);
  await saveSheet('load-filmstrip', frames, { columns: 3, cellWidth: 480 });

  // From here on the probe must not change anything on the server it is looking at.
  await context.route('**/*', (route) =>
    ['GET', 'HEAD', 'OPTIONS'].includes(route.request().method()) ? route.continue() : route.abort(),
  );

  const settled = await inPage(() => window.__rea.animations());
  report.libraries = await inPage(() => window.__rea.libraries());
  report.onLoad = [...onLoad.values()].filter((animation) => animation.iterations !== 'infinite');
  report.loops = [...new Map([...onLoad.values(), ...settled].map((a) => [a.key, a])).values()].filter(
    (animation) => animation.iterations === 'infinite',
  );

  // --- Scroll: reveals, sticky bars, and script-driven motion ----------------------------------
  process.stdout.write('- scrolling through the page ... ');
  const seen = new Set([...onLoad.keys(), ...settled.map((animation) => animation.key)]);
  const pageHeight = await inPage(() => document.documentElement.scrollHeight);
  const bars = await inPage(() => window.__rea.stickyBars());
  const writesBeforeScroll = await inPage(() => window.__rea.scriptWrites());
  const step = Math.round(viewport.height * 0.75);
  const scrollTriggered = [];
  const revealFrames = [];
  let barsChecked = false;
  for (let y = step, steps = 0; y < pageHeight - 1 && steps < 60; y += step, steps += 1) {
    await inPage((top) => window.scrollTo({ top, behavior: 'instant' }), y);
    await pause(90);
    const early = await inPage(() => window.__rea.animations());
    const fresh = early.filter((animation) => !seen.has(animation.key));
    const earlyShot = fresh.length > 0 && revealFrames.length < 12 ? await page.screenshot({ type: 'png' }) : null;
    await pause(650);
    const late = await inPage(() => window.__rea.animations());
    for (const animation of late) {
      if (!seen.has(animation.key) && !fresh.some((item) => item.key === animation.key)) fresh.push(animation);
    }
    for (const animation of fresh) seen.add(animation.key);
    if (earlyShot) {
      revealFrames.push({ label: `scroll ${y}px, just arrived`, buffer: earlyShot });
      revealFrames.push({ label: `scroll ${y}px, 0.7 s later`, buffer: await page.screenshot({ type: 'png' }) });
    }
    if (fresh.length > 0) scrollTriggered.push({ scrollY: y, animations: fresh.slice(0, 40), total: fresh.length });
    if (!barsChecked && bars.length > 0) {
      barsChecked = true;
      const after = await inPage((indexes) => window.__rea.styles(indexes), bars.map((bar) => bar.index));
      report.stickyBars = bars.map((bar, index) => ({
        target: bar.target,
        changesOnScroll: diffStyles(bar.styles, after[index]),
      }));
    }
  }
  report.stickyBars ??= bars.map((bar) => ({ target: bar.target, changesOnScroll: {} }));
  report.scrollTriggered = scrollTriggered;
  report.scriptDriven = await inPage(() => window.__rea.scriptDriven(6));
  report.scriptWritesDuringScroll = (await inPage(() => window.__rea.scriptWrites())) - writesBeforeScroll;
  await inPage(() => window.scrollTo({ top: 0, behavior: 'instant' }));
  await pause(400);
  console.log(`${scrollTriggered.reduce((sum, entry) => sum + entry.total, 0)} scroll-triggered animation(s)`);
  await saveSheet('scroll-reveals', revealFrames, { columns: 2, cellWidth: 640 });

  // --- Hover and press: micro-interactions ----------------------------------------------------
  process.stdout.write('- hovering interactive elements ... ');
  const candidates = maxHover > 0 ? await inPage((limit) => window.__rea.hoverCandidates(limit), maxHover) : [];
  const hoverItems = [];
  const hoverFrames = [];
  let pressTested = 0;
  for (const candidate of candidates) {
    const rect = await inPage((index) => window.__rea.center(index), candidate.index);
    await pause(250);
    const box = await inPage((index) => window.__rea.center(index), candidate.index);
    const entry = { ...candidate, index: undefined, hover: {}, hoverParts: [], hoverTransitions: [], press: null };
    if (!box.reachable || !rect.reachable) {
      entry.skipped = 'covered by another element';
      hoverItems.push(entry);
      continue;
    }
    const point = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    await page.mouse.move(1, 1);
    await pause(60);
    const idle = await inPage(() => window.__rea.animations().map((animation) => animation.key));
    const before = await inPage((index) => window.__rea.snap(index), candidate.index);
    const beforeShot = await clipShot(box);
    await page.mouse.move(point.x, point.y, { steps: 3 });
    await pause(70);
    const started = await inPage(() => window.__rea.animations());
    entry.hoverTransitions = started
      .filter((animation) => !idle.includes(animation.key))
      .slice(0, 12)
      .map(({ key, keyframes, ...rest }) => rest);
    await pause(480);
    const after = await inPage((index) => window.__rea.snap(index), candidate.index);
    entry.hover = withoutColorEchoes(diffStyles(before.self, after.self));
    entry.hoverParts = after.parts
      .map((part, index) => ({
        selector: part.selector,
        changes: withoutColorEchoes(diffStyles(before.parts[index]?.styles ?? {}, part.styles)),
      }))
      .filter((part) => hasKeys(part.changes));
    const changed = hasKeys(entry.hover) || entry.hoverParts.length > 0 || entry.hoverTransitions.length > 0;
    if (changed && hoverFrames.length < 40) {
      const name = candidate.label || candidate.selector;
      hoverFrames.push({ label: `${name}: rest`, buffer: beforeShot });
      hoverFrames.push({ label: `${name}: hover`, buffer: await clipShot(box) });
    }
    if (pressTested < 12 && ['a', 'button'].includes(candidate.tag)) {
      pressTested += 1;
      await page.mouse.down();
      await pause(160);
      const pressed = await inPage((index) => window.__rea.snap(index), candidate.index);
      // Releasing away from the element shows the pressed style without triggering a click.
      await page.mouse.move(1, 1);
      await page.mouse.up();
      entry.press = withoutColorEchoes(diffStyles(after.self, pressed.self));
    } else {
      await page.mouse.move(1, 1);
    }
    await pause(120);
    hoverItems.push(entry);
    if (leftPage()) {
      report.warnings.push('The page navigated during the hover pass; hover results are incomplete.');
      break;
    }
  }
  report.hover = hoverItems;
  const hoverChanged = hoverItems.filter((item) => hasKeys(item.hover) || item.hoverParts.length > 0 || item.hoverTransitions.length > 0);
  console.log(`${hoverChanged.length} of ${hoverItems.length} respond`);
  await saveSheet('hover-states', hoverFrames, { columns: 4, cellWidth: 330 });

  // --- Widgets: what is interactive, and does it work ------------------------------------------
  process.stdout.write('- checking interactive widgets ... ');
  const found = leftPage() ? null : await inPage(() => window.__rea.widgets());
  const widgets = found ?? { tablists: [], disclosures: [], carousels: [], videos: [], embeds: [], canvases: [], menus: [], controls: {} };
  const interact = !values['no-interact'] && found;
  const click = async (index) => {
    const handle = await page.evaluateHandle((id) => window.__rea.node(id), index);
    try {
      await handle.asElement().click({ timeout: 3000 });
      return null;
    } catch (error) {
      return error.message.split('\n')[0];
    } finally {
      await handle.dispose();
    }
  };

  for (const [number, tablist] of widgets.tablists.entries()) {
    tablist.tested = false;
    if (!interact || number >= 4) continue;
    const framesForList = [];
    let previous = await inPage((index) => window.__rea.signature(index), tablist.regionIndex);
    let changes = 0;
    for (const tab of tablist.tabs.slice(0, 6)) {
      const box = await inPage((index) => window.__rea.center(index), tablist.regionIndex);
      tab.clickError = await click(tab.index);
      await pause(550);
      const current = await inPage((index) => window.__rea.signature(index), tablist.regionIndex);
      tab.changedContent = current !== previous;
      tab.selectedAfterClick = (await inPage(([index, name]) => window.__rea.attribute(index, name), [tab.index, 'aria-selected'])) === 'true';
      if (tab.changedContent) changes += 1;
      previous = current;
      framesForList.push({ label: `tab "${tab.label}"${tab.changedContent ? '' : ' (no change)'}`, buffer: await clipShot(box, 0) });
    }
    const first = tablist.tabs[0];
    const focusHandle = await page.evaluateHandle((id) => window.__rea.node(id), first.index);
    await focusHandle.asElement().focus().catch(() => {});
    await page.keyboard.press(tablist.orientation === 'vertical' ? 'ArrowDown' : 'ArrowRight');
    await pause(150);
    tablist.arrowKeysMoveFocus = await inPage((index) => window.__rea.focusMoved(index), first.index);
    await focusHandle.dispose();
    tablist.tested = true;
    tablist.works = changes >= Math.min(tablist.tabs.length, 6) - 1;
    await saveSheet(`tabs-${number + 1}`, framesForList, { columns: 2, cellWidth: 680 });
    if (leftPage()) break;
  }

  let disclosuresTested = 0;
  const disclosureFrames = [];
  for (const item of widgets.disclosures) {
    item.tested = false;
    if (!interact || disclosuresTested >= 6 || item.expanded || leftPage()) continue;
    disclosuresTested += 1;
    const box = await inPage((index) => window.__rea.center(index), item.regionIndex);
    await pause(200);
    const idle = await inPage(() => window.__rea.animations().map((animation) => animation.key));
    disclosureFrames.push({ label: `"${item.label}": closed`, buffer: await clipShot(box, 0) });
    item.clickError = await click(item.index);
    await pause(80);
    const started = await inPage(() => window.__rea.animations());
    item.openTransitions = started
      .filter((animation) => !idle.includes(animation.key))
      .slice(0, 6)
      .map(({ key, keyframes, target, ...rest }) => rest);
    await pause(520);
    item.opens = await inPage((index) => window.__rea.isOpen(index), item.index);
    const openBox = await inPage((index) => window.__rea.center(index), item.regionIndex);
    disclosureFrames.push({ label: `"${item.label}": ${item.opens ? 'open' : 'did not open'}`, buffer: await clipShot(openBox, 0) });
    await click(item.index);
    await pause(450);
    item.closesAgain = !(await inPage((index) => window.__rea.isOpen(index), item.index));
    item.tested = true;
  }
  await saveSheet('accordion-1', disclosureFrames, { columns: 2, cellWidth: 680 });

  for (const [number, carousel] of widgets.carousels.entries()) {
    carousel.tested = false;
    if (!interact || number >= 4 || leftPage()) continue;
    const box = await inPage((index) => window.__rea.center(index), carousel.index);
    await pause(300);
    const start = await inPage((index) => window.__rea.signature(index), carousel.index);
    const framesForCarousel = [{ label: 'carousel: start', buffer: await clipShot(box, 0) }];
    await pause(4200);
    const later = await inPage((index) => window.__rea.signature(index), carousel.index);
    carousel.autoplays = later !== start;
    if (carousel.autoplays) framesForCarousel.push({ label: 'carousel: 4 s later (autoplay)', buffer: await clipShot(box, 0) });
    if (carousel.nextIndex !== null) {
      carousel.clickError = await click(carousel.nextIndex);
      await pause(800);
      const advanced = await inPage((index) => window.__rea.signature(index), carousel.index);
      carousel.nextButtonWorks = advanced !== later;
      framesForCarousel.push({ label: `carousel: after "next"${carousel.nextButtonWorks ? '' : ' (no change)'}`, buffer: await clipShot(box, 0) });
    }
    carousel.tested = true;
    await saveSheet(`carousel-${number + 1}`, framesForCarousel, { columns: 2, cellWidth: 680 });
  }
  if (found && leftPage()) report.warnings.push('The page navigated during the widget pass; widget results are incomplete.');
  for (const group of [widgets.tablists, widgets.disclosures, widgets.carousels]) {
    for (const item of group) {
      delete item.index;
      delete item.regionIndex;
      delete item.nextIndex;
      for (const tab of item.tabs ?? []) delete tab.index;
    }
  }
  report.widgets = widgets;
  console.log(
    `${widgets.tablists.length} tab set(s), ${widgets.disclosures.length} accordion item(s), ${widgets.carousels.length} carousel(s), ${widgets.videos.length} video(s)`,
  );
} finally {
  await browser.close();
}

// --- Report ---------------------------------------------------------------------------------
const tested = (items) => items.filter((item) => item.tested);
report.counts = {
  onLoadAnimations: report.onLoad.length,
  loopingAnimations: report.loops.length,
  scrollTriggeredAnimations: report.scrollTriggered.reduce((sum, entry) => sum + entry.total, 0),
  scriptDrivenElements: report.scriptDriven.length,
  stickyBarsThatChange: report.stickyBars.filter((bar) => hasKeys(bar.changesOnScroll)).length,
  hoverSampled: report.hover.filter((item) => !item.skipped).length,
  hoverResponding: report.hover.filter((item) => hasKeys(item.hover) || item.hoverParts.length > 0 || item.hoverTransitions.length > 0).length,
  pressResponding: report.hover.filter((item) => item.press && hasKeys(item.press)).length,
  tabSets: report.widgets.tablists.length,
  tabSetsWorking: tested(report.widgets.tablists).filter((item) => item.works).length,
  accordionItems: report.widgets.disclosures.length,
  accordionItemsWorking: tested(report.widgets.disclosures).filter((item) => item.opens).length,
  carousels: report.widgets.carousels.length,
  carouselsWorking: tested(report.widgets.carousels).filter((item) => item.autoplays || item.nextButtonWorks).length,
  videos: report.widgets.videos.length,
  embeds: report.widgets.embeds.length,
  canvases: report.widgets.canvases.length,
};
report.sheets = sheets;
await writeFile(join(outDir, 'report.json'), `${JSON.stringify(report, null, 2)}\n`);

function groupAnimations(list) {
  const groups = new Map();
  for (const animation of list) {
    const signature = `${animation.kind}|${animation.name}|${animation.durationMs}|${animation.delayMs}|${animation.easing}|${animation.iterations}`;
    const group = groups.get(signature) ?? { ...animation, count: 0, examples: [] };
    group.count += 1;
    if (group.examples.length < 2 && animation.target) group.examples.push(animation.target.label || animation.target.selector);
    groups.set(signature, group);
  }
  return [...groups.values()].sort((a, b) => b.count - a.count);
}

function animationTable(list) {
  if (list.length === 0) return '_None observed._\n';
  const rows = groupAnimations(list)
    .slice(0, 25)
    .map((group) => {
      const frames = group.keyframes
        .map((frame) =>
          Object.entries(frame)
            .filter(([key]) => !['offset', 'easing'].includes(key))
            .map(([key, value]) => `${key}: ${value}`)
            .join('; '),
        )
        .filter(Boolean);
      const range = frames.length > 1 ? `${frames[0]} -> ${frames[frames.length - 1]}` : frames[0] ?? '';
      return `| ${group.kind === 'CSSTransition' ? 'transition' : group.kind === 'CSSAnimation' ? 'keyframes' : 'script (WAAPI)'} | \`${group.name}\` | ${group.durationMs} | ${group.delayMs} | \`${group.easing}\` | ${group.iterations} | ${group.count} | ${range.replace(/\|/g, '/').slice(0, 110)} | ${group.examples.join(', ').replace(/\|/g, '/')} |`;
    });
  return `| Type | Name or property | Duration ms | Delay ms | Easing | Repeats | Elements | From -> to | Example |\n|---|---|---|---|---|---|---|---|---|\n${rows.join('\n')}\n`;
}

function changesText(changes) {
  return Object.entries(changes)
    .map(([key, { from, to }]) => `${key}: ${from} -> ${to}`)
    .join('; ')
    .replace(/\|/g, '/')
    .slice(0, 220);
}

const lines = [];
lines.push(`# Motion and interaction probe`, '');
lines.push(`- URL: ${report.finalUrl}`, `- Viewport: ${viewport.width}x${viewport.height}`, `- Reduced motion emulated: ${report.reducedMotion ? 'yes' : 'no'}`);
lines.push(`- Libraries detected: ${report.libraries.length ? report.libraries.join(', ') : 'none'}`);
for (const warning of report.warnings) lines.push(`- Warning: ${warning}`);
lines.push('', '## Counts', '', '| Measure | Value |', '|---|---|');
for (const [key, value] of Object.entries(report.counts)) lines.push(`| ${key} | ${value} |`);
lines.push('', '## On load', '', sheets['load-filmstrip'] ? `Frames: \`${sheets['load-filmstrip']}\`\n` : '', animationTable(report.onLoad));
lines.push('## Looping', '', animationTable(report.loops));
lines.push('## Triggered by scrolling', '', sheets['scroll-reveals'] ? `Frames: \`${sheets['scroll-reveals']}\`\n` : '');
lines.push(animationTable(report.scrollTriggered.flatMap((entry) => entry.animations)));
if (report.scrollTriggered.length) {
  lines.push(`First seen at scroll positions: ${report.scrollTriggered.map((entry) => `${entry.scrollY}px (${entry.total})`).join(', ')}`, '');
}
lines.push('## Script-driven motion', '');
if (report.scriptDriven.length === 0) lines.push('_No element had its inline transform or opacity rewritten repeatedly._', '');
else {
  lines.push(`Inline style writes while scrolling: ${report.scriptWritesDuringScroll}. These elements are animated from JavaScript (scroll-linked, parallax, or a motion library):`, '');
  lines.push('| Element | Style writes | Inline style now |', '|---|---|---|');
  for (const item of report.scriptDriven.slice(0, 15)) {
    lines.push(`| ${(item.target?.label || item.target?.selector || '').replace(/\|/g, '/')} | ${item.styleWrites} | \`${item.inlineStyle.replace(/\|/g, '/')}\` |`);
  }
  lines.push('');
}
lines.push('## Sticky bars', '');
if (report.stickyBars.length === 0) lines.push('_No fixed or sticky bar at the top._', '');
for (const bar of report.stickyBars) {
  lines.push(`- \`${bar.target.selector}\`: ${hasKeys(bar.changesOnScroll) ? changesText(bar.changesOnScroll) : 'no change after scrolling'}`);
}
lines.push('', '## Hover and press', '', sheets['hover-states'] ? `Before and after: \`${sheets['hover-states']}\`\n` : '');
const responding = report.hover.filter((item) => hasKeys(item.hover) || item.hoverParts.length > 0 || item.hoverTransitions.length > 0);
if (responding.length === 0) lines.push('_No sampled element changed on hover._', '');
else {
  lines.push('| Element | Hover changes | Inner parts | Transition | Press changes |', '|---|---|---|---|---|');
  for (const item of responding.slice(0, 40)) {
    const transition = item.hoverTransitions[0]
      ? `${[...new Set(item.hoverTransitions.map((entry) => entry.name))].join(', ')} ${item.hoverTransitions[0].durationMs}ms \`${item.hoverTransitions[0].easing}\``
      : item.transition.duration !== '0s'
        ? `${item.transition.property} ${item.transition.duration} \`${item.transition.easing}\``
        : 'instant';
    const parts = item.hoverParts.map((part) => `${part.selector.split(' > ').pop()}: ${Object.keys(part.changes).join(', ')}`).join('; ');
    lines.push(
      `| ${(item.label || item.selector).replace(/\|/g, '/')} (${item.tag}) | ${changesText(item.hover) || 'none on the element itself'} | ${parts.slice(0, 120) || 'none'} | ${transition.replace(/\|/g, '/')} | ${item.press ? changesText(item.press) || 'none' : 'not tested'} |`,
    );
  }
  lines.push('');
}
lines.push('## Interactive widgets', '');
const { tablists, disclosures, carousels, videos, embeds, canvases, menus, controls } = report.widgets;
if (tablists.length + disclosures.length + carousels.length + videos.length + embeds.length + canvases.length === 0) {
  lines.push('_No ARIA tabs, accordions, carousels, videos, embeds, or canvases were detected. Widgets built from plain divs are not detected: check the screenshots for them._', '');
}
for (const [number, tablist] of tablists.entries()) {
  const state = !tablist.tested ? 'not tested' : tablist.works ? 'WORKS' : 'DOES NOT SWITCH CONTENT';
  lines.push(`- Tabs ${number + 1} at y ${tablist.target.rect.y}: ${tablist.tabs.map((tab) => `"${tab.label}"`).join(', ')}. ${state}. Arrow keys move focus: ${tablist.tested ? (tablist.arrowKeysMoveFocus ? 'yes' : 'no') : 'not tested'}.${sheets[`tabs-${number + 1}`] ? ` States: \`${sheets[`tabs-${number + 1}`]}\`` : ''}`);
}
for (const item of disclosures) {
  const state = !item.tested ? (item.expanded ? 'already open' : 'not tested') : item.opens ? `OPENS${item.closesAgain ? ' and closes' : ', does not close again'}` : 'DOES NOT OPEN';
  const motion = item.openTransitions?.[0] ? ` Motion: ${item.openTransitions.map((entry) => `${entry.name} ${entry.durationMs}ms \`${entry.easing}\``).join(', ')}.` : item.tested ? ' Motion: none.' : '';
  lines.push(`- Accordion item "${item.label}" (${item.kind}): ${state}.${motion}`);
}
if (sheets['accordion-1']) lines.push(`  States: \`${sheets['accordion-1']}\``);
for (const [number, carousel] of carousels.entries()) {
  const state = !carousel.tested
    ? 'not tested'
    : `autoplay: ${carousel.autoplays ? 'yes' : 'no'}; next button: ${carousel.nextButtonWorks === undefined ? 'none found' : carousel.nextButtonWorks ? 'WORKS' : 'DOES NOTHING'}`;
  lines.push(`- Carousel ${number + 1} at y ${carousel.target.rect.y}: about ${carousel.slides} slides, scroll snap: ${carousel.scrollSnap ? 'yes' : 'no'}, ${carousel.dots} dot(s). ${state}.${sheets[`carousel-${number + 1}`] ? ` States: \`${sheets[`carousel-${number + 1}`]}\`` : ''}`);
}
for (const video of videos) {
  lines.push(`- Video at y ${video.target.rect.y} (${video.target.rect.width}x${video.target.rect.height}): autoplay ${video.autoplay}, loop ${video.loop}, muted ${video.muted}, controls ${video.controls}. Source: ${video.source ?? 'unknown'}`);
}
for (const embed of embeds) lines.push(`- Embed from ${embed.host ?? 'unknown host'} at y ${embed.target.rect.y} (${embed.target.rect.width}x${embed.target.rect.height})`);
for (const canvas of canvases) lines.push(`- ${canvas.tag} at y ${canvas.rect.y} (${canvas.rect.width}x${canvas.rect.height}): rendered by script; treat as media unless rebuilding it is in scope`);
if (menus.length) lines.push(`- Navigation menus or disclosure triggers: ${menus.map((menu) => `"${menu.label}"`).join(', ')}`);
lines.push(`- Form controls: ${Object.entries(controls).map(([key, value]) => `${key} ${value}`).join(', ')}`, '');

if (baseline?.counts) {
  lines.push(`## Compared with ${values.against}`, '', '| Measure | Other run | This run | Difference |', '|---|---|---|---|');
  console.log(`\nCompared with ${values.against}`);
  console.log('Measure                      other   this');
  for (const [key, value] of Object.entries(report.counts)) {
    const other = baseline.counts[key] ?? 0;
    const delta = value - other;
    lines.push(`| ${key} | ${other} | ${value} | ${delta === 0 ? 'same' : delta > 0 ? `+${delta}` : delta} |`);
    console.log(`${key.padEnd(28)} ${String(other).padStart(5)}  ${String(value).padStart(5)}${delta === 0 ? '' : '   <- differs'}`);
  }
  lines.push('', 'Counts show what is missing or extra. Open the contact sheets of both runs to judge timing and feel.', '');
}

await writeFile(join(outDir, 'summary.md'), `${lines.join('\n')}\n`);
console.log(`\nLibraries: ${report.libraries.length ? report.libraries.join(', ') : 'none detected'}`);
console.log(`Report: ${join(outDir, 'summary.md')} (full data in report.json)`);
if (Object.keys(sheets).length) console.log(`Images: ${Object.values(sheets).join(', ')}`);
for (const warning of report.warnings) console.log(`warning: ${warning}`);
