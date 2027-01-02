"""UInalogy engine: the bible as executable data and checks.

Defined by Kailash 2026-12-28. A dedicated sub-agent drives this engine at
one target website, systematically: test -> crawl -> read -> measure ->
verify. Nothing is claimed from a screenshot alone; every number comes
from the live page (DOM, computed style, bounding boxes, network timing,
operated interactions), and every claim is labelled measured / inferred /
unknown with its evidence.

This module holds no agent and no I/O. It is the registry every other
piece reads: the twelve passes in order, the states and extras, the
nine-layer anatomy, concept extraction, the seven difference tests, the
law catalogue with measurement method and threshold, the standing source
shelf and checklist, the five gated outputs, the two systematic add-ons
(design-to-code, reverse-engineer-website / REA-Web), and the pure
checks that turn measured values into verdicts (contrast, spacing scale,
type scale, target size, fixed-vs-selected, system-vs-decoration,
revisit diff, output gating, agent-output parsing).

Engine growth rule (owner, 2026-12-28): additions and patches are
allowed freely; removals never. A registry entry may gain fields, a pass
may gain measurements, a law may gain a threshold -- nothing already in
the engine is deleted to make a run easier.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlparse

ENGINE_VERSION = "1.0.0"
BIBLE_DEFINED = "2026-12-28"

# ---------------------------------------------------------------------------
# Confidence: every claim carries exactly one of these labels.
# ---------------------------------------------------------------------------

CONFIDENCE_LABELS = ("measured", "inferred", "unknown")

# Viewports every pass runs at. Desktop, tablet, mobile -- in this order.
VIEWPORTS = (
    {"name": "desktop", "width": 1440},
    {"name": "tablet", "width": 768},
    {"name": "mobile", "width": 390},
)

# The method spine. A run that skips a verb has not run the engine.
METHOD = ("test", "crawl", "read", "measure", "verify")

# ---------------------------------------------------------------------------
# The twelve passes, systematic, one by one. Each pass names what it
# measures; the dedicated agent works them in this order and the run
# record keeps one section per pass, so a missing pass is visible.
# ---------------------------------------------------------------------------

PASSES: tuple[dict[str, Any], ...] = (
    {
        "id": "arrive", "order": 1, "title": "Arrive",
        "measures": (
            "first loading screen", "flash screen", "spinners", "skeleton",
            "TTFB", "first paint", "LCP", "full load",
            "what shows first", "order things appear in",
        ),
        "method": "Cold load in the browser; record timing from navigation "
                  "and the sequence of first visible elements per viewport.",
    },
    {
        "id": "frame", "order": 2, "title": "Frame",
        "measures": (
            "header", "ribbon", "footer", "background",
            "whole-page length", "page height", "page width",
            "scroll behaviour", "viewfinder area per viewport",
        ),
        "method": "Measure document and frame geometry at 1440/768/390; "
                  "scroll the whole page in each pass.",
    },
    {
        "id": "sections", "order": 3, "title": "Sections top to bottom",
        "measures": (
            "every section in order", "section area",
            "covering area vs user-facing area", "blank space", "gaps",
            "margins", "widths", "roundness", "grid",
            "cutting/measurement", "visible items", "item visibility",
            "item area", "scroll-reveal animation", "what reveals",
        ),
        "method": "Walk sections in document order; bounding boxes and "
                  "computed style per section; trigger each reveal by "
                  "scrolling and record what changed.",
    },
    {
        "id": "type", "order": 4, "title": "Type",
        "measures": (
            "font count", "where each font is used", "font selection",
            "copyright/licence source", "font loading time",
            "swap behaviour", "heading word length", "heading size",
            "heading colour", "heading animation", "heading alignment",
            "description alignment", "description font",
            "description size", "line-height", "measure",
        ),
        "method": "Computed font stacks per role, loaded font faces and "
                  "their sources, swap/layout-shift observed on load.",
    },
    {
        "id": "hero", "order": 5, "title": "Hero",
        "measures": (
            "animation", "graphs", "covering area", "colours",
            "user-facing area", "clicks", "alt texts",
        ),
        "method": "Operate the hero: every click target pressed, every "
                  "animation timed, alt text read from the DOM.",
    },
    {
        "id": "colour_material", "order": 6, "title": "Colour and material",
        "measures": (
            "palette: every colour, where, how often", "gradients",
            "shadows", "borders", "blur/glass", "icons: where",
            "icon set", "icon size", "icon stroke",
        ),
        "method": "Count computed colour values across the page; a colour "
                  "used once is decoration until repetition proves system.",
    },
    {
        "id": "clickable", "order": 7, "title": "Everything clickable",
        "measures": (
            "total hrefs", "where each href leads", "opening behaviour",
            "total buttons/icons/toggles/settings", "name", "text",
            "what it is supposed to do", "what it actually does", "how",
            "its animation", "alignment", "size", "response when pressed",
            "why", "from where", "special key actions",
            "micro-interactions", "interaction relationships",
        ),
        "method": "Operate every control; record intended vs actual. A "
                  "control never pressed is unknown, not working.",
    },
    {
        "id": "footer", "order": 8, "title": "Footer",
        "measures": (
            "design", "wording", "icons", "hrefs", "links", "branding",
            "size", "margin", "width", "height", "fonts",
            "scroll-revealing animation", "what reveals",
        ),
        "method": "Same geometry and operation discipline as sections, "
                  "applied to the footer and anything it reveals.",
    },
    {
        "id": "stack", "order": 9, "title": "Stack, 4 levels deep",
        "measures": (
            "L1 language(s)", "L2 framework / main engine",
            "L3 libraries", "animation/graph engines",
            "hybridisation traces", "multiple stacks side by side",
            "L4 APIs", "images", "CDNs", "GIFs", "hosting traces",
        ),
        "method": "Dig until bottom: markup and asset traces, network "
                  "requests, response headers. Each level labelled "
                  "measured or inferred with its trace.",
        "levels": ("language", "framework", "libraries", "apis_assets_hosting"),
    },
    {
        "id": "does_it_know", "order": 10, "title": "Does the website know?",
        "measures": (
            "cookies", "local storage", "consent", "analytics",
            "A/B tests", "personalisation", "location", "device",
            "return-visit memory", "concerns",
            "for each: if it knows, then how -- the trace that proves it",
        ),
        "method": "Observe only the agent's own session. No login, no "
                  "personal data submitted, unless the owner orders it "
                  "for that target.",
    },
    {
        "id": "findings", "order": 11, "title": "Findings",
        "measures": (
            "what was found", "what was noticed", "how", "where",
            "how to reproduce it",
            "opinion stated as opinion, separate from measurement",
            "custom design count",
            "evidence each custom item is not a framework default",
            "bespoke geometry/motion/material", "confidence per item",
        ),
        "method": "Findings cite the ledger. Opinion never wears a "
                  "measurement label.",
    },
    {
        "id": "laws", "order": 12, "title": "Real-life laws",
        "measures": (
            "Fitts", "Hick", "Miller", "Jakob", "Gestalt proximity",
            "Gestalt similarity", "Gestalt closure", "Gestalt continuity",
            "Gestalt figure-ground", "optical alignment",
            "contrast (WCAG)", "thumb reach", "motion physics",
            "easing", "inertia", "settle",
            "per law: match or break, why, how, where",
            "what the law says",
            "what matching or breaking says about the design",
            "fixed token vs selected once, and why that reading holds",
        ),
        "method": "Law-by-law check against LAWS below, each with "
                  "location and measured value.",
    },
)

PASS_IDS = tuple(p["id"] for p in PASSES)

# States, not just rest. Every interactive surface is checked in each
# state that applies; a state never entered is unknown.
STATES = (
    "hover", "focus", "active", "disabled", "loading", "error", "empty",
    "open", "closed", "light", "dark", "reduced-motion", "keyboard-only",
)

# Extras added to the original spec; part of every run.
EXTRAS = {
    "states_not_just_rest": STATES,
    "performance_numbers": (
        "LCP", "CLS", "INP where measurable", "asset weight by type",
        "request count", "heaviest items named",
    ),
    "accessibility_pass": (
        "contrast ratios", "focus visibility", "tap-target sizes",
        "alt-text quality", "heading order", "motion sensitivity",
    ),
    "evidence_ledger": "every measured value keeps its source (element, "
                       "viewport, method) so a later run can re-measure "
                       "and diff",
    "revisit_diff": "re-running on the same site reports what changed "
                    "since the saved run, not a fresh guess",
    "confidence_labels": CONFIDENCE_LABELS,
}

HARD_RULES = (
    "Operate the real site in the browser; scroll the whole page at "
    "desktop and mobile widths. Screenshots are evidence, not the review.",
    "Never log in, pay, or submit personal data unless the owner orders "
    "it for that target. Observe only the agent's own session for the "
    "does-it-know pass.",
    "A value is fixed/system only when repetition proves it; otherwise "
    "it is recorded as selected once.",
    "Outputs 1-5 are gated: produce one only when the owner asks for "
    "that one, for that target.",
    "Unknown is stated plainly, never filled in.",
    "Engine additions/patches allowed freely; removals never.",
    "The dedicated UInalogy sub-agent receives every target and is the "
    "verifier; a parent live-scroll pass is extra input handed to it to "
    "verify against measured evidence, never a replacement.",
    "Study means the UInalogy agent studies the site.",
)

# ---------------------------------------------------------------------------
# Anatomy: nine layers every website has. Measurement says what is there;
# this says how UInalogy judges what it means. Every judgement cites
# measured evidence; opinion is labelled opinion.
# ---------------------------------------------------------------------------

ANATOMY: tuple[dict[str, str], ...] = (
    {"id": "purpose", "title": "Purpose layer",
     "asks": "the one job: sell, teach, convert, play, prove",
     "evidence": "primary CTA, hero claim, what the footer repeats; two "
                 "jobs competing at equal weight is a finding"},
    {"id": "content", "title": "Content layer",
     "asks": "words, numbers, images, proof",
     "evidence": "heading word count, claim specificity (named numbers "
                 "vs adjectives), reading level, shown vs merely said"},
    {"id": "structure", "title": "Structure layer",
     "asks": "information architecture: sections, order, navigation "
             "depth, href graph",
     "evidence": "order follows visitor questions (what, why, proof, "
                 "price, act) or the owner's org chart"},
    {"id": "layout", "title": "Layout layer",
     "asks": "grid, columns, margins, rhythm, density",
     "evidence": "container widths, gutter, spacing scale, alignment "
                 "lines, whitespace ratio per section"},
    {"id": "visual_system", "title": "Visual system layer",
     "asks": "colour roles, type scale, radius, shadow, icon set, "
             "image treatment",
     "evidence": "distinct value counts; fewer reused = system, "
                 "invented per section = decoration"},
    {"id": "interaction", "title": "Interaction layer",
     "asks": "every control, state, feedback, motion",
     "evidence": "response time, easing, duration, what changes and "
                 "what stays"},
    {"id": "technical", "title": "Technical layer",
     "asks": "stack, performance, accessibility, responsive behaviour, "
             "failure states",
     "evidence": "slow network, no JS, broken image behaviour observed, "
                 "not presumed"},
    {"id": "trust", "title": "Trust layer",
     "asks": "proof, names, dates, prices, policies, contact, "
             "copyright, who is behind it, what it knows",
     "evidence": "named, dated, priced claims vs anonymous assertion"},
    {"id": "memory", "title": "Memory layer",
     "asks": "what remains after closing the tab: one image, one "
             "phrase, one device",
     "evidence": "if nothing remains, competent at best however polished"},
)

LAYER_IDS = tuple(layer["id"] for layer in ANATOMY)
LAYER_VERDICTS = ("strong", "ordinary", "weak")

# Concept extraction, stated in this order, each backed by evidence.
CONCEPT_FIELDS = (
    ("one_sentence_concept",
     "the idea the whole page serves, in plain words; if it cannot be "
     "said in one sentence, that is the finding"),
    ("metaphor_material",
     "what the site pretends to be (paper, glass, machine, garden, "
     "stage) and where that shows: texture, radius, shadow, motion "
     "physics, wording"),
    ("signature_device",
     "the one repeatable move only this site makes, named, located, "
     "measured; no signature = template-grade, stated plainly"),
    ("tension",
     "the deliberate contrast that creates energy; absent tension means "
     "everything is one volume"),
    ("restraint_list",
     "what the site refuses: colours not used, sections not present, "
     "animations not run; restraint is evidence of concept"),
    ("system_vs_decoration_ratio",
     "values that repeat as tokens vs one-off values; high system = "
     "designed, high one-off = decorated"),
)

# The seven difference tests. Stands high/different only on evidence.
DIFFERENCE_TESTS: tuple[dict[str, str], ...] = (
    {"id": "five_second", "title": "Five-second test",
     "method": "after 5 seconds: what is it, who for, what next, "
               "measured against the hero's actual words and sizes"},
    {"id": "squint_grayscale", "title": "Squint / grayscale test",
     "method": "blur and desaturate: hierarchy must survive on size, "
               "weight, spacing alone; colour-carried hierarchy is fragile"},
    {"id": "removal", "title": "Removal test",
     "method": "mentally delete each section/device; what breaks is "
               "load-bearing, what changes nothing is filler; count both"},
    {"id": "swap", "title": "Swap test",
     "method": "replace logo and name with a competitor's; if nothing "
               "looks wrong, the design is generic however clean"},
    {"id": "memory", "title": "Memory test",
     "method": "one hour later, what is recalled without looking; the "
               "signature device should be the answer"},
    {"id": "phone", "title": "Phone test",
     "method": "the same tests at 390px, one thumb, bright light, slow "
               "network; difference that dies on mobile is decoration"},
    {"id": "cost", "title": "Cost test",
     "method": "what the difference cost: load time, complexity, "
               "accessibility, maintenance; heavy site buying small "
               "difference is a finding"},
)

TEST_IDS = tuple(t["id"] for t in DIFFERENCE_TESTS)
TEST_RESULTS = ("pass", "fail", "unknown")

# Scoring is evidence, not grades: per layer strong/ordinary/weak with
# its earning fact, three highest-leverage fixes, three load-bearing
# parts not to touch.
SCORING_RULE = (
    "No single score. Per layer: strong / ordinary / weak, each with the "
    "measured fact that earns it, plus the three highest-leverage fixes "
    "and the three things that must not be touched."
)

# ---------------------------------------------------------------------------
# Law catalogue: what it says, what is measured, the threshold used.
# Match / break / not-applicable, with location. Sources below.
# ---------------------------------------------------------------------------

def _law(group: str, name: str, says: str, measure: str,
         threshold: str = "") -> dict[str, str]:
    return {"group": group, "name": name, "says": says,
            "measure": measure, "threshold": threshold}


LAWS: tuple[dict[str, str], ...] = (
    # Perception -- Gestalt and visual principles
    _law("gestalt", "Proximity", "close = related",
         "gap within groups vs gap between groups",
         "within clearly smaller than between"),
    _law("gestalt", "Similarity", "alike = same job",
         "one treatment per role (links, buttons, tags); count exceptions"),
    _law("gestalt", "Common region", "inside one boundary = one group",
         "cards/panels vs the grouping the content claims"),
    _law("gestalt", "Uniform connectedness",
         "joined by a line = strongest group",
         "steppers, timelines, wires anchored to real points"),
    _law("gestalt", "Continuity", "eye follows lines/edges",
         "shared alignment lines per section; count stray edges"),
    _law("gestalt", "Closure", "mind completes shapes",
         "cropped/peek items signalling more; icons readable small"),
    _law("gestalt", "Figure-ground",
         "foreground separates from background",
         "contrast and elevation difference of overlays, sheets, modals"),
    _law("gestalt", "Common fate", "moves together = related",
         "grouped motion, stagger direction and timing"),
    _law("gestalt", "Pragnanz / simplicity",
         "eye prefers the simplest reading",
         "element count per viewport vs information carried"),
    _law("gestalt", "CRAP",
         "Contrast, Repetition, Alignment, Proximity",
         "checked as four separate counts"),
    _law("gestalt", "Hierarchy, balance, scale, dominance, unity",
         "one dominant element per viewport",
         "visual weight distribution; size ratios between levels form a "
         "scale, not random sizes"),
    # Cognition and decision -- Laws of UX
    _law("laws_of_ux", "Fitts", "big + close = fast",
         "target size and distance", "floor 24px WCAG AA; design "
         "target 44-48px for thumbs"),
    _law("laws_of_ux", "Hick", "choices cost time, logarithmically",
         "options per decision point; grouping, defaults, progressive "
         "disclosure present"),
    _law("laws_of_ux", "Jakob", "users expect other sites' conventions",
         "flag reinvented nav, links, icons, scroll behaviour"),
    _law("laws_of_ux", "Miller / chunking / working memory",
         "memory is small; chunk, do not cargo-cult 7",
         "group sizes and recall demands"),
    _law("laws_of_ux", "Cognitive load",
         "extraneous load killed",
         "competing CTAs, decoration near decisions, forced recall "
         "across screens"),
    _law("laws_of_ux", "Tesler",
         "irreducible complexity exists; system absorbs it, not the user",
         "who does the work: site or visitor"),
    _law("laws_of_ux", "Postel", "liberal in what it accepts",
         "forms: formats accepted, error forgiveness, undo"),
    _law("laws_of_ux", "Doherty",
         "feedback under ~400ms or progress shown",
         "response to every control", "400ms"),
    _law("laws_of_ux", "Aesthetic-usability",
         "beauty reads as usability and can mask defects",
         "function tested separately from looks"),
    _law("laws_of_ux", "Von Restorff",
         "the different item is remembered",
         "exactly one emphasis per view, or emphasis is noise"),
    _law("laws_of_ux", "Serial position / peak-end",
         "first, last, and peak moments carry memory",
         "what sits first/last; how the visit ends"),
    _law("laws_of_ux", "Goal-gradient / Zeigarnik",
         "visible progress pulls completion",
         "progress shown honestly, unfinished state visible"),
    _law("laws_of_ux", "Choice overload / selective attention",
         "curation vs dumping",
         "banner-blindness traps: real content styled like ads"),
    _law("laws_of_ux", "Pareto / Occam",
         "few elements carry most value",
         "remove until removal breaks something (the removal test)"),
    _law("laws_of_ux", "Parkinson", "work expands to fill space",
         "forms/steps sized to the task, not to the page"),
    # Usability -- Nielsen's 10 heuristics, checked on operated controls
    _law("nielsen", "Visibility of status", "system status visible",
         "operated controls, not screenshots"),
    _law("nielsen", "Match to real world", "user's language and concepts",
         "operated controls, not screenshots"),
    _law("nielsen", "User control and freedom", "exits, undo",
         "operated controls, not screenshots"),
    _law("nielsen", "Consistency and standards", "same word, same act",
         "operated controls, not screenshots"),
    _law("nielsen", "Error prevention", "prevent before message",
         "operated controls, not screenshots"),
    _law("nielsen", "Recognition over recall", "visible options",
         "operated controls, not screenshots"),
    _law("nielsen", "Flexibility and efficiency", "shortcuts, defaults",
         "operated controls, not screenshots"),
    _law("nielsen", "Aesthetic and minimalist design",
         "no irrelevant information competing",
         "operated controls, not screenshots"),
    _law("nielsen", "Error recovery", "plain language, constructive",
         "operated controls, not screenshots"),
    _law("nielsen", "Help where needed", "task-focused help",
         "operated controls, not screenshots"),
    # Typography
    _law("typography", "Body first", "body set before display",
         "size, line-height, line length",
         "15-25px web; line-height 120-145% up to 1.5 long text; "
         "45-90 characters, 45-75 comfortable"),
    _law("typography", "Type scale", "a ratio, reused",
         "hierarchy by size + weight + colour, not size alone; two "
         "weights usually enough; at most 2 families"),
    _law("typography", "Letter-spacing",
         "tightens as size grows; caps tracked out",
         "paragraph separation by space or indent, never both"),
    _law("typography", "Font loading",
         "swap behaviour, fallback match",
         "layout shift measured on load"),
    # Colour
    _law("colour", "Roles not raw colours",
         "primary, surface, on-surface, error; shade scales",
         "each colour 5-10 steps, greys 8-10 shades, tinted neutrals"),
    _law("colour", "Contrast", "WCAG AA",
         "text and UI contrast ratios; colour never the only signal",
         "text >= 4.5:1; large text and UI parts >= 3:1"),
    _law("colour", "60-30-10 distribution",
         "dominant, secondary, accent area",
         "checked by measured area, not palette swatches"),
    # Layout and spacing
    _law("layout", "Spacing scale", "base unit, values reused",
         "more space around a group than within it; start with too "
         "much whitespace", "4/8px base"),
    _law("layout", "Grid", "columns, gutters, container",
         "breakpoints where content breaks, not device names; reflow "
         "at 320px without sideways scroll"),
    _law("layout", "Optical alignment",
         "optical over mathematical where they differ",
         "icons, type, round shapes; nested radius = outer - padding"),
    # Motion
    _law("motion", "Easing",
         "nothing moves linearly: ease-out entering/responding, "
         "ease-in exiting, ease-in-out between resting states; "
         "springs for physical feel",
         "computed transition/animation timing functions"),
    _law("motion", "Durations", "feedback immediate even when "
         "completion is not", "measured durations per interaction",
         "micro 100-150ms; small 150-250ms; large 250-400ms"),
    _law("motion", "Disney principles that transfer",
         "slow in/out, timing, staging, follow-through/overlap, arcs, "
         "squash subtly on press; anticipation sparingly",
         "stagger 30-60ms"),
    _law("motion", "Motion explains change",
         "where from, where to; reduced-motion respected; animation "
         "never blocks input", "operated with reduced-motion on"),
    # Accessibility and platform
    _law("accessibility", "WCAG 2.2 AA baseline",
         "contrast, focus visible and not obscured, keyboard path "
         "complete, alt quality, heading order, 200% zoom/reflow, "
         "colour not alone", "target >= 24px, 44/48 preferred"),
    _law("platform", "Apple HIG lens",
         "purpose, agency, responsibility, familiarity, flexibility, "
         "simplicity, craft, delight; clarity, deference, depth",
         "lens check, not a pass/fail gate"),
    _law("platform", "Material 3 lens",
         "roles over colours, type roles over sizes, adaptive layout "
         "by width class, motion with meaning, tokens reused",
         "lens check, not a pass/fail gate"),
    _law("performance", "Performance as design",
         "LCP, CLS, INP, total weight, request count; perceived speed "
         "counts as design, measured separately from raw speed",
         "a beautiful site that arrives late stands lower"),
)

LAW_GROUPS = tuple(dict.fromkeys(law["group"] for law in LAWS))
LAW_RESULTS = ("match", "break", "not-applicable", "unknown")

# ---------------------------------------------------------------------------
# Standing references: the course shelf and the always-keep-up checklist
# every analysis and design is checked against.
# ---------------------------------------------------------------------------

SOURCES: tuple[dict[str, str], ...] = (
    {"name": "Laws of UX", "url": "https://lawsofux.com/llms.txt",
     "role": "30 psychology laws; the catalogue behind LAWS"},
    {"name": "web.dev Learn Responsive Design",
     "url": "https://web.dev/learn/design",
     "role": "responsive/layout spine"},
    {"name": "Nielsen Norman Group, 10 Usability Heuristics",
     "url": "https://www.nngroup.com/articles/ten-usability-heuristics/",
     "role": "the evaluation grid"},
    {"name": "Interaction Design Foundation, Visual Design",
     "url": "https://ixdf.org/literature/topics/visual-design",
     "role": "unity, Gestalt, hierarchy, contrast, scale, dominance"},
    {"name": "Refactoring UI", "url": "https://refactoringui.com/",
     "role": "parameterisable hierarchy/spacing/type/colour tactics"},
    {"name": "Butterick's Practical Typography",
     "url": "https://practicaltypography.com/typography-in-ten-minutes.html",
     "role": "body text first"},
    {"name": "Material Design 3", "url": "https://m3.material.io/get-started",
     "role": "colour roles, type roles, shape, elevation, motion, tokens"},
    {"name": "Apple Human Interface Guidelines",
     "url": "https://developer.apple.com/design/human-interface-guidelines/design-principles",
     "role": "design principles lens"},
    {"name": "WCAG 2.2",
     "url": "https://uiuxpass.com/guides/wcag-22-checklist-designers.html",
     "role": "the AA floor"},
    {"name": "Gestalt in practice",
     "url": "https://www.uiuxatlas.com/lessons/visual-design/gestalt-principles/",
     "role": "Gestalt with UI examples"},
    {"name": "CRAP principles",
     "url": "https://tcu-dcda.github.io/MALA60970-textbook/chapters/04-crap-principles.html",
     "role": "Contrast, Repetition, Alignment, Proximity"},
    {"name": "12 principles of animation for interfaces",
     "url": "https://movin.design/blog/twelve-principles-of-animation-for-interfaces/",
     "role": "which Disney principles transfer to UI"},
)

ALWAYS_KEEP_UP = (
    "One job per page, one dominant element per viewport, one primary action.",
    "Hierarchy by size + weight + colour + space, never size alone; "
    "survives grayscale.",
    "Spacing from a scale, more around groups than within; whitespace first.",
    "Type: body set first, 45-75 characters per line, line-height ~1.5, "
    "scale reused, two weights, two families maximum.",
    "Colour by role with shade scales; contrast AA; colour never alone.",
    "Group by proximity first, similarity second, containers last.",
    "Targets big and near (44-48px thumbs); choices few, grouped, defaulted.",
    "Conventions for plumbing (Jakob); novelty only where it is the point.",
    "Feedback under 400ms or progress shown; every state designed: "
    "hover, focus, active, disabled, loading, error, empty.",
    "Motion: ease-out in, ease-in out, 100-400ms, explains change, "
    "reduced-motion respected, never blocks input.",
    "Phone is proof: 390px, one thumb, slow network, bright light.",
    "Difference must pass removal, swap, and memory tests, and pay "
    "little in speed, complexity, or accessibility.",
)

# ---------------------------------------------------------------------------
# The five gated outputs. None is produced until the owner asks for that
# one, for a named target. Each is separate; asking for one does not
# start the others. A run without a named output ends with findings.
# ---------------------------------------------------------------------------

OUTPUTS: dict[int, dict[str, Any]] = {
    1: {
        "name": "design.md",
        "title": "A complete design.md file",
        "contains": (
            "tokens: colour, type scale, spacing, radius, shadow, motion",
            "layout grid", "every section's geometry",
            "component inventory with states", "interaction rules",
            "laws matched/broken", "fixed-vs-selected reading per value",
        ),
        "rule": "Measured values only; unknowns marked unknown.",
    },
    2: {
        "name": "per-section-md",
        "title": "Complete md file per section",
        "contains": (
            "one file per section (hero.md, header.md, footer.md, ...)",
            "that section's full measurement", "wording", "links",
            "animation", "porting guide for that section alone",
        ),
        "rule": "Delivered separately, as asked.",
    },
    3: {
        "name": "single-html-copy",
        "title": "Copy the entire frontend in a single HTML file",
        "contains": ("single self-contained HTML file",),
        "rule": "Yes only at 99.99% certainty, otherwise the plain "
                "reason why not. Certainty needs all of: static "
                "frontend, no login/backend state, no live API keys or "
                "CORS-bound data, assets and fonts embeddable (licence "
                "allows), no server-rendered personalisation. Typical "
                "blockers named per target: backend/API dependency, "
                "auth-gated states, licensed fonts/images that cannot "
                "be embedded, WebGL/canvas engines with external "
                "assets, the site's own copyrighted copy (private study "
                "copy vs public use stated in the report). Any blocker "
                "means the answer is the blocker list, not a near-copy "
                "presented as the copy.",
        "certainty_required": 99.99,
        "blockers": (
            "backend/API dependency", "auth-gated states",
            "licensed fonts/images not embeddable",
            "WebGL/canvas engines with external assets",
            "copyrighted copy", "live API keys or CORS-bound data",
            "server-rendered personalisation",
        ),
    },
    4: {
        "name": "recon-zip",
        "title": "Deepest 7-level recon and research zip",
        "levels": (
            "1 surface/visual", "2 DOM and layout geometry",
            "3 style system and tokens",
            "4 interaction and state machines",
            "5 network, assets, APIs, CDNs",
            "6 stack/framework/build traces",
            "7 intent: laws, custom vs template, avoided parts, "
            "must-add parts",
        ),
        "contains": (
            "per-pixel detail files, loading screen to footer note",
            "animation notes", "design notes (strictly)",
            "avoided and must-add parts", "design.md",
            "per-section porting guides",
            "language stack: what, why, who, where, how many",
            "requirements to create the same or a better version",
            "evidence ledger", "the agent's closing 10 lines",
        ),
        "rule": "Zip holds every level; a missing level is named missing.",
    },
    5: {
        "name": "compare-loop",
        "title": "Compare my creation against the actual target",
        "contains": (
            "screenshot diff at matched widths/scroll",
            "geometry diff: boxes, gaps, type", "colour diff",
            "interaction diff: each control operated on both",
        ),
        "rule": "A loop with a stop rule, not open-ended: iterate until "
                "agreed thresholds hit, or a real blocker (access, "
                "licence, backend) stops it, reported plainly with the "
                "remaining diff list. Until it hits, or the blocker is "
                "proven.",
    },
}

# ---------------------------------------------------------------------------
# Add-ons (owner order 2026-12-28). Systematic add-ons on the dedicated
# agent; the original design stays and nothing original is replaced.
# They widen study/build area only.
# ---------------------------------------------------------------------------

ADDONS: dict[str, dict[str, Any]] = {
    "design_to_code": {
        "title": "Add-on A: design-to-code (screenshot -> website)",
        "trigger": "owner gives a screenshot / mockup / Figma frame / "
                   "design image and wants a website like it",
        "method": (
            "pick source mode + surface track",
            "forensic read of pixels: grid, spacing, type, colour, radii, "
            "with observed/inferred/substituted labels",
            "font identify + licence + legal match (Geist fallback)",
            "fidelity contract", "macro-to-micro build",
            "responsive recomposition per section",
            "SVG-only icons, zero emoji",
            "rendered comparison, at least two correction passes",
            "readiness verdict",
        ),
        "verdicts": ("READY", "READY WITH SUBSTITUTIONS", "NOT READY",
                     "UNVERIFIED"),
        "fit": "screenshot is evidence, not the review; unknowns the "
               "image never showed (hover, mobile, states) stay "
               "labelled inferred; references load only when their "
               "step applies",
    },
    "reverse_engineer": {
        "title": "Add-on B: reverse-engineer-website (case study + "
                 "build the same)",
        "trigger": "owner gives a website URL and says case-study it and "
                   "build exactly like it",
        "method": (
            "confirm URL/scope/stack (Next.js default, owner's stack wins)",
            "capture full-page desktop 1440 + mobile 390, copy, images, "
            "metadata via Context.dev (key required; never printed, "
            "never in generated site)",
            "slice and inspect every tile",
            "probe original motion/widgets read-only, non-GET blocked, "
            "no form submit",
            "build resting page with design-to-code",
            "snapshot build, side-by-side tile compare + pixel diff",
            "fix root causes, at least two passes per viewport",
            "bring to life: interactive-showcases, web-animations, "
            "micro-interactions companions",
            "probe build against reference counts",
            "ui-review final",
            "handover with mismatch numbers, substitutions, one "
            "readiness verdict; never claim 1:1 beyond evidence",
        ),
        "limits": (
            "one URL one page", "public pages only, no login/paywall/"
            "bot bypass", "canvas/WebGL/Lottie/video and pointer-follow "
            "motion not probed", "commercial fonts substituted, never "
            "copied", "backend/forms/payments not recreated",
            "owner responsible for reuse rights",
            "third-party scripts: first execution needs owner's explicit "
            "word, then only the named script for the named target",
        ),
        "fit": "case-study half runs the full UInalogy engine first, "
               "findings signed by the sub-agent; build half follows "
               "this pipeline; compare loop stops at thresholds or "
               "proven blocker with diff list, per output 5",
    },
}

# Companion shelf inside REA-Web: on request, never loaded wholesale.
REA_COMPANIONS = (
    "micro-interactions", "web-animations", "interactive-showcases",
    "ui-review", "make-font", "token-mapping", "build-design-system",
    "migrate-design-system", "component-docs", "design-system-boss",
    "make-logo", "make-motion",
)

ADDON_RULES = (
    "Study runs on the UInalogy agent.",
    "Engine additions/patches allowed freely, removals never.",
    "Exact-build order after a completed study loads REA-Web over the "
    "studied design; details the study did not give are taken from "
    "that skill (capture/probe/compare fills the gaps).",
    "Loading REA-Web during study is the agent's decision, recorded "
    "per run either way.",
    "Original engine, nine-layer anatomy, laws, verification by the "
    "sub-agent, and five gated outputs stay unchanged under add-ons.",
)

MODES = ("study", "output", "design_to_code", "reverse_engineer")

# ---------------------------------------------------------------------------
# Pure checks: measured values in, verdicts out. No I/O, no agent.
# ---------------------------------------------------------------------------

class UinalogyError(ValueError):
    """A request the engine refuses, with the plain reason."""


def validate_target(url: str) -> dict[str, str]:
    """One target website, http(s), named host. Nothing else runs."""
    text = str(url or "").strip()
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UinalogyError(
            f"target must be an http(s) website URL, got {url!r}")
    if parsed.username or parsed.password:
        raise UinalogyError(
            "target URL carries credentials; UInalogy never logs in "
            "unless the owner orders it for that target")
    return {"url": text, "host": parsed.hostname or parsed.netloc,
            "scheme": parsed.scheme}


def gate_output(output: Optional[int], *, owner_asked: bool,
                mode: str = "study") -> dict[str, Any]:
    """Five outputs gated, findings only by default.

    A study run produces findings. An output is produced only when the
    owner asked for that one, for that target; asking for one does not
    start the others. Add-on modes are their own owner triggers.
    """
    if mode not in MODES:
        raise UinalogyError(f"unknown mode {mode!r}; modes are {MODES}")
    if mode in ADDONS:
        return {"mode": mode, "output": None, "gated": False,
                "reason": f"{mode} is an owner-triggered add-on; the "
                          "original engine and gating stay unchanged"}
    if output is None:
        if mode == "output":
            raise UinalogyError("output mode needs an output number 1-5")
        return {"mode": "study", "output": None, "gated": False,
                "reason": "findings only; no output asked, none produced"}
    if output not in OUTPUTS:
        raise UinalogyError(f"output must be 1-5, got {output!r}")
    if not owner_asked:
        raise UinalogyError(
            f"output {output} ({OUTPUTS[output]['name']}) is gated: it "
            "is produced only when the owner asks for that one, for "
            "that target")
    return {"mode": "output", "output": output, "gated": True,
            "reason": f"owner asked for output {output} "
                      f"({OUTPUTS[output]['name']}) for this target; "
                      "the other four stay gated"}


def fixed_vs_selected(values: Iterable[Any], *, min_repetitions: int = 3
                      ) -> dict[str, Any]:
    """A value is fixed/system only when repetition proves it.

    Counts exact values; values repeating at least ``min_repetitions``
    times read as fixed tokens, the rest as selected once. The reading
    and its justification travel together.
    """
    counts = Counter(values)
    fixed = {v: c for v, c in counts.items() if c >= min_repetitions}
    selected = {v: c for v, c in counts.items() if c < min_repetitions}
    total = sum(counts.values())
    return {
        "fixed": fixed, "selected_once": selected,
        "distinct": len(counts), "total": total,
        "system_ratio": (sum(fixed.values()) / total) if total else 0.0,
        "reading": "fixed where repetition proves a token; selected "
                   "once elsewhere",
    }


def system_vs_decoration(token_values: Iterable[Any],
                         one_off_values: Iterable[Any]) -> dict[str, Any]:
    """System-vs-decoration ratio from counted values, not adjectives."""
    tokens = list(token_values)
    one_offs = list(one_off_values)
    total = len(tokens) + len(one_offs)
    ratio = (len(tokens) / total) if total else 0.0
    verdict = ("designed" if ratio >= 0.7 else
               "mixed" if ratio >= 0.4 else "decorated")
    return {"token_count": len(tokens), "one_off_count": len(one_offs),
            "ratio": ratio, "verdict": verdict}


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(c: int) -> float:
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def parse_colour(value: str) -> tuple[int, int, int]:
    """#rgb / #rrggbb / rgb(r,g,b) -> (r, g, b). Anything else refuses."""
    text = str(value or "").strip().lower()
    match = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", text)
    if match:
        hexpart = match.group(1)
        if len(hexpart) == 3:
            hexpart = "".join(ch * 2 for ch in hexpart)
        return tuple(int(hexpart[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    match = re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", text)
    if match:
        return tuple(int(g) for g in match.groups())  # type: ignore[return-value]
    raise UinalogyError(f"unparseable colour {value!r}")


def contrast_ratio(foreground: str, background: str) -> dict[str, Any]:
    """WCAG contrast with AA verdicts for text and large/UI."""
    lum_fg = _relative_luminance(parse_colour(foreground))
    lum_bg = _relative_luminance(parse_colour(background))
    lighter, darker = max(lum_fg, lum_bg), min(lum_fg, lum_bg)
    ratio = (lighter + 0.05) / (darker + 0.05)
    return {"ratio": round(ratio, 2), "aa_text": ratio >= 4.5,
            "aa_large_or_ui": ratio >= 3.0,
            "threshold": "text >= 4.5:1; large text and UI >= 3:1"}


def target_size_check(width_px: float, height_px: float) -> dict[str, Any]:
    """Fitts/WCAG floor 24px; thumb design target 44-48px."""
    smallest = min(float(width_px), float(height_px))
    return {"width": width_px, "height": height_px,
            "wcag_floor_24": smallest >= 24,
            "thumb_target_44": smallest >= 44,
            "verdict": ("thumb-grade" if smallest >= 44 else
                        "passes floor, below thumb target"
                        if smallest >= 24 else "below WCAG floor")}


def spacing_scale(values: Iterable[float]) -> dict[str, Any]:
    """Spacing values against a 4/8px base unit, reused or invented."""
    vals = [float(v) for v in values if float(v) > 0]
    if not vals:
        return {"base": None, "on_scale": 0, "off_scale": [],
                "verdict": "unknown: no spacing measured"}
    for base in (8, 4):
        off = [v for v in vals if v % base != 0]
        if not off:
            return {"base": base, "on_scale": len(vals), "off_scale": [],
                    "verdict": f"clean {base}px scale, values reused"}
    off8 = [v for v in vals if v % 8 != 0]
    return {"base": 4, "on_scale": len(vals) - len(off8),
            "off_scale": sorted(set(off8)),
            "verdict": "off-scale values present; system reading weakens"}


def type_scale(sizes: Iterable[float]) -> dict[str, Any]:
    """Type sizes: a reused ratio, or random sizes wearing a scale."""
    uniq = sorted({float(s) for s in sizes if float(s) > 0})
    if len(uniq) < 3:
        return {"sizes": uniq, "ratios": [], "verdict":
                "unknown: fewer than three sizes measured"}
    ratios = [round(b / a, 3) for a, b in zip(uniq, uniq[1:])]
    spread = max(ratios) - min(ratios)
    return {"sizes": uniq, "ratios": ratios,
            "verdict": ("a scale: ratios cluster" if spread <= 0.15
                        else "random sizes, not a scale")}


def motion_check(duration_ms: float, easing: str) -> dict[str, Any]:
    """Duration band + easing rule; linear is always a break."""
    easing_text = str(easing or "").strip().lower()
    band = ("micro" if duration_ms <= 150 else
            "small" if duration_ms <= 250 else
            "large" if duration_ms <= 400 else "over-large")
    return {"duration_ms": duration_ms, "band": band, "easing": easing,
            "linear_break": easing_text == "linear",
            "threshold": "micro 100-150ms; small 150-250ms; "
                         "large 250-400ms; nothing moves linearly"}


def revisit_diff(previous: Mapping[str, Any],
                 current: Mapping[str, Any]) -> dict[str, Any]:
    """Revisit diff: what changed since the saved run, key by key."""
    changed, added, removed, same = {}, {}, {}, []
    for key in sorted(set(previous) | set(current)):
        if key not in previous:
            added[key] = current[key]
        elif key not in current:
            removed[key] = previous[key]
        elif previous[key] != current[key]:
            changed[key] = {"was": previous[key], "now": current[key]}
        else:
            same.append(key)
    return {"changed": changed, "added": added, "removed": removed,
            "unchanged": same}


def coverage(passes_done: Iterable[str]) -> dict[str, Any]:
    """Coverage against the twelve passes; missing is named, never hid."""
    done = [p for p in PASS_IDS if p in set(passes_done)]
    missing = [p for p in PASS_IDS if p not in set(passes_done)]
    return {"done": done, "missing": missing,
            "complete": not missing,
            "verdict": ("all twelve passes measured" if not missing
                        else f"INCOMPLETE: passes missing {missing}")}


def validate_claim(claim: Mapping[str, Any]) -> dict[str, Any]:
    """One claim: text, confidence label, evidence. Unknown stays plain."""
    text = str(claim.get("claim") or "").strip()
    label = str(claim.get("confidence") or "").strip().lower()
    evidence = str(claim.get("evidence") or "").strip()
    if not text:
        raise UinalogyError("claim text missing")
    if label not in CONFIDENCE_LABELS:
        raise UinalogyError(
            f"claim confidence must be one of {CONFIDENCE_LABELS}, "
            f"got {label!r}: {text[:80]!r}")
    if label == "measured" and not evidence:
        raise UinalogyError(
            f"measured claim without evidence is not measured: {text[:80]!r}")
    return {"claim": text, "confidence": label, "evidence": evidence,
            "location": str(claim.get("location") or "")}


def parse_agent_output(text: str) -> dict[str, Any]:
    """Parse the dedicated agent's JSON. Malformed is an error, never
    empty findings. Claims are validated one by one; a bad label or an
    evidence-free measured claim fails the whole parse plainly."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        return {"error": f"malformed UInalogy output: {exc}"}
    if not isinstance(data, dict):
        return {"error": "malformed UInalogy output: object expected"}
    try:
        claims = [validate_claim(c) for c in data.get("claims") or []]
    except UinalogyError as exc:
        return {"error": f"malformed UInalogy output: {exc}"}
    passes = data.get("passes") or {}
    if not isinstance(passes, dict):
        return {"error": "malformed UInalogy output: passes object expected"}
    unknown_passes = [p for p in passes if p not in PASS_IDS]
    if unknown_passes:
        return {"error": f"malformed UInalogy output: unknown passes "
                         f"{unknown_passes}"}
    layers = data.get("anatomy") or {}
    for layer_id, entry in layers.items():
        if layer_id not in LAYER_IDS:
            return {"error": f"malformed UInalogy output: unknown layer "
                             f"{layer_id!r}"}
        verdict = str((entry or {}).get("verdict") or "").lower()
        if verdict and verdict not in LAYER_VERDICTS:
            return {"error": f"malformed UInalogy output: layer "
                             f"{layer_id} verdict {verdict!r}"}
        if verdict and not str((entry or {}).get("earning_fact") or "").strip():
            return {"error": f"malformed UInalogy output: layer "
                             f"{layer_id} verdict without earning fact"}
    tests = data.get("difference_tests") or {}
    for test_id, entry in tests.items():
        if test_id not in TEST_IDS:
            return {"error": f"malformed UInalogy output: unknown test "
                             f"{test_id!r}"}
        result = str((entry or {}).get("result") or "").lower()
        if result and result not in TEST_RESULTS:
            return {"error": f"malformed UInalogy output: test "
                             f"{test_id} result {result!r}"}
    laws = data.get("laws") or []
    for entry in laws:
        result = str((entry or {}).get("result") or "").lower()
        if result not in LAW_RESULTS:
            return {"error": f"malformed UInalogy output: law result "
                             f"{result!r}"}
        if result in ("match", "break") and not (
                str(entry.get("location") or "").strip()
                and str(entry.get("measured") or "").strip()):
            return {"error": "malformed UInalogy output: law match/break "
                             "needs location and measured value"}
    return {
        "claims": claims, "passes": passes, "anatomy": layers,
        "concept": data.get("concept") or {},
        "difference_tests": tests, "laws": laws,
        "findings": data.get("findings") or [],
        "opinion": data.get("opinion") or [],
        "custom_designs": data.get("custom_designs") or [],
        "highest_leverage_fixes": data.get("highest_leverage_fixes") or [],
        "do_not_touch": data.get("do_not_touch") or [],
        "not_checked": data.get("not_checked") or [],
        "evidence": data.get("evidence") or [],
        "output_content": data.get("output_content"),
        "rea_web_loaded": bool(data.get("rea_web_loaded")),
        "rea_web_reason": str(data.get("rea_web_reason") or ""),
    }


def stands_high(tests: Mapping[str, Any]) -> dict[str, Any]:
    """Stands high/different claimed only where tests pass on evidence."""
    results = {tid: str((tests.get(tid) or {}).get("result") or "unknown")
               for tid in TEST_IDS}
    passed = [t for t, r in results.items() if r == "pass"]
    failed = [t for t, r in results.items() if r == "fail"]
    return {"results": results, "passed": passed, "failed": failed,
            "stands_high": len(passed) >= 5 and not failed,
            "rule": "evidence, not adjectives; removal, swap and memory "
                    "must pass for difference to be real",
            "core_difference": all(results[t] == "pass" for t in
                                   ("removal", "swap", "memory"))}


def single_html_verdict(blockers: Iterable[str],
                        certainty: Optional[float] = None
                        ) -> dict[str, Any]:
    """Output 3: yes only at 99.99% certainty, else the blocker list."""
    found = [str(b) for b in blockers if str(b).strip()]
    if found:
        return {"yes": False, "blockers": found,
                "answer": "blocker list, not a near-copy presented as "
                          "the copy"}
    if certainty is None or certainty < OUTPUTS[3]["certainty_required"]:
        return {"yes": False, "blockers": [],
                "answer": f"certainty {certainty} below 99.99; plain "
                          "reason stated, no copy claimed"}
    return {"yes": True, "blockers": [],
            "answer": "static, embeddable, no backend state: single "
                      "HTML copy at stated certainty"}


def engine_manifest() -> dict[str, Any]:
    """The whole engine in one readable manifest, for prompts and tests."""
    return {
        "engine_version": ENGINE_VERSION, "defined": BIBLE_DEFINED,
        "method": list(METHOD),
        "viewports": [dict(v) for v in VIEWPORTS],
        "passes": [{"id": p["id"], "order": p["order"],
                    "title": p["title"],
                    "measures": list(p["measures"])} for p in PASSES],
        "states": list(STATES), "hard_rules": list(HARD_RULES),
        "anatomy": [dict(layer) for layer in ANATOMY],
        "concept_fields": [name for name, _ in CONCEPT_FIELDS],
        "difference_tests": [dict(t) for t in DIFFERENCE_TESTS],
        "law_groups": list(LAW_GROUPS), "law_count": len(LAWS),
        "sources": [dict(s) for s in SOURCES],
        "always_keep_up": list(ALWAYS_KEEP_UP),
        "outputs": {str(k): {"name": v["name"], "title": v["title"]}
                    for k, v in OUTPUTS.items()},
        "addons": {k: {"title": v["title"], "trigger": v["trigger"]}
                   for k, v in ADDONS.items()},
        "rea_companions": list(REA_COMPANIONS),
        "addon_rules": list(ADDON_RULES),
        "scoring_rule": SCORING_RULE,
    }
