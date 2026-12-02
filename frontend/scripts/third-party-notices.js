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

const NOTICE_FILE = /^(licen[cs]es?|copying|notice)([.\-_].*)?$/i;
// Source files named after licenses (license.js, notice.d.ts) are code, not notices.
const CODE_FILE = /\.(c?js|mjs|tsx?|jsx|json|map|node|wasm|html?|css)$/i;

function packageName(installPath, entry) {
  if (entry.name) return entry.name;
  const marker = "node_modules/";
  return installPath.slice(installPath.lastIndexOf(marker) + marker.length);
}

// Every notice file in the package, including those it vendors in subdirectories (next/dist/compiled/*), labeled by
// path within the package. Nested node_modules are separate lockfile entries, and symbolic links are never followed.
function noticeTexts(pkgDir) {
  const found = [];
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory() && entry.name !== "node_modules") walk(full);
      else if (entry.isFile() && NOTICE_FILE.test(entry.name) && !CODE_FILE.test(entry.name)) found.push(full);
    }
  };
  walk(pkgDir);
  return found
    .map((full) => ({ name: path.relative(pkgDir, full).split(path.sep).join("/"), full }))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))
    .map(({ name, full }) => ({ name, text: fs.readFileSync(full, "utf8").trimEnd() }));
}

// The package's real directory, or null unless it is a real directory under the app's real node_modules. Checked on
// the filesystem destination, so neither a "../" lockfile path nor a symlinked package can lead outside.
function installDir(modulesReal, root, installPath) {
  let real;
  try {
    real = fs.realpathSync(path.resolve(root, installPath));
  } catch {
    return null;
  }
  return real.startsWith(modulesReal + path.sep) && fs.statSync(real).isDirectory() ? real : null;
}

function buildNotices(appDir) {
  const root = path.resolve(appDir);
  let modulesReal = null;
  try {
    modulesReal = fs.realpathSync(path.join(root, "node_modules"));
  } catch {
    // Nothing installed: every package is skipped below.
  }
  const lock = JSON.parse(fs.readFileSync(path.join(root, "package-lock.json"), "utf8"));
  const packages = Object.entries(lock.packages || {})
    .filter(([installPath, entry]) => installPath && !entry.dev && !entry.devOptional && !entry.link)
    .map(([installPath, entry]) => ({ installPath, entry, dir: modulesReal && installDir(modulesReal, root, installPath) }))
    .filter(({ dir }) => dir)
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
