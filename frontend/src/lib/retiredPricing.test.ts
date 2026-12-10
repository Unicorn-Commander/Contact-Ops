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
const thisFilePath = fileURLToPath(import.meta.url);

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

// Each pattern must match the exact retired copy it guards against. If a
// pattern is mangled (a missing escape, an accidental anchor) this unit test
// fails before the scan can give a false green.
const patternExamples: [string, string][] = [
  ["\\$49(\\.00)?\\s*(/\\s*mo|/\\s*month|per month)", "Only $49/mo"],
  ["\\$149\\b", "Upgrade for $149"],
  ["\\$1,?500\\b", "Plans from $1,500"],
  ["\\$25\\s*(/|per)\\s*(seat|user)", "Priced at $25/seat"],
  ["\\bSolo\\s+(plan|tier)\\b", "Pick the Solo plan"],
  ["Unicorn Commander Solo", "Unicorn Commander Solo"],
  ["\\(Solo or Squad\\)", "(Solo or Squad)"],
  ["Professional\\s*\\(\\$", "Professional ($49)"],
  ["Starter\\s*\\(\\$", "Starter ($19/mo)"]
];

describe("retired pricing guard", () => {
  it("every retired-pricing pattern matches its own example", () => {
    const patterns = loadPatterns();
    expect(patterns).toHaveLength(patternExamples.length);
    patternExamples.forEach(([source, example], index) => {
      expect(source, `pattern ${index + 1} drifted from the example table`).toBe(patterns[index].source);
      expect(new RegExp(source).test(example), `pattern ${index + 1} must match ${JSON.stringify(example)}`).toBe(true);
    });
  });

  it("keeps retired prices and plan names out of customer-facing source", () => {
    const patterns = loadPatterns();
    const files = collectFiles(frontendRoot, skipDirectories).filter(
      (file) => file !== patternFilePath && file !== thisFilePath
    );
    console.log(`retired-pricing guard: scanned ${files.length} files under frontend/`);
    expect(files.length, "scan must cover the real app tree, not an empty glob").toBeGreaterThan(50);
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
      .filter((file) => file !== patternFilePath && file !== thisFilePath);
    console.log(`retired-pricing guard: scanned ${files.length} files in built bundle(s)`);
    const hits = findHits(files, patterns);
    expect(hits, `retired pricing text found in built bundle (${hits.length} hit(s)):\n${hits.join("\n")}`).toEqual([]);
  });
});
