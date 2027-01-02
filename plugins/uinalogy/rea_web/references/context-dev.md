# Context.dev capture reference

Use this when a capture fails, when the reference looks wrong, or when you need an option that the main workflow does not list.

## Contents

- What the script sends
- All options
- Reading the output
- Failures and what to do
- Limits

## What the script sends

`capture.mjs` calls `POST https://api.context.dev/v1/web/scrape` with `Authorization: Bearer <key>`, once per viewport.

```json
{
  "url": "https://example.com",
  "formats": { "screenshot": true, "markdown": true, "html": true, "images": true },
  "screenshotParams": { "area": "fullPage", "format": "png" },
  "sharedParams": {
    "viewport": { "width": 1440, "height": 900 },
    "waitFor": 2000,
    "dismissCookies": true,
    "dismissPopups": false
  },
  "imageParams": { "enrich": ["dimensions", "classification"], "dedupe": "visual" },
  "maxAgeMs": 0,
  "timeoutOpts": { "milliseconds": 120000, "behavior": "fail" }
}
```

Only the first viewport asks for `markdown`, `html`, and `images`. Later viewports ask for the screenshot alone. `maxAgeMs: 0` forces a fresh visit so every output reflects the page as it is now.

Screenshots need an API key. Keyless Context.dev requests only return Markdown and HTML.

## All options

| Option | Default | Effect |
|---|---|---|
| `--out <dir>` | `.rea/reference` | Where files are written |
| `--viewports <list>` | `desktop,mobile` | Any of `desktop`, `tablet`, `mobile` |
| `--desktop <WxH>` | `1440x900` | Desktop viewport |
| `--tablet <WxH>` | `834x1112` | Tablet viewport |
| `--mobile <WxH>` | `390x844` | Mobile viewport |
| `--theme <light\|dark>` | browser default | Forces the color scheme |
| `--wait-for <ms\|css>` | `2000` | Fixed wait (0 to 30000 ms) or a CSS selector that must appear |
| `--scroll` | off | Scrolls to the bottom and back before capture. Paid plan only |
| `--dismiss-popups` | off | Closes non-cookie popups (heuristic) |
| `--keep-cookie-banner` | off | Leaves the cookie banner visible |
| `--country <code>` | none | Fetches from that country |
| `--max-age-ms <n>` | `0` | Accepts a cached capture up to this age |
| `--timeout <ms>` | `120000` | API deadline per request (5000 to 300000) |
| `--no-assets` | off | Skips downloading images |
| `--max-assets <n>` | `80` | Maximum images to download |
| `--env-file <path>` | none | File that holds `CONTEXT_DEV_API_KEY` |

Key lookup order: `CONTEXT_DEV_API_KEY` in the environment, then `--env-file`, then `.rea/.env`, `.env.local`, `.env`.

Whatever viewport sizes you pass here, pass the same ones to `snapshot.mjs`.

## Reading the output

`manifest.json`:

- `finalUrl`: the URL after redirects. If it is a different page than the user asked for (a locale redirect, a login page), stop and tell the user.
- `viewports[].imageWidth` / `imageHeight`: the real pixel size of each screenshot.
- `viewports[].scale`: image width divided by viewport width. If it is not 1, the capture is denser than CSS pixels. Divide measurements taken from the image by this number. `compare.mjs` rescales the build automatically.
- `warnings`: partial renders, failed evidence outputs, suspiciously short pages.
- `creditsConsumed`: Context.dev credits used by this run.

`images.json` lists every image with `url`, `alt`, `width`, `height`, `classification` (`photography`, `illustration`, `logo`, `wordmark`, `icon`, `pattern`, `graphic`, `other`), and `file` when it was downloaded. Entries with `error` were not saved; treat those as assets to substitute and record them.

## Failures and what to do

| Message | Cause | Action |
|---|---|---|
| `no Context.dev API key found` (exit 2) | No key anywhere | Ask for the key using [step 2](../SKILL.md#2-get-the-contextdev-api-key). For signup, send only https://link.context.dev/athrix |
| `rejected the API key` (401) | Wrong, revoked, or mistyped key | Ask the user to check it at https://context.dev/dashboard |
| `PAID_PLAN_REQUIRED` (403) | `--scroll` on a free plan | Run again without `--scroll` and tell the user lazy sections may be incomplete |
| `rate limit or credit limit reached` (429) | Out of credits or too many requests | Tell the user; wait or top up |
| `WEBSITE_BLOCKED` | The site served a bot challenge | Retry later or with `--country us`. Do not try to bypass it |
| `CONTENT_TOO_LARGE` | Screenshot over 20 MiB or 40 megapixels | Use a narrower viewport, for example `--desktop 1280x800` |
| `REQUEST_TIMEOUT` or 408 | Page too slow | Raise `--timeout`, lower `--wait-for` |
| `NOT_FOUND` | The page is a 404 | Check the URL with the user |
| `INTERNAL_ERROR` | Temporary failure | Run again |

The script retries 429 and 5xx responses twice before giving up.

## Limits

- A full-page screenshot can hold at most 40 megapixels. At 1440px wide that is about 27,000px of page height.
- Context.dev does not expose a device-pixel-ratio control. Expect CSS-pixel density and check `scale`.
- Without `--scroll`, content that only appears after scrolling (lazy images, reveal-on-scroll sections) can be blank. Check the tiles.
- Carousels, videos, live counters, and A/B tests are captured in one arbitrary state. Match that state and record it as dynamic content.
- Pages behind a login are out of scope.
