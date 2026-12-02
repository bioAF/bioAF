/**
 * Tooling guard: every cross-spawn copy the development tools resolve carries the fix for
 * GHSA-ghv9-86vm-4v8m (command injection when spawning batch files on Windows; fixed in 7.1.0) and
 * still spawns a process the way its consumers call it (frontend/DEPENDENCIES.md, "Overrides").
 *
 * eslint and Jest's execa (jest-changed-files) each resolve their own copy.
 */

import * as fs from "fs";
import * as path from "path";

const ROOT = path.join(__dirname, "..", "..");

function resolveFrom(consumer: string, request: string): string {
  let base = ROOT;
  for (const name of consumer.split(" > ")) {
    base = path.dirname(require.resolve(`${name}/package.json`, { paths: [base] }));
  }
  return require.resolve(request, { paths: [base] });
}

function packageVersion(entry: string, name: string): string {
  let dir = path.dirname(entry);
  while (!fs.existsSync(path.join(dir, "package.json")) || JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8")).name !== name) {
    dir = path.dirname(dir);
  }
  return JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8")).version;
}

const atLeast = (version: string, floor: number[]) => {
  const parts = version.split(".").map(Number);
  for (let i = 0; i < floor.length; i++) {
    if (parts[i] !== floor[i]) return parts[i] > floor[i];
  }
  return true;
};

describe.each(["eslint", "jest > @jest/core > jest-changed-files > execa"])("%s's cross-spawn", (consumer) => {
  const entry = resolveFrom(consumer, "cross-spawn");

  it("is at or above the 7.1.0 fix", () => {
    expect(atLeast(packageVersion(entry, "cross-spawn"), [7, 1, 0])).toBe(true);
  });

  it("spawns a command and returns its output", () => {
    const crossSpawn = require(entry);
    const result = crossSpawn.sync(process.execPath, ["-e", "process.stdout.write('ok')"], { encoding: "utf8" });
    expect(result.status).toBe(0);
    expect(result.stdout).toBe("ok");
  });
});
