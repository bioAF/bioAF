/**
 * @jest-environment node
 */
import { spawnSync } from "child_process";
import { join } from "path";

/**
 * ESLint 10 is installed with npm's automatic peer override for eslint-plugin-react, eslint-plugin-jsx-a11y and
 * eslint-plugin-import, whose declared `eslint` peer stops at 9 (frontend/DEPENDENCIES.md). A config that loads
 * but no longer runs a plugin's rules passes lint on every file, so each plugin must still report something
 * through the real CLI and configuration, and an error must still fail the command.
 */

const FRONTEND = join(__dirname, "..", "..");
const ESLINT_BIN = join(FRONTEND, "node_modules", "eslint", "bin", "eslint.js");

interface Message {
  ruleId: string | null;
  severity: number;
}

function lint(code: string, filename: string): { status: number | null; messages: Message[] } {
  const run = spawnSync(
    process.execPath,
    [ESLINT_BIN, "--stdin", "--stdin-filename", filename, "--format", "json"],
    { cwd: FRONTEND, input: code, encoding: "utf8" },
  );
  if (run.status !== 0 && run.status !== 1) {
    throw new Error(`eslint crashed (exit ${run.status}): ${run.stderr}`);
  }
  const [result] = JSON.parse(run.stdout) as { messages: Message[] }[];
  return { status: run.status, messages: result.messages };
}

function rules(messages: Message[]): string[] {
  return messages.map((m) => m.ruleId ?? "");
}

jest.setTimeout(120_000);

test.each([
  [
    "react",
    "react/jsx-key",
    "export function L({ xs }: { xs: string[] }) {\n  return <ul>{xs.map((x) => <li>{x}</li>)}</ul>;\n}\n",
  ],
  [
    "react-hooks",
    "react-hooks/rules-of-hooks",
    'import { useState } from "react";\nexport function C({ on }: { on: boolean }) {\n  if (on) {\n    useState(0);\n  }\n  return null;\n}\n',
  ],
  [
    "@next/next",
    "@next/next/no-sync-scripts",
    'export function H() {\n  return <script src="https://example.invalid/a.js" />;\n}\n',
  ],
])("an error from %s fails the lint command", (_plugin, rule, code) => {
  const { status, messages } = lint(code, "src/components/LintProbe.tsx");
  expect(rules(messages)).toContain(rule);
  expect(status).toBe(1);
});

test.each([
  ["jsx-a11y", "jsx-a11y/aria-props", 'export function A() {\n  return <div aria-labelled="x" />;\n}\n', "src/components/LintProbe.tsx"],
  ["import", "import/no-anonymous-default-export", "export default () => null;\n", "src/lib/lintProbe.ts"],
])("%s rules still report", (_plugin, rule, code, filename) => {
  expect(rules(lint(code, filename).messages)).toContain(rule);
});

test("the project's exception for plain <img> elements is kept", () => {
  const { status, messages } = lint(
    'export function I() {\n  return <img src="/bioAF-logo.svg" alt="bioAF" />;\n}\n',
    "src/components/LintProbe.tsx",
  );
  expect(rules(messages)).not.toContain("@next/next/no-img-element");
  expect(status).toBe(0);
});

/**
 * eslint-plugin-react-hooks 7 (via eslint-config-next 16) recommends the React Compiler rules as errors. Adopting
 * them is separate work (owner decision, 2026-12-01): the framework migration keeps the hook rules it had.
 */
test("the hook rules are the ones in force before the framework migration", () => {
  const { status, messages } = lint(
    [
      'import { useEffect, useState } from "react";',
      "export function C({ id }: { id: string }) {",
      "  const [v, setV] = useState(0);",
      "  useEffect(() => {",
      "    setV(id.length);",
      "  }, []);",
      "  return <p>{v}</p>;",
      "}",
      "",
    ].join("\n"),
    "src/components/LintProbe.tsx",
  );
  const found = messages.filter((m) => m.ruleId?.startsWith("react-hooks/"));
  expect(found).toEqual([expect.objectContaining({ ruleId: "react-hooks/exhaustive-deps", severity: 1 })]);
  expect(status).toBe(0);
});

test("an unused disable directive is not reported", () => {
  const { messages } = lint(
    "// eslint-disable-next-line @next/next/no-img-element\nexport const x = 1;\n",
    "src/lib/lintProbe.ts",
  );
  expect(messages).toEqual([]);
});

test("build output is not linted", () => {
  const { messages } = lint("export default () => { useState(0) }\n", ".next/server/app/page.js");
  expect(messages.filter((m) => m.ruleId !== null)).toEqual([]);
});
