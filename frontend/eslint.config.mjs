import { dirname, join } from "path";
import { fileURLToPath } from "url";
import nextCoreWebVitals from "eslint-config-next/core-web-vitals";
import bioaf from "./eslint-rules/index.cjs";
import handRolledActionAllowance from "./eslint-rules/hand-rolled-action-button.allowlist.json" with { type: "json" };

const SRC = join(dirname(fileURLToPath(import.meta.url)), "src");

// eslint-plugin-react-hooks 7 recommends the React Compiler rules as errors. Adopting them is separate work from the
// Next.js 16 migration, so only the two hook rules in force before it stay on: rules-of-hooks (error) and
// exhaustive-deps (warn). tests/consistency/lintRules.test.ts holds this.
const REACT_COMPILER_RULES = [
  "static-components",
  "use-memo",
  "preserve-manual-memoization",
  "incompatible-library",
  "immutability",
  "globals",
  "refs",
  "set-state-in-effect",
  "error-boundaries",
  "purity",
  "set-state-in-render",
  "unsupported-syntax",
  "config",
  "gating",
];

/** @type {import("eslint").Linter.Config[]} */
const config = [
  {
    ignores: [".next/**", "out/**", "build/**", "coverage/**", "next-env.d.ts", "contracts/internal-api.ts"],
  },
  ...nextCoreWebVitals,
  {
    // ESLint 9+ reports unused disable directives by default; ESLint 8 (before this migration) did not.
    linterOptions: { reportUnusedDisableDirectives: "off" },
    rules: {
      "@next/next/no-img-element": "off",
      ...Object.fromEntries(REACT_COMPILER_RULES.map((rule) => [`react-hooks/${rule}`, "off"])),
    },
  },
  {
    // Primary and danger actions use components/ui/Button. The raw ones left from the sweep are held per file
    // to exactly the count in the allowlist: tests/consistency/handRolledActionButtonRule.test.ts.
    files: ["src/**/*.tsx"],
    ignores: ["src/**/__tests__/**", "src/**/*.test.tsx", "src/components/ui/Button.tsx"],
    plugins: { bioaf },
    rules: {
      "bioaf/hand-rolled-action-button": ["error", { root: SRC, allowance: handRolledActionAllowance }],
    },
  },
];

export default config;
