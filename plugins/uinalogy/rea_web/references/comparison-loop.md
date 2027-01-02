# Comparison loop

The build is not finished until the rendered build has been compared with the reference and the visible differences are fixed. This file is the procedure.

## Contents

- One pass
- Reading the report
- What to fix first
- Common causes
- When to stop
- What not to do

## One pass

```bash
node "$SKILL_DIR/scripts/snapshot.mjs" http://localhost:3000
node "$SKILL_DIR/scripts/compare.mjs" .rea/reference/desktop.png .rea/build/desktop.png --out .rea/compare/desktop
node "$SKILL_DIR/scripts/compare.mjs" .rea/reference/mobile.png .rea/build/mobile.png --out .rea/compare/mobile
```

1. Read the printed table and `report.json`.
2. View `overview.png`.
3. View the first diverging tile, then each of the worst tiles: `tile-NN.png` (reference left, build right) and `tile-NN-diff.png` (changed pixels in red).
4. Write down the largest difference per tile and its likely cause.
5. Fix one root cause at a time, starting from the top of the page.
6. Run the pass again.

`snapshot.mjs` must use the same viewport sizes as `capture.mjs`. It scrolls the page once to trigger lazy content, waits for fonts, freezes CSS animations at their end state, and captures at device-pixel ratio 1.

## Reading the report

| Field | Meaning |
|---|---|
| `heightDeltaPx` | Build height minus reference height. Not zero means a section is missing, extra, or the wrong height |
| `firstDivergingTile` | The first tile from the top with at least 1% mismatch. Start here |
| `tiles[].mismatchPercent` | Share of pixels in that 900px band that differ |
| `worstTiles` | The five highest tiles |
| `build.rescaledToReferenceWidth` | The build screenshot had another width and was scaled to fit. Check the viewport sizes |

Magenta areas mean one image has no rows there: the page heights differ.

The numbers guide attention. They are not the verdict.

- A single section that is 40px too tall makes every tile below it mismatch, even if those sections are perfect. Fix the first diverging tile and the rest often clears.
- Text antialiasing differs between browsers. A tile of well-matched text can still show 1 to 3%.
- A low number can hide a wrong icon or a missing border. Look at the tiles.

For a close look at one area, write a full-resolution crop:

```bash
node "$SKILL_DIR/scripts/compare.mjs" .rea/reference/desktop.png .rea/build/desktop.png \
  --out .rea/compare/desktop --crop 0,0,1440,600
```

The crop is `x,y,width,height` in reference pixels.

## What to fix first

Work in this order. Earlier items cause later ones.

1. Wrong or missing content, section order, sections present in one and not the other.
2. Page shell: max width, gutters, section heights, header height.
3. Grid and alignment: column count, gaps, what aligns to what.
4. Fonts: family, real weights, size, line height, letter spacing, where lines wrap.
5. Images: size, aspect ratio, crop, focal point, radius.
6. Spacing between and inside components.
7. Colors, gradients, borders, radii, shadows.
8. Icons, dividers, small decorations.

## Common causes

| What you see | Usual cause |
|---|---|
| Everything below a point is shifted | One section's height or padding is off. Compare its top and bottom y in both tiles |
| Text wraps at different words | Font family, weight, size, letter spacing, or container width |
| Headline is the right size but looks lighter or heavier | Wrong weight, or a faux bold because the real weight is not loaded |
| Page is longer on mobile | Stacked columns with desktop padding, or images without a fixed aspect ratio |
| Magenta strip at the bottom | The footer or a late section is missing or shorter |
| Blank block in the reference | The original lazy-loads that section. Recapture with `--scroll`, or build it from `page.md` and `images.json` and record it as inferred |
| Blank block in the build | An image path is wrong or a reveal animation never fires. Read `.rea/build/snapshot.json` |
| Whole page slightly wider or narrower | Scrollbar or horizontal overflow. `snapshot.json` reports overflow in pixels |
| Cookie banner in one image only | Match the capture: it dismisses cookie banners by default |

## When to stop

Do at least two full passes per viewport. A pass that fixes nothing still counts only if you looked at the tiles.

Stop when all of these hold:

- The section order and count match.
- `heightDeltaPx` is within about 1% of the page height.
- No tile shows a difference that a normal viewer would notice at a glance.
- Remaining differences are explained: font substitution, dynamic content, antialiasing, a required emoji-to-SVG replacement.

If six passes pass without progress on a difference, stop, record it with its tile number, and give the verdict NOT READY or READY WITH SUBSTITUTIONS as it applies.

## What not to do

- Do not place the reference screenshot in the page, as a background or otherwise.
- Do not add pixel-nudging offsets, fixed heights, or `overflow: hidden` only to lower the number.
- Do not change viewport sizes, thresholds, or tile sizes to make the report look better.
- Do not report a match you did not see in the side-by-side images.
