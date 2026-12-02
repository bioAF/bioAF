# Frontend dependencies

`package.json` declares the frontend's dependencies and `package-lock.json` pins every resolved version. Every
installer uses the lock strictly:

| Consumer | Command |
| --- | --- |
| Frontend image (`docker/Dockerfile.frontend`) | `npm ci` on `node:24.22.3-alpine3.24` (pinned by digest in `docker/image-inputs.json`) |
| CI lint, contracts, types and tests (`.github/workflows/ci.yml`) | `npm ci` on Node 24 (`actions/setup-node` selects the latest 24.x) |
| Manual development | `npm ci` on Node 24 |

`npm ci` fails when the lock does not match `package.json`; it never rewrites the lock. Use Node 24 locally too: a
newer npm can rewrite the lock's format without changing any selection.

## Framework, React and lint

Next.js 16 (Active LTS since 2025-10-21; its policy keeps a major in Maintenance LTS for two years after release) with
React and React DOM 19, `@types/react`/`@types/react-dom` 19, ESLint 10 and `eslint-config-next` 16. Next.js 15
security releases end 2027-01-31 ([support policy](https://nextjs.org/support-policy)). Next.js 16 requires Node
`>=20.9.0`; the image and CI run Node 24.

- **Bundler.** `npm run dev` and `npm run build` pass `--webpack`. Next.js 16 defaults to Turbopack, and both PDF
  viewers resolve their pdf.js worker with `new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url)`, which
  Webpack emits as `.next/static/media/pdf.worker.min.<hash>.mjs`. Changing bundler needs its own proof that both
  viewers still load that worker (`scripts/ci/frontend_image_smoke.sh` checks the emitted asset is served).
- **React.** The App Router renders with the React canary bundled in `next`, so the declared React matches it (19).
  `react-is` is declared at the same version: it is a Recharts peer, Recharts uses it to flatten fragments among
  chart children, and the copy hoisted for `prop-types` (16) does not recognize React 19 elements, so fragment-wrapped
  children such as `<Cell>` were dropped. Keep `react-is` on React's major
  (`tests/consistency/rechartsReactIs.test.tsx`).
- **Lint.** `next lint` no longer exists, and `next build` no longer lints; `npm run lint` runs `eslint src` with
  `eslint.config.mjs` (Next core-web-vitals flat config). eslint-plugin-react-hooks 7 recommends the React Compiler
  rules; they are off until adopting them is its own change, so the hook rules match those before the upgrade.

### ESLint peer allowance

`eslint-config-next` 16.4.6 depends on three plugins whose declared `eslint` peer range stops before 10:

| Plugin (under `eslint-config-next`) | Declared `eslint` peer |
| --- | --- |
| `eslint-plugin-react` 7.37.5 | `^3 \|\| ^4 \|\| ^5 \|\| ^6 \|\| ^7 \|\| ^8 \|\| ^9.7` |
| `eslint-plugin-jsx-a11y` 6.10.2 | `^3 \|\| ^4 \|\| ^5 \|\| ^6 \|\| ^7 \|\| ^8 \|\| ^9` |
| `eslint-plugin-import` 2.32.0 | `^2 \|\| ^3 \|\| ^4 \|\| ^5 \|\| ^6 \|\| ^7.2.0 \|\| ^8 \|\| ^9` |

npm resolves them against ESLint 10 with `npm warn ERESOLVE overriding peer dependency` (no `--force` or
`legacy-peer-deps`), and `npm ls --all` exits 1 listing exactly these three edges as invalid. Next documents the gap
and wraps the plugins' rules for ESLint 10. This is the only accepted peer conflict (owner approval 2026-12-01; ESLint
9 reached end of life 2026-08-06): any other invalid edge, or an install failure, is a defect.
`tests/consistency/lintRules.test.ts` runs the real CLI and fails if a rule from any of these plugins stops reporting.
It is not a security exception and does not appear in `.github/security-exceptions.json`. Review it whenever ESLint,
`eslint-config-next` or one of these plugins changes, and remove this section when their releases declare the
installed ESLint and `npm ls --all` exits 0.

## Changing dependencies

From `frontend/`:

```bash
# Change a declaration or an override in package.json, then re-resolve without upgrading unrelated packages:
npm install --package-lock-only
npm ci

# Before pushing:
npm run lint && npm run contracts:check && npx tsc --noEmit && npx jest && npm run build
npm audit
```

Review the lock diff, not just the declaration: list every package whose version moved and why. Never use
`npm audit fix --force`, a global override across a major version, or an unreviewed fork.

## Overrides

`package.json` cannot carry comments, so the reason for each entry in `overrides` is recorded here. An override is a
security floor for a package that some parent's declared range still lets resolve to a vulnerable version. A fresh
`npm install` (or a lock refresh) would otherwise be free to select that version again.

Remove a floor only when every parent's declared range excludes the vulnerable versions; check with
`npm ls <package>` and the parents' `package.json` ranges, not with the current lock.

| Override | Advisories it closes | Parent whose range permits the vulnerable version |
| --- | --- | --- |
| `handlebars` `^4.7.10` | GHSA-8r5x-fm3f-whwj, GHSA-p8wg-vrv2-v86f, GHSA-xw65-4hp5-5hc7 and the 4.7.9 set | `ts-jest` (development) |
| `flatted` `^3.4.2` | GHSA-rf6f-7fwh-wjgh | `eslint` via `flat-cache`; `flat-cache` 6 (ESLint 10) now declares `^3.4.2` itself, so this floor can go once no other parent admits an older release (development) |
| `picomatch@^2.0.0` `^2.3.2`, `picomatch@^4.0.0` `^4.0.4` | GHSA-c2c7-rcm5-vvqj, GHSA-3v7f-55p6-f55p | `jest`, `micromatch`, `fdir` (development) |
| `glob@^10.0.0` `^10.5.0` | GHSA-5j98-mcp5-4vw2 | none today; kept for any future glob 10 consumer (development) |
| `@jest/reporters`, `jest-config`, `jest-runtime`: `glob` `^14.0.2` | GHSA-3g3m-2fjr-6pw4, and GHSA-g3hv-75wg-m249 through glob 13's `minimatch ^10.2.2` | Jest 30.5 declares `glob ^13.0.6` (development) |
| `test-exclude`: `glob` `^14.0.2`, `minimatch` `^11.0.1` | GHSA-3g3m-2fjr-6pw4, GHSA-g3hv-75wg-m249 | `test-exclude` 7 declares `glob ^10.4.1`, `minimatch ^10.2.2` (development) |
| `@typescript-eslint/typescript-estree`: `minimatch` `^11.0.1` | GHSA-g3hv-75wg-m249 | `typescript-estree` 8.x declares `minimatch ^10.2.2` (development) |
| `postcss@<8.5.23` `^8.5.23` | GHSA-fxqj-rqcc-2cmp | Next.js 15 pinned `postcss` 8.4.31 exactly; Next.js 16.4 pins 8.5.23, so the floor now matches no `next` copy and only guards peer ranges such as `autoprefixer` `^8.1.0` (runtime build) |
| `cross-spawn` `^7.1.0` | GHSA-ghv9-86vm-4v8m (command injection when spawning batch files on Windows) | `eslint` `^7.0.6`, Jest's `execa` 5 `^7.0.3` (development); remove once both parents declare `^7.1.0` |
| `dompurify` `^3.4.18` | GHSA-cg2g-xh64-v4q7, GHSA-mrv2-3pqr-j5jr, GHSA-c6gr-qvv4-5v3f, GHSA-6688-9rhm-gjv2, GHSA-55q2-fjhq-7xh7 | `jspdf` optional `^3.3.1` (runtime) |
| `fflate` `^0.8.3` | GHSA-px8p-9vwx-vf98 | `jspdf` `^0.8.1` (runtime) |
| `sharp` `^0.35.5` | GHSA-wq5f-xc86-pv6w, GHSA-rgj7-g3m4-5g8c | `next` optional `^0.34.3 \|\| ^0.35.5` (runtime) |
| `source-map-js` `^1.2.2` | GHSA-68fv-2mgg-jv7q | `postcss` `^1.2.0` on older 8.5 releases, which the `postcss` floor still admits (runtime build) |
| `ws` `^8.21.0` | GHSA-96hv-2xvq-fx4p, GHSA-58qx-3vcg-4xpx | `jsdom` (development) |
| `brace-expansion@^1.1.7` `^1.1.21`, `@^2.0.2` `^2.1.7`, `@^5.0.2` `^5.0.12` | GHSA-q2hr-2g5m-vwhr | `minimatch` 3.x, 5.x/9.x, 10.x (development) |
| `js-yaml@^3.13.1` `^3.15.2`, `js-yaml@^4.1.0` `^4.3.2` | GHSA-2883-xcg3-v3hh | `@istanbuljs/load-nyc-config`, `@redocly/openapi-core` (development) |
| `browserslist` `^4.28.9` | GHSA-73wf-gq98-2v4g | `autoprefixer`, `@babel/helper-compilation-targets` (development build) |
| `baseline-browser-mapping` `^2.11.0` | GHSA-w5vr-8v7q-w6rv | `browserslist` `^2.10.44` (development build) |
| `postcss-selector-parser@<6.1.5` `^6.1.5` | GHSA-rj75-hqrm-r3gf, GHSA-w9m9-85wc-3x92 | `@tailwindcss/typography` pins `6.0.10` exactly; `tailwindcss` and `postcss-nested` `^6.1.1` (development build) |
| `es-toolkit` `^1.51.0` | GHSA-9qjg-mfqr-5gqq (AIKIDO-2026-523264, `es-toolkit/compat` path writes through `constructor.prototype`) | `recharts` `^1.39.3` (runtime) |
| `@ungap/structured-clone` `^1.3.1` | AIKIDO-2026-11068 (`deserialize` constructs any global by name) | `mdast-util-to-hast` `^1.0.0` under `react-markdown` (runtime); `jest-worker` `^1.3.0` (test tooling) |
| `style-to-object@1.0.14`: `inline-style-parser` `^0.2.9` | AIKIDO-2026-866435 (comment-stripping regular expression) | `style-to-object` 1.0.14 pins `0.2.7` exactly, and `style-to-js` 1.1.21 pins that `style-to-object` exactly, under `react-markdown` > `hast-util-to-jsx-runtime` (runtime) |

The direct `next` and `eslint-config-next` declarations are held at `^16.4.6`, a supported major (below), above every
advisory 15.5.29 closed (GHSA-2464-fhr4-w9xw, GHSA-p3m5-59mp-jv5r, GHSA-2xp9-vwfh-vxw4, GHSA-p293-qw3h-jr36,
GHSA-4jqv-mc3x-m676, GHSA-mcj8-r9mp-w47p). The direct `postcss` declaration is held at `^8.5.33`, whose own range
requires `source-map-js` `^1.2.2`.

The direct `pdfjs-dist` declaration is held at `^6.5.438`. Both viewers parse untrusted PDFs (user uploads and
publisher papers); 6.3.289 and 6.4.299 fix CSS injection through font family names, super-linear regular expressions
and cyclic `Parent` walks (Aikido AIKIDO-2026-169371, AIKIDO-2026-990697), and 6.2.108 already closed
GHSA-hq66-cqwq-w95j. Its optional `@napi-rs/canvas` `^1.0.13` keeps the canvas parent and every platform binary at
one version above the 1.0.7 fix (AIKIDO-2026-687599); canvas is only loaded when pdf.js runs in Node, never in the
browser. pdf.js 6.5 declares Node `>=22.13.0 || >=24`, which the Node 24 build and runtime satisfy.
`src/__tests__/pdf-parser-bounds.test.ts` runs the real parser against malformed files with a deadline.

The direct `recharts` declaration is held at `^3.11.1` (AIKIDO-2026-172842, Sankey depth recursion, fixed in
3.9.2; the app draws no Sankey). Recharts requests `immer ^11.1.8` and `@reduxjs/toolkit` `2.x`; Toolkit 2.15 requests
`immer ^11.2.9`, so the single shared Immer copy is above the 11.1.9 prototype-pollution fix (AIKIDO-2026-445255)
without an override, and Recharts 3.9+ no longer pulls Immer 10. If `npm ls immer` ever shows a second 11.x copy
below 11.1.9, add an `immer` floor here.

`@ungap/structured-clone` reaches the browser through Markdown rendering: `mdast-util-to-hast` calls its default
`structuredClone(value)` to copy tree nodes, so the input to `deserialize` is what `serialize` just produced from
in-memory values, never serialized data from a request. `jest-worker` deserializes messages between Jest's own
processes. One deduplicated copy serves all three consumers.

Remove the `inline-style-parser` override when the `style-to-js` used by `hast-util-to-jsx-runtime` reaches
`style-to-object` 2.0.2 or later, which pins 0.2.9 itself. In this app the parser only sees `style` values the
Markdown pipeline generates (GFM column alignment): neither Markdown consumer renders raw HTML.
`src/__tests__/inline-style-parsing.test.ts` holds valid, commented, URL-bearing and malformed styles through
`style-to-js`.

### Parent-scoped overrides

An override nested under a package (`"test-exclude": {"glob": "^14.0.2"}`) applies to that package's whole
subtree, not only its direct dependency. Before adding one, list every edge it reaches (`npm ls <package>`): on
Jest 30.3, `"@jest/reporters": {"glob": ...}` also rewrote `test-exclude` 6's glob 7 dependency, which needs glob 7's
callback API. Version-selector keys across a major (`"glob@^10.0.0": "^14.0.2"`) produced a lock `npm ci` rejects.

A mismatched glob/minimatch pair installs and audits clean and still breaks: glob 10 with minimatch 11 matches
nothing. `tests/consistency/toolingGlobConsumers.test.ts` calls each overridden consumer's own copy the way the
consumer does; keep it passing when any of these overrides change.

## Findings with no patched release

`deepmerge` (GHSA-gcqx-w48m-w2h4, prototype poisoning in `mergeObject()`, every release up to 4.3.1, the latest) is
reached only through `jest-config`, which merges Jest's own configuration objects from this repository's
`jest.config.js`; no request, upload or other untrusted input reaches it. It needs a dated exception (see
`.github/security-exceptions.json`) until a fixed release or a Jest release without it exists.
