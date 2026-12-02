import nextCoreWebVitals from "eslint-config-next/core-web-vitals";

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
];

export default config;
