/**
 * @jest-environment node
 */
import { spawnSync } from "child_process";
import { existsSync } from "fs";
import { join } from "path";
import { RuleTester } from "eslint";

/**
 * The primary and danger actions are spelled once, in `components/ui/Button`. A raw `<button>` painted as
 * one (a `bg-bioaf-600`, `bg-bioaf-700` or `bg-red-600` fill with `text-white`) is a one-off. The ones left
 * from the sweep are recorded per file in the allowlist; lint holds each file to exactly its count, so the
 * total cannot rise, a file not on the list cannot gain one, and a converted button's allowance cannot be
 * spent on a new one.
 */

// eslint-disable-next-line @typescript-eslint/no-require-imports
const rule = require("../../eslint-rules/hand-rolled-action-button.cjs");
// eslint-disable-next-line @typescript-eslint/no-require-imports
const ALLOWLIST: Record<string, number> = require("../../eslint-rules/hand-rolled-action-button.allowlist.json");

const FRONTEND = join(__dirname, "..", "..");
const ROOT = "/repo/frontend/src";
const FILE = `${ROOT}/components/Probe.tsx`;

const tester = new RuleTester({
  languageOptions: { parserOptions: { ecmaFeatures: { jsx: true } } },
});

function opts(allowance: Record<string, number> = {}) {
  return [{ root: ROOT, allowance }];
}

function component(...buttons: string[]): string {
  return `export function Probe({ busy, save, cn }) {\n  return (\n    <div>\n${buttons.map((b) => `      ${b}`).join("\n")}\n    </div>\n  );\n}\n`;
}

const PRIMARY_STRING = `<button className="px-4 py-2 bg-bioaf-600 text-white rounded">Save</button>`;

tester.run("hand-rolled-action-button", rule, {
  valid: [
    // The legitimate raw buttons: chips, toggles, row affordances, dismissals, icon controls.
    { filename: FILE, options: opts(), code: component(`<button className="px-2 py-1 rounded-full border text-gray-700">Chip</button>`) },
    { filename: FILE, options: opts(), code: component(`<button className={busy ? "bg-bioaf-50 text-bioaf-700" : "bg-white"}>Toggle</button>`) },
    { filename: FILE, options: opts(), code: component(`<button aria-label="Close" onClick={() => save()}>x</button>`) },
    // A filled control that is not white-on-fill is not the primary action.
    { filename: FILE, options: opts(), code: component(`<button className="bg-bioaf-600 text-bioaf-50">Odd</button>`) },
    // A commented-out button is not a button.
    { filename: FILE, options: opts(), code: component(`<button /* className="bg-bioaf-600 text-white" */ type="button">Plain</button>`) },
    // Other elements are not raw buttons.
    { filename: FILE, options: opts(), code: component(`<a className="bg-bioaf-600 text-white">Link</a>`) },
    // A file holds exactly its allowance.
    { filename: FILE, options: opts({ "components/Probe.tsx": 1 }), code: component(PRIMARY_STRING) },
  ],
  invalid: [
    {
      name: "string class list",
      filename: FILE,
      options: opts(),
      code: component(PRIMARY_STRING),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "inline JSX handler whose arrow contains a > before the class list",
      filename: FILE,
      options: opts(),
      code: component(`<button onClick={() => save()} className="bg-red-600 text-white">Delete</button>`),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "template literal with a condition inside it",
      filename: FILE,
      options: opts(),
      code: component("<button className={`px-3 ${busy ? \"opacity-50\" : \"\"} bg-bioaf-700 text-white`}>Go</button>"),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "conditional class expression",
      filename: FILE,
      options: opts(),
      code: component(`<button className={busy ? "bg-gray-300 text-gray-500" : "bg-bioaf-600 text-white"}>Run</button>`),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "cn()-style call",
      filename: FILE,
      options: opts(),
      code: component(`<button className={cn("px-4", busy && "hover:bg-bioaf-700", "text-white")}>Run</button>`),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "a file not on the list cannot gain one, whatever other files are allowed",
      filename: FILE,
      options: opts({ "components/Other.tsx": 5 }),
      code: component(PRIMARY_STRING),
      errors: [{ messageId: "overAllowance" }],
    },
    {
      name: "only the buttons beyond the allowance are reported",
      filename: FILE,
      options: opts({ "components/Probe.tsx": 1 }),
      code: component(PRIMARY_STRING, PRIMARY_STRING, PRIMARY_STRING),
      errors: [{ messageId: "overAllowance", line: 5 }, { messageId: "overAllowance", line: 6 }],
    },
    {
      name: "a converted button's allowance must be given up, so it cannot be reused",
      filename: FILE,
      options: opts({ "components/Probe.tsx": 2 }),
      code: component(PRIMARY_STRING),
      errors: [{ messageId: "staleAllowance" }],
    },
    {
      name: "a file with nothing left must leave the list",
      filename: FILE,
      options: opts({ "components/Probe.tsx": 1 }),
      code: component(`<button className="border">Plain</button>`),
      errors: [{ messageId: "staleAllowance" }],
    },
  ],
});

describe("the allowlist", () => {
  const entries = Object.entries(ALLOWLIST);

  test("never rises above the 85 left after the sweep", () => {
    const total = entries.reduce((sum, [, n]) => sum + n, 0);
    expect(total).toBeLessThanOrEqual(85);
  });

  test("names real source files, each with at least one button left", () => {
    for (const [file, n] of entries) {
      expect([file, existsSync(join(FRONTEND, "src", file)), Number.isInteger(n) && n > 0]).toEqual([file, true, true]);
    }
  });
});

/** The rule must run through the real configuration and fail the same command CI runs. */
describe("through the lint command", () => {
  jest.setTimeout(120_000);
  const ESLINT_BIN = join(FRONTEND, "node_modules", "eslint", "bin", "eslint.js");

  function lint(code: string, filename: string) {
    const run = spawnSync(process.execPath, [ESLINT_BIN, "--stdin", "--stdin-filename", filename, "--format", "json"], {
      cwd: FRONTEND,
      input: code,
      encoding: "utf8",
    });
    if (run.status !== 0 && run.status !== 1) throw new Error(`eslint crashed (exit ${run.status}): ${run.stderr}`);
    const [result] = JSON.parse(run.stdout) as { messages: { ruleId: string | null; severity: number }[] }[];
    return { status: run.status, ruleIds: result.messages.map((m) => m.ruleId) };
  }

  test("a new hand-rolled action in a component fails lint", () => {
    const { status, ruleIds } = lint(component(PRIMARY_STRING), "src/components/LintProbe.tsx");
    expect(ruleIds).toContain("bioaf/hand-rolled-action-button");
    expect(status).toBe(1);
  });

  test.each([
    ["Button itself", "src/components/ui/Button.tsx"],
    ["a colocated test", "src/components/LintProbe.test.tsx"],
    ["a test directory", "src/__tests__/LintProbe.tsx"],
  ])("%s may paint a raw button", (_what, filename) => {
    expect(lint(component(PRIMARY_STRING), filename).ruleIds).not.toContain("bioaf/hand-rolled-action-button");
  });
});
