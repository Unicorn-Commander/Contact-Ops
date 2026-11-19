/**
 * The welcome page's one plans link (public/welcome/index.html, the anchor with
 * `data-suite-plans`). Contact-Ops has no tiers of its own: plans belong to the
 * Unicorn Commander suite. The static page ships pointing at the suite home;
 * a build that sets VITE_SUITE_PLANS_URL points it at the suite plans page
 * (vite.config.ts rewrites dist/welcome/index.html after the build).
 */
export const SUITE_HOME_URL = "https://unicorncommander.ai";

const PLANS_ANCHOR = /<a\b[^>]*\bdata-suite-plans\b[^>]*>/g;

function assertPlainHttps(url: string): void {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error("VITE_SUITE_PLANS_URL must be an absolute https URL");
  }
  if (parsed.protocol !== "https:" || /["'<>\s]/.test(url) || parsed.username || parsed.password) {
    throw new Error("VITE_SUITE_PLANS_URL must be a plain https URL");
  }
}

/** Point the plans link at `plansUrl`; unchanged when no URL is configured. */
export function applySuitePlansUrl(html: string, plansUrl: string | undefined): string {
  if (!plansUrl) return html;
  assertPlainHttps(plansUrl);
  const anchors = html.match(PLANS_ANCHOR) ?? [];
  if (anchors.length !== 1) {
    throw new Error(`welcome page must have exactly one plans link, found ${anchors.length}`);
  }
  return html.replace(PLANS_ANCHOR, (tag) => tag.replace(/\bhref="[^"]*"/, `href="${plansUrl}"`));
}
