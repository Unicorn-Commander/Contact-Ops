import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import { SUITE_HOME_URL, applySuitePlansUrl } from "@/lib/suitePlansLink";

const welcome = readFileSync(path.resolve(__dirname, "../../public/welcome/index.html"), "utf8");
const visibleText = welcome
  .replace(/<style[\s\S]*?<\/style>/g, " ")
  .replace(/<script[\s\S]*?<\/script>/g, " ")
  .replace(/<[^>]+>/g, " ");

function plansLinks(html: string): string[] {
  return [...html.matchAll(/<a\b[^>]*\bdata-suite-plans\b[^>]*>/g)].map((m) => m[0]);
}

function href(tag: string): string | undefined {
  return /\bhref="([^"]*)"/.exec(tag)?.[1];
}

describe("welcome page plans", () => {
  it("renders no Contact-Ops tier cards, tier names or prices", () => {
    expect(welcome).not.toMatch(/price-grid|class="price\b|class="tier"/);
    expect(visibleText).not.toMatch(/\bStart Pro\b|\bPro\b|\bEnterprise\b|\bFree\b|Most popular/);
    expect(visibleText).not.toMatch(/[$€£]\s?\d|\/\s?mo\b|per month|per year/i);
  });

  it("has exactly one plans link and it points at the suite", () => {
    const links = plansLinks(welcome);
    expect(links).toHaveLength(1);
    expect(href(links[0]!)).toBe(SUITE_HOME_URL);
  });

  it("points the plans link at the configured suite plans page at build time", () => {
    const out = applySuitePlansUrl(welcome, "https://suite.example.com/plans");
    const links = plansLinks(out);
    expect(links).toHaveLength(1);
    expect(href(links[0]!)).toBe("https://suite.example.com/plans");
    expect(out.replace(links[0]!, "")).toBe(welcome.replace(plansLinks(welcome)[0]!, ""));
  });

  it("keeps the suite link when no plans URL is configured", () => {
    expect(applySuitePlansUrl(welcome, "")).toBe(welcome);
    expect(applySuitePlansUrl(welcome, undefined)).toBe(welcome);
  });

  it("refuses a plans URL that is not plain https", () => {
    expect(() => applySuitePlansUrl(welcome, "javascript:alert(1)")).toThrow();
    expect(() => applySuitePlansUrl(welcome, "http://suite.example.com/plans")).toThrow();
    expect(() => applySuitePlansUrl(welcome, 'https://suite.example.com/"onclick="x')).toThrow();
  });
});
