#!/usr/bin/env node
// Third-party notices for the frontend image (docker/Dockerfile.frontend).
//
// The production build compiles dependencies into its chunks and drops their license files, so the image ships this
// file instead. It lists every production package npm ci installed (package-lock.json entries not marked dev or
// devOptional and present on disk), with its version, declared license and the text of its LICENSE, COPYING and NOTICE
// files. That is a superset of what the build can bundle. Standard library only: it runs in the builder stage.
//
// Usage: node scripts/third-party-notices.js <app dir> <output file>

"use strict";

const fs = require("fs");
const path = require("path");

const NOTICE_FILE = /^(licen[cs]e|copying|notice)([.\-_].*)?$/i;

function packageName(installPath, entry) {
  if (entry.name) return entry.name;
  const marker = "node_modules/";
  return installPath.slice(installPath.lastIndexOf(marker) + marker.length);
}

function noticeTexts(dir) {
  return fs
    .readdirSync(dir, { withFileTypes: true })
    .filter((d) => d.isFile() && NOTICE_FILE.test(d.name))
    .map((d) => d.name)
    .sort()
    .map((name) => ({ name, text: fs.readFileSync(path.join(dir, name), "utf8").trimEnd() }));
}

// The package's directory, or null when the lockfile path leaves node_modules under the app directory.
function installDir(root, installPath) {
  const modules = path.join(root, "node_modules") + path.sep;
  const dir = path.resolve(root, installPath);
  return dir.startsWith(modules) ? dir : null;
}

function buildNotices(appDir) {
  const root = path.resolve(appDir);
  const lock = JSON.parse(fs.readFileSync(path.join(root, "package-lock.json"), "utf8"));
  const packages = Object.entries(lock.packages || {})
    .filter(([installPath, entry]) => installPath && !entry.dev && !entry.devOptional && !entry.link)
    .map(([installPath, entry]) => ({ installPath, entry, dir: installDir(root, installPath) }))
    .filter(({ dir }) => dir && fs.existsSync(dir))
    .map(({ installPath, entry, dir }) => ({
      name: packageName(installPath, entry),
      version: entry.version || "unknown",
      license: typeof entry.license === "string" ? entry.license : "not declared",
      files: noticeTexts(dir),
    }))
    .sort((a, b) => (a.name === b.name ? a.version.localeCompare(b.version) : a.name < b.name ? -1 : 1));

  const rule = "=".repeat(80);
  const sections = packages.map((p) => {
    const body = p.files.length
      ? p.files.map((f) => `--- ${f.name} ---\n${f.text}`).join("\n\n")
      : "No license file in the package.";
    return `${rule}\n${p.name} ${p.version}\nLicense: ${p.license}\n\n${body}\n`;
  });
  const header =
    "bioAF frontend: third-party software notices\n\n" +
    "The bioAF web frontend is built from the following third-party packages, each under its own license.\n" +
    "Parts of them are compiled into this image; packages the build does not use may also be listed.\n" +
    `Packages: ${packages.length}\n`;
  return `${header}\n${sections.join("\n")}`;
}

module.exports = { buildNotices };

if (require.main === module) {
  const [appDir, outFile] = process.argv.slice(2);
  if (!appDir || !outFile) {
    console.error("usage: third-party-notices.js <app dir> <output file>");
    process.exit(2);
  }
  let notices;
  try {
    notices = buildNotices(appDir);
  } catch (err) {
    console.error(`third-party-notices: ${err.message}`);
    process.exit(1);
  }
  fs.writeFileSync(outFile, notices);
}
