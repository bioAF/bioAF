import { readFileSync } from "fs";
import { join } from "path";

/**
 * Next.js 16 builds and serves development with Turbopack unless told otherwise, and it removed `next lint`.
 * Both PDF viewers resolve their pdf.js worker with `new URL(..., import.meta.url)`, which this app has only
 * proved under Webpack, and lint must stay a separate gate because `next build` no longer runs it. A script
 * that silently falls back to either default builds and passes, so these commands are held explicitly.
 */

const pkg = JSON.parse(readFileSync(join(__dirname, "..", "..", "package.json"), "utf8")) as {
  scripts: Record<string, string>;
};

function argv(script: string): string[] {
  return pkg.scripts[script].trim().split(/\s+/);
}

test.each(["dev", "build"])("`npm run %s` selects Webpack explicitly", (script) => {
  const args = argv(script);
  expect(args[0]).toBe("next");
  expect(args).toContain("--webpack");
  expect(args).not.toContain("--turbopack");
  expect(args).not.toContain("--turbo");
});

test("`next dev` does not write agent instruction files into the frontend", () => {
  // Next 16 writes and restores frontend/AGENTS.md on every `next dev` unless agentRules is false.
  // eslint-disable-next-line @typescript-eslint/no-require-imports
  const nextConfig = require("../../next.config.js") as { agentRules?: boolean };
  expect(nextConfig.agentRules).toBe(false);
});

test("`npm run lint` runs the ESLint CLI, not the removed `next lint`", () => {
  const args = argv("lint");
  expect(args[0]).toBe("eslint");
  expect(pkg.scripts.lint).not.toMatch(/\bnext\s+lint\b/);
});
