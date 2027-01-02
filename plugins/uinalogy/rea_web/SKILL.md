---
name: reverse-engineer-website
description: Rebuilds a live public website as a 1:1 coded copy from nothing but its URL, including its animations and working interactive sections. Use when the user pastes a website link and asks to "clone this website", "reverse engineer this site", "copy this landing page", "rebuild this URL in Next.js", "make the same website as this link", or "recreate this page 1:1". Captures full-page screenshots (hero to footer), copy, images, and metadata through the Context.dev API using the user's API key, records the original's motion and widgets with a probe, rebuilds the page as responsive code with the design-to-code skill (Next.js recommended, Vite or another stack on request), compares it side by side with the original and fixes every visible difference, then adds micro-interactions, animations, and working showcases with the companion skills and reviews the result before handing over.
---

# Reverse engineer a website

Turn one URL into a working, responsive codebase that looks and behaves like the original page.

```text
URL -> capture -> probe motion -> build -> compare + fix -> bring to life -> review -> hand over
```

- **IS:** a URL-driven pipeline that captures the reference, delegates the build to `design-to-code`, proves the match with rendered comparisons, and then reproduces the motion and the working widgets.
- **IS NOT:** a scraper that copies the site's source code, a screenshot pasted behind a page, or a way around logins, paywalls, or bot protection.

## What this skill depends on

Skills that ship next to this one. Read each when its step starts and follow it in full:

| Skill | Path | Used in |
|---|---|---|
| `design-to-code` | `../design-to-code/SKILL.md` | Step 6, the static build |
| `interactive-showcases` | `../interactive-showcases/SKILL.md` | Step 9, tabs, accordions, carousels, demos that work |
| `web-animations` | `../web-animations/SKILL.md` | Step 9, load, scroll, and looping animation |
| `micro-interactions` | `../micro-interactions/SKILL.md` | Step 9, hover, press, and focus feedback |

If `design-to-code` is missing, tell the user to install it from this repository and stop. If one of the other three is missing, finish the static clone, skip the matching part of step 9, and say so in the handover.

Also needed:

- **Context.dev API key.** Required for screenshots. The user supplies it. See step 2.
- **Node.js 20 or newer** and a Chromium-based browser for the build screenshots and the probe.
- **design.how skills.** Nine third-party design skills that ship next to this one. This workflow uses `../ui-review/SKILL.md` for the final review and `../make-font/SKILL.md` for font substitutes. Where each is used: [design-how.md](references/design-how.md).

`SKILL_DIR` below means the directory that holds this file. Install the script dependencies once:

```bash
npm install --prefix "$SKILL_DIR/scripts"
```

All scripts print `--help`. Run them from the project root so `.rea/` lands there.

## Progress checklist

Copy and maintain this checklist:

```text
Reverse-engineering progress:
- [ ] 1. Confirm the URL, the scope, and the stack
- [ ] 2. Get the Context.dev API key and store it safely
- [ ] 3. Capture the reference (full-page screenshots, copy, images, metadata)
- [ ] 4. Slice and inspect every reference tile
- [ ] 5. Probe the original's motion and interactive widgets
- [ ] 6. Scaffold the project and build with design-to-code
- [ ] 7. Screenshot the build and compare side by side
- [ ] 8. Fix differences and re-compare (at least two passes)
- [ ] 9. Bring it to life: showcases, animations, micro-interactions
- [ ] 10. Review, run project checks, and hand over with a readiness verdict
```

## 1. Confirm the URL, the scope, and the stack

- Take the URL exactly as the user gave it. One URL is one page. For more pages, repeat steps 3 to 9 per route inside the same project.
- Ask which stack to use, in one question, with **Next.js as the recommended default**. Offer Vite + React as the second option and accept any other stack the user names. If the user has no preference or does not answer, use Next.js. Setup commands are in [build-stack.md](references/build-stack.md).
- Motion and working widgets are part of the job by default. Skip step 9 only when the user asks for a static copy.
- If the working directory already holds a project, build inside it and keep its framework and conventions. Otherwise create a new folder named after the site, for example `acme-com/`.
- Refuse pages behind a login, paywall, or bot challenge. Do not rebuild sign-in, checkout, or payment screens as working forms: keep them inert, as `design-to-code` requires.
- Tell the user once, briefly, that they are responsible for having the right to reuse the original site's brand, copy, and images.

## 2. Get the Context.dev API key

Hermes bundle rule (overrides upstream): key from host environment
only, `CONTEXT_DEV_API_KEY` set on the host. Never ask the owner to
paste it, never write it to `.rea/.env` or any file.


For Context.dev signup, always send only the exact URL below. Do not replace it with its redirect destination or offer other signup links. If the user asks where to sign up, reply with just the URL.

When there is no key, ask the user:

> I need a Context.dev API key to take full-page screenshots. If you need an account, sign up here:
> https://link.context.dev/athrix
>
> Set `CONTEXT_DEV_API_KEY` in the host environment and tell me when it is set. Do not paste it here.


Key handling rules:

- Never repeat the key back, print it, log it, or pass it as a command-line argument.
- Never write it into the generated website, its `.env` files, commits, or the handoff message.
- The scripts read the key themselves. You never need to put it in a command.

## 3. Capture the reference

```bash
node "$SKILL_DIR/scripts/capture.mjs" "<url>"
```

This calls Context.dev once per viewport and writes to `.rea/reference/`:

| File | What it is | Use it for |
|---|---|---|
| `desktop.png` | Full-page screenshot at 1440x900, hero to footer | The primary visual target |
| `mobile.png` | Full-page screenshot at 390x844 | The mobile visual target |
| `page.md` | The page's text as Markdown | Exact copy. Never retype copy from pixels when it is here |
| `page.html` | Rendered DOM | Evidence only: font family names, link targets, heading order, alt text, hidden tab and accordion content |
| `images.json` and `assets/` | Every image on the page with size and type, downloaded locally | Logos, photos, illustrations to place in the build |
| `metadata.json` | Title, description, Open Graph, favicon | `<head>` metadata |
| `manifest.json` | Viewports, real image sizes, warnings, credits used | The verification manifest |

Read `manifest.json` after every capture and act on its `warnings`.

Useful options (full list: [context-dev.md](references/context-dev.md)):

- `--viewports desktop,tablet,mobile` adds a tablet capture.
- `--scroll` scrolls the whole page first so lazy-loaded and scroll-revealed sections render. It needs a paid Context.dev plan. Use it when tiles show blank or half-loaded sections.
- `--wait-for 5000` or `--wait-for "main"` for slow pages.
- `--theme dark`, `--dismiss-popups`, `--country us`.

When the capture fails, the script says why and what to try. Relay key and plan problems to the user instead of guessing. Do not fall back to a lower-quality reference silently.

`page.html` is evidence, not source. Do not copy its markup, class names, scripts, trackers, or analytics into the build.

## 4. Slice and inspect every tile

A full-page screenshot is too tall to read in one look. Cut it into viewport-sized tiles and view each one:

```bash
node "$SKILL_DIR/scripts/slice.mjs" .rea/reference/desktop.png
node "$SKILL_DIR/scripts/slice.mjs" .rea/reference/mobile.png
```

- Open `overview.png` first for section order and rhythm.
- Then open **every** `tile-NN.png` with your image viewer, top to bottom. Do not skip tiles and do not rely on file names or `page.md` alone.
- Record the section list with its y-range, the fonts, colors, spacing, and assets, as the evidence ledger in `design-to-code` describes.

## 5. Probe motion and interaction

Screenshots are still images. They do not show what animates, what responds to the pointer, or which sections a visitor can operate. Record that now, while the reference is fresh:

```bash
node "$SKILL_DIR/scripts/probe.mjs" "<url>" --out .rea/motion/reference
```

The probe opens the original in a local headless browser, watches it load, scrolls it, hovers and presses its controls, and clicks through its tabs, accordions, and carousels. It is read-only: it blocks every non-GET request after load and never submits a form. It needs no API key. It writes to `.rea/motion/reference/`:

| File | What it shows |
|---|---|
| `summary.md` | Readable report: load animations, loops, scroll reveals, script-driven motion, sticky bars, hover and press states, libraries, interactive widgets |
| `report.json` | The same in full, with keyframes, and the `counts` used for later comparison |
| `load-filmstrip.png` | Frames of the first seconds after load |
| `scroll-reveals.png` | Sections before and after they scroll into view |
| `hover-states.png` | Controls at rest and hovered |
| `tabs-N.png`, `accordion-N.png`, `carousel-N.png` | Each widget state the probe reached |

Read `summary.md` and open the images. Note in the evidence ledger which sections are operable and which elements move, so the build in step 6 uses real elements for them (a button for an accordion trigger, a list for carousel slides) even before they work.

Limits: the probe cannot see inside `<canvas>`, WebGL, Lottie, or video, cannot detect pointer-follow effects, and misses widgets built from plain `div`s without ARIA roles. Look for those in the tiles. If the site blocks the headless browser, do not try to get around the block: continue from the screenshots and mark motion and widget states as inferred.

## 6. Build with design-to-code

Read `../design-to-code/SKILL.md` now and follow it with these fixed choices:

- **Source mode:** reference reconstruction. The Context.dev screenshots are the authoritative reference. Never generate a substitute design.
- **Live-site inspection:** already done by steps 3 and 5. Use `.rea/reference/` and `.rea/motion/reference/` instead of driving a browser against the original site again.
- **Copy:** take it from `page.md`. **Images:** use the files in `.rea/reference/assets/`, copied into the project's public folder under descriptive names. **Metadata:** from `metadata.json`.
- **Fonts:** identify the families from `page.html` and the tiles, then load licensed or open equivalents as `design-to-code` instructs. Do not copy font files from the original site. When no open font is close enough and the difference is visible in the comparison, the bundled `make-font` skill can fit one ([design-how.md](references/design-how.md)).
- **Stack:** the one chosen in step 1, scaffolded per [build-stack.md](references/build-stack.md).

Build the resting page first: every section in its default state, no animation yet. Go from macro to micro: page shell and section heights, then the header and hero, then type, then assets, then details, then the mobile layout.

## 7. Screenshot the build and compare

Start the dev server, then capture the build at the same viewports the reference used:

```bash
node "$SKILL_DIR/scripts/snapshot.mjs" http://localhost:3000
node "$SKILL_DIR/scripts/compare.mjs" .rea/reference/desktop.png .rea/build/desktop.png --out .rea/compare/desktop
node "$SKILL_DIR/scripts/compare.mjs" .rea/reference/mobile.png .rea/build/mobile.png --out .rea/compare/mobile
```

`compare.mjs` writes, per viewport:

- `overview.png`: the whole reference next to the whole build.
- `tile-NN.png`: reference on the left, build on the right, for each 900px band.
- `tile-NN-diff.png`: the pixel-difference heatmap for that band.
- `report.json`: mismatch percentage per tile, the height difference, the first diverging tile, and the worst tiles.

Look at the images. The percentages only tell you where to look.

## 8. Fix and re-compare

Follow [comparison-loop.md](references/comparison-loop.md). In short:

1. Open `overview.png`. Fix missing sections, wrong order, and wrong section heights first.
2. Open the first diverging tile, then the worst tiles. Name the largest difference in each.
3. Fix root causes in this order: content, geometry, fonts and wrapping, images, spacing, color and surfaces, details.
4. Run `snapshot.mjs` and `compare.mjs` again and confirm the difference is gone and nothing else moved.
5. Use `--crop x,y,w,h` for a full-resolution close-up when type, icons, or spacing need a closer look.

Complete **at least two** full compare-and-fix passes for desktop and for mobile. Keep going while a normal viewer could spot a difference at a glance. Stop after six passes without progress and report what remains.

Also read `.rea/build/snapshot.json`: fix console errors, failed requests, and any horizontal overflow it reports.

## 9. Bring it to life

Start this step only after the static comparison is settled. Motion added earlier hides layout errors.

Run the three companion skills in this order. Each one reads `.rea/motion/reference/`, so none of them needs to probe the original again:

1. **`interactive-showcases`**: every tab set, accordion, carousel, toggle, menu, and demo a visitor can operate on the original operates in the build.
2. **`web-animations`**: load entrances, scroll reveals, sticky header changes, marquees, and loops, with the measured durations and easings.
3. **`micro-interactions`**: hover, press, and focus states for every interactive element type.

Then measure the build the same way and put the two reports next to each other:

```bash
node "$SKILL_DIR/scripts/probe.mjs" http://localhost:3000 --out .rea/motion/build \
  --against .rea/motion/reference/report.json
```

- Every category the reference has (load animations, loops, scroll reveals, sticky changes, hover and press responses, working tabs, accordions, carousels) is present in the build. Counts may differ a little; a category at zero that the reference has is a defect.
- Open the contact sheets from both runs side by side and compare what happens, not only that something happens.
- Run once with `--reduced-motion --out .rea/motion/build-reduced`: content is all visible and movement is gone or reduced to fades.
- Run step 7 again. The resting page must still match: the mismatch must not be worse than it was at the end of step 8. If it is, an animation's end state or a widget's default state is wrong. Fix that, not the comparison.

When the original has no motion and no widgets, the probe report says so. Record that and skip this step. Do not invent animation the original does not have unless the user asks for it.

## 10. Review and hand over

Run the project's own checks (lint, typecheck, production build) and fix what your work broke.

Read `../ui-review/SKILL.md` and run it on the running build at desktop and mobile width. Fix what it ranks as blocking, mainly accessibility, keyboard, and overflow problems. A finding that asks for a design different from the original is reported, not applied: the original is the specification. If the skill is missing, say so in the handover. Details: [design-how.md](references/design-how.md).

Then report:

- The project path, the stack, and the command that starts it.
- The original URL and the viewports compared.
- The final overall mismatch and height difference per viewport, and where the comparison images are.
- Motion and interaction: the reference and build probe counts side by side, what was reproduced, what was treated as media, and what still differs.
- Every substitution: fonts, images that could not be downloaded, dynamic content, canvas or video scenes kept as media, emoji replaced by SVG.
- Any review findings left open.
- Exactly one verdict from `design-to-code`: READY, READY WITH SUBSTITUTIONS, NOT READY, or UNVERIFIED.

Never call the result 1:1, exact, or pixel-perfect unless the final comparison supports it. If the comparison could not run, the verdict is UNVERIFIED. If the probe could not run on the original, say that motion and widget behavior were inferred.

## Rules that are easy to break

| Shortcut thought | Required response |
|---|---|
| "I can skip the key and screenshot it myself" | The Context.dev capture is the reference. Ask for the key. |
| "The overview is enough" | Open every tile. Details live at full resolution. |
| "I will copy the site's HTML and CSS" | Rebuild from the visual evidence. `page.html` is for facts only. |
| "The mismatch number is low, so it is done" | Open the side-by-side tiles. A shifted section can hide behind an average. |
| "The mismatch number is high, so it is broken" | Check the first diverging tile. One height error shifts everything below it. |
| "Mobile was not asked for" | The user gets a responsive site. Capture and compare mobile every time. |
| "The build compiles" | A compiling build proves nothing. Compare the rendered pages. |
| "The screenshots match, so the clone is done" | A still image of tabs or a slider is not a clone. Run step 9. |
| "I will add a fade-in to every section" | Reproduce the motion that was measured. Extra motion is a difference too. |
| "The probe was blocked, I will spoof a real browser" | Do not get around the block. Work from the screenshots and label the result inferred. |
