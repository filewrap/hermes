# Build stack

Ask the user once which stack they want. Recommend Next.js. Use what they choose.

## Contents

- Choosing
- Next.js (recommended)
- Vite + React
- Other stacks
- Where the capture files go
- Dev server ports

## Choosing

| Stack | Pick it when |
|---|---|
| **Next.js (recommended)** | Default. Best for marketing pages: server-rendered HTML, image and font optimization, metadata, easy deploys |
| **Vite + React** | The user wants a plain single-page app with no server, or already uses Vite |
| **Other** | The user names it: Astro, SvelteKit, Nuxt, Remix, plain HTML and CSS |

If the working directory already contains a project, use that project's stack and conventions and skip scaffolding.

## Next.js (recommended)

```bash
npx create-next-app@latest <folder> --typescript --tailwind --eslint --app --src-dir --import-alias "@/*" --use-npm --yes
cd <folder>
npm run dev
```

- App Router, TypeScript, Tailwind CSS.
- One route per captured page: `src/app/page.tsx` for the home page, `src/app/<route>/page.tsx` for others.
- One component per section in `src/components/`, in page order.
- Design tokens (colors, fonts, radii, spacing) as CSS variables in `src/app/globals.css`.
- Fonts through `next/font`. Images through `next/image` with explicit width and height.
- Metadata from `.rea/reference/metadata.json` in `src/app/layout.tsx`.
- Keep sections as server components. Add `"use client"` only where there is interaction.

Checks: `npm run lint`, `npx tsc --noEmit`, `npm run build`.

## Vite + React

```bash
npm create vite@latest <folder> -- --template react-ts
cd <folder>
npm install
npm install tailwindcss @tailwindcss/vite
npm run dev
```

- Add the `@tailwindcss/vite` plugin in `vite.config.ts` and `@import "tailwindcss";` in the main stylesheet.
- One component per section in `src/components/`, composed in `src/App.tsx`.
- Fonts self-hosted in `public/fonts/` or loaded from a font service with `font-display: swap`.
- Title, description, and Open Graph tags in `index.html`.

Checks: `npm run lint`, `npx tsc -b`, `npm run build`.

## Other stacks

Use the framework's official scaffolding command and its normal project layout. The capture, slice, snapshot, and compare scripts do not depend on the stack. They only need the URL of the running dev server.

## Where the capture files go

- `.rea/` stays at the project root. It is working evidence, not part of the site.
- Copy the images you use from `.rea/reference/assets/` into the project's public folder with descriptive names, for example `public/images/hero-dashboard.webp`. Do not reference `.rea/` paths from the site.
- `.rea/.env` holds the Context.dev key and is ignored by git. Never copy the key into the project's own env files.
- Add `.rea/build/` and `.rea/compare/` to `.gitignore` if the user does not want comparison images committed.

## Dev server ports

| Stack | Default URL |
|---|---|
| Next.js | `http://localhost:3000` |
| Vite | `http://localhost:5173` |
| Astro | `http://localhost:4321` |
| SvelteKit | `http://localhost:5173` |
| Nuxt | `http://localhost:3000` |

If the port is taken, the dev server prints the one it chose. Pass that URL to `snapshot.mjs`.
