# design.how skills

The nine open design skills from [design.how](https://design.how) (MIT, © 2026 Arlan Marat, source: https://github.com/arla6ka/design.how) ship in this repository, next to this skill. They are unmodified copies; each folder carries the upstream `LICENSE`.

## Contents

- Where they are
- Which skill is used where
- Rules when using them in a clone
- Updating them

## Where they are

Each one is a sibling of this skill: `../ui-review/SKILL.md`, `../make-font/SKILL.md`, and so on. Installing this repository installs them too, so there is nothing to ask the user for and nothing to download during a run.

If a sibling folder is missing (a partial install), install it from the source. Ask the user first:

```bash
npx --yes skills@latest add https://design.how --skill ui-review --skill make-font --yes
```

A skill installed during a session may not be listed until the agent restarts. Read its `SKILL.md` directly in that case.

## Which skill is used where

| Skill | What it does | Use in this workflow |
|---|---|---|
| `ui-review` | Critiques a running build, accessibility included, and ranks what is broken | Step 10, as the last pass on the finished build at desktop and mobile width |
| `make-font` | Measures reference fonts and fits the closest open-licence font to them. Never copies outlines | Step 6, only when the original uses a commercial font and no open font is close enough to pass the comparison |
| `token-mapping` | Read-only report of hardcoded style values against the project's tokens | After step 8, when the user wants the clone cleaned up into tokens |
| `build-design-system` | Extracts tokens and components from an app's existing UI | After handover, when the user wants a design system from the clone |
| `component-docs` | Documents a component | After handover, on request |
| `migrate-design-system` | Moves screens onto an existing system's components | When the clone is built inside a project that already has a design system |
| `design-system-boss` | Routes vague whole-app design system requests to the others | Not used during a clone |
| `make-logo` | Makes a new logo | Not used during a clone. The original's logo is reused or replaced by the user |
| `make-motion` | Makes a motion video with Remotion | Not used for website animation. Use `web-animations` for that |

Only `ui-review` runs by default. The others run when their condition above is met or the user asks.

## Rules when using them in a clone

- The original site is the specification. A `ui-review` finding that would make the build look different from the original is reported to the user, not applied. Accessibility, keyboard, focus, and overflow findings are fixed, because those do not change the resting look.
- `make-font` output is a substitution. Record it in the handover like any other font substitute and re-run the comparison with it.
- Run the token and design-system skills only after the comparison is settled, and re-run the comparison afterwards. A refactor must not move pixels.
- These skills have their own instructions and scripts. Follow each skill's `SKILL.md` when you use it.

## Updating them

The copies were taken on 2026-12-16 from `https://design.how` (upstream repository at commit `1ce5304`). To refresh, in a scratch folder:

```bash
npx --yes skills@latest add https://design.how --skill '*' --copy --yes
```

Then replace the nine folders under `skills/` with the ones written to `.agents/skills/`, and keep the `LICENSE` file in each.
