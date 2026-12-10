import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// CO-RETIRED-PRICE-1 guard (KIT-244-1 item 1): fails when a retired price or
// retired plan name reappears in customer-facing text, so a dead plan cannot
// ship again unnoticed. Patterns live in retired-pricing.json next to this
// file; bare live product words (Squad, Starter, Team, Professional) are
// deliberately absent from that list.

type RetiredPattern = { pattern: string; why: string };
type CompiledPattern = { re: RegExp; source: string; why: string };

const testDir = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(testDir, "..", "..");
const patternFilePath = path.join(testDir, "retired-pricing.json");

const scanExtensions = new Set([
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".mjs",
  ".vue",
  ".json",
  ".html",
  ".md",
  ".jinja",
  ".j2",
  ".txt"
]);

// Build outputs are scanned separately below when they exist at test time.
// Test trees hold fixture text, not customer-facing copy.
const skipDirectories = new Set([
  "node_modules",
  "dist",
  "build",
  ".next",
  "coverage",
  "test",
  "tests",
  "__tests__",
  "e2e"
]);

function collectFiles(dir: string, skip: Set<string>, acc: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (!skip.has(entry.name)) {
        collectFiles(full, skip, acc);
      }
    } else if (scanExtensions.has(path.extname(entry.name).toLowerCase())) {
      acc.push(full);
    }
  }
  return acc;
}

function loadPatterns(): CompiledPattern[] {
  const raw: RetiredPattern[] = JSON.parse(fs.readFileSync(patternFilePath, "utf8"));
  if (!Array.isArray(raw) || raw.length === 0) {
    throw new Error(`${patternFilePath} must hold a non-empty list of {pattern, why} entries`);
  }
  return raw.map(({ pattern, why }) => ({ re: new RegExp(pattern), source: pattern, why }));
}

function findHits(files: string[], patterns: CompiledPattern[]): string[] {
  const hits: string[] = [];
  for (const file of files) {
    const lines = fs.readFileSync(file, "utf8").split(/\r?\n/);
    lines.forEach((line, index) => {
      for (const { re, source, why } of patterns) {
        const match = re.exec(line);
        if (match) {
          const rel = path.relative(frontendRoot, file);
          hits.push(`${rel}:${index + 1}: ${JSON.stringify(match[0])} matches /${source}/ (${why})`);
        }
      }
    });
  }
  return hits;
}

describe("retired pricing guard", () => {
  it("keeps retired prices and plan names out of customer-facing source", () => {
    const patterns = loadPatterns();
    const files = collectFiles(frontendRoot, skipDirectories).filter((file) => file !== patternFilePath);
    console.log(`retired-pricing guard: scanned ${files.length} files under frontend/`);
    const hits = findHits(files, patterns);
    expect(hits, `retired pricing text found in source (${hits.length} hit(s)):\n${hits.join("\n")}`).toEqual([]);
  });

  it("keeps retired prices and plan names out of a built bundle when one exists", () => {
    const patterns = loadPatterns();
    const bundleDirs = ["dist", "build"]
      .map((name) => path.join(frontendRoot, name))
      .filter((dir) => fs.existsSync(dir));
    if (bundleDirs.length === 0) {
      console.log("retired-pricing guard: no dist/ or build/ directory at test time; skipping bundle scan");
      return;
    }
    const files = bundleDirs
      .flatMap((dir) => collectFiles(dir, new Set(["node_modules"])))
      .filter((file) => file !== patternFilePath);
    console.log(`retired-pricing guard: scanned ${files.length} files in built bundle(s)`);
    const hits = findHits(files, patterns);
    expect(hits, `retired pricing text found in built bundle (${hits.length} hit(s)):\n${hits.join("\n")}`).toEqual([]);
  });
});