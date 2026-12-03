/**
 * @jest-environment node
 */
// scripts/third-party-notices.js: the frontend image's third-party notices, built from what npm ci installed.
import { execFileSync } from "child_process";
import fs from "fs";
import os from "os";
import path from "path";

// eslint-disable-next-line @typescript-eslint/no-require-imports
const { buildNotices } = require("../../scripts/third-party-notices.js");

const SCRIPT = path.resolve(__dirname, "../../scripts/third-party-notices.js");

type Pkg = { version: string; license?: string; dev?: boolean; devOptional?: boolean; optional?: boolean; name?: string };

function makeApp(packages: Record<string, Pkg>, files: Record<string, string>): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "notices-"));
  const lock = { name: "app", lockfileVersion: 3, packages: { "": { name: "app" }, ...packages } };
  fs.writeFileSync(path.join(dir, "package-lock.json"), JSON.stringify(lock));
  for (const [rel, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
    fs.writeFileSync(path.join(dir, rel), text);
  }
  return dir;
}

describe("third-party notices", () => {
  it("lists each installed production package with its version, declared license and license text", () => {
    const dir = makeApp(
      { "node_modules/react": { version: "19.0.0", license: "MIT" } },
      {
        "node_modules/react/package.json": "{}",
        "node_modules/react/LICENSE": "MIT License\n\nCopyright (c) Meta Platforms, Inc.",
      },
    );
    const out = buildNotices(dir);
    expect(out).toContain("react 19.0.0");
    expect(out).toContain("License: MIT");
    expect(out).toContain("Copyright (c) Meta Platforms, Inc.");
  });

  it("leaves out development-only packages", () => {
    const dir = makeApp(
      {
        "node_modules/jest": { version: "30.0.0", license: "MIT", dev: true },
        "node_modules/fsevents": { version: "2.3.3", license: "MIT", devOptional: true },
      },
      {
        "node_modules/jest/package.json": "{}",
        "node_modules/jest/LICENSE": "jest license",
        "node_modules/fsevents/package.json": "{}",
      },
    );
    const out = buildNotices(dir);
    expect(out).not.toContain("jest");
    expect(out).not.toContain("fsevents");
  });

  it("skips optional packages npm did not install on this platform", () => {
    const dir = makeApp(
      { "node_modules/@img/sharp-win32-x64": { version: "0.35.5", license: "Apache-2.0", optional: true } },
      {},
    );
    expect(buildNotices(dir)).not.toContain("sharp-win32-x64");
  });

  it("includes NOTICE files, which Apache-2.0 requires to be passed on", () => {
    const dir = makeApp(
      { "node_modules/lib": { version: "1.0.0", license: "Apache-2.0" } },
      {
        "node_modules/lib/package.json": "{}",
        "node_modules/lib/LICENSE.txt": "Apache License text",
        "node_modules/lib/NOTICE": "Lib notice: includes software from Example Corp.",
      },
    );
    const out = buildNotices(dir);
    expect(out).toContain("Apache License text");
    expect(out).toContain("Lib notice: includes software from Example Corp.");
  });

  it("names a package without a license file and keeps its declared license", () => {
    const dir = makeApp(
      { "node_modules/tiny": { version: "0.1.0", license: "ISC" } },
      { "node_modules/tiny/package.json": "{}" },
    );
    const out = buildNotices(dir);
    expect(out).toContain("tiny 0.1.0");
    expect(out).toContain("License: ISC");
    expect(out).toContain("No license file in the package.");
  });

  it("names nested and scoped packages by package name, not install path", () => {
    const dir = makeApp(
      {
        "node_modules/next/node_modules/postcss": { version: "8.4.31", license: "MIT" },
        "node_modules/@swc/helpers": { version: "0.5.15", license: "Apache-2.0" },
      },
      {
        "node_modules/next/node_modules/postcss/package.json": "{}",
        "node_modules/@swc/helpers/package.json": "{}",
      },
    );
    const out = buildNotices(dir);
    expect(out).toContain("postcss 8.4.31");
    expect(out).toContain("@swc/helpers 0.5.15");
    expect(out).not.toContain("node_modules/");
  });

  it("is the same output for the same install, ordered by package name", () => {
    const dir = makeApp(
      {
        "node_modules/zeta": { version: "1.0.0", license: "MIT" },
        "node_modules/alpha": { version: "2.0.0", license: "MIT" },
      },
      { "node_modules/zeta/package.json": "{}", "node_modules/alpha/package.json": "{}" },
    );
    const out = buildNotices(dir);
    expect(out).toBe(buildNotices(dir));
    expect(out.indexOf("alpha 2.0.0")).toBeLessThan(out.indexOf("zeta 1.0.0"));
  });

  it("never reads outside the app directory, whatever the lockfile says", () => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "outside-"));
    fs.writeFileSync(path.join(outside, "LICENSE"), "secret outside text");
    const rel = path.relative(os.tmpdir(), outside);
    const dir = makeApp({ [`node_modules/../../${rel}`]: { version: "1.0.0", license: "MIT", name: "escape" } }, {});
    expect(buildNotices(dir)).not.toContain("secret outside text");
  });

  it("includes notices a package vendors in its subdirectories, labeled by path", () => {
    const dir = makeApp(
      { "node_modules/next": { version: "16.0.0", license: "MIT" } },
      {
        "node_modules/next/package.json": "{}",
        "node_modules/next/license.md": "next license",
        "node_modules/next/dist/compiled/send/LICENSE": "send license text",
        "node_modules/next/dist/compiled/@hapi/accept/LICENSE": "accept license text",
        "node_modules/next/dist/compiled/compression/index.js": "module.exports = {}",
      },
    );
    const out = buildNotices(dir);
    expect(out).toContain("--- dist/compiled/send/LICENSE ---\nsend license text");
    expect(out).toContain("--- dist/compiled/@hapi/accept/LICENSE ---\naccept license text");
    expect(out).toContain("next license");
  });

  it("leaves nested node_modules to their own entries and skips code files named like licenses", () => {
    const dir = makeApp(
      {
        "node_modules/next": { version: "16.0.0", license: "MIT" },
        "node_modules/next/node_modules/postcss": { version: "8.4.31", license: "MIT" },
      },
      {
        "node_modules/next/package.json": "{}",
        "node_modules/next/dist/license.js": "export const notALicense = 1;",
        "node_modules/next/node_modules/postcss/package.json": "{}",
        "node_modules/next/node_modules/postcss/LICENSE": "postcss license text",
      },
    );
    const out = buildNotices(dir);
    expect(out.split("postcss license text").length - 1).toBe(1);
    expect(out).not.toContain("notALicense");
  });

  it("does not follow a symlinked package directory out of the app", () => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "outside-"));
    fs.writeFileSync(path.join(outside, "LICENSE"), "secret outside text");
    const dir = makeApp({ "node_modules/evil": { version: "1.0.0", license: "MIT" } }, {});
    fs.mkdirSync(path.join(dir, "node_modules"), { recursive: true });
    fs.symlinkSync(outside, path.join(dir, "node_modules", "evil"));
    expect(buildNotices(dir)).not.toContain("secret outside text");
  });

  it("does not follow symlinked files or directories inside a package", () => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "outside-"));
    fs.writeFileSync(path.join(outside, "LICENSE"), "secret outside text");
    const dir = makeApp(
      { "node_modules/pkg": { version: "1.0.0", license: "MIT" } },
      { "node_modules/pkg/package.json": "{}" },
    );
    fs.symlinkSync(path.join(outside, "LICENSE"), path.join(dir, "node_modules/pkg/LICENSE"));
    fs.symlinkSync(outside, path.join(dir, "node_modules/pkg/vendored"));
    expect(buildNotices(dir)).not.toContain("secret outside text");
  });

  it("writes the notices file from the command line", () => {
    const dir = makeApp({ "node_modules/a": { version: "1.0.0", license: "MIT" } }, { "node_modules/a/package.json": "{}" });
    const outFile = path.join(dir, "THIRD_PARTY_NOTICES.txt");
    execFileSync(process.execPath, [SCRIPT, dir, outFile]);
    expect(fs.readFileSync(outFile, "utf8")).toContain("a 1.0.0");
  });

  it("fails instead of writing an empty file when there is no package-lock.json", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "notices-"));
    const outFile = path.join(dir, "THIRD_PARTY_NOTICES.txt");
    expect(() => execFileSync(process.execPath, [SCRIPT, dir, outFile], { stdio: "pipe" })).toThrow();
    expect(fs.existsSync(outFile)).toBe(false);
  });
});
