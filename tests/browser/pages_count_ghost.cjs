// The Pages tab's count line holds its place while it loads (SPEC UI-48): its placeholder is one line of text tall,
// so the search box under it stays where it first drew when the count arrives.
//
// At 1434 px light, 390 px light and 1434 px dark, on a synthetic database through serve_preview.py: opens the Pages
// tab with the list of pages held 0.6 s, as over a real network, and records the search box's place on every frame.
// Checks that the count's placeholder drew first and that the search box moved by at most 1 px once the count drew.
// A count with a "shared" button is taller than one line and still moves the box (6 px wide, 14 px on a phone).
//
// Starts serve_preview.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check
// and exits 1 when one failed. Saves a screenshot of each width in its work folder.
//
// Usage, from the checkout: node tests/browser/pages_count_ghost.cjs
"use strict";

const path = require("node:path");
const { startPreview } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The search box's top on each frame it changed, and whether the count's placeholder showed then.
const WATCH = `(() => {
  window.findTops = [];
  const note = () => {
    const find = document.getElementById("pages-find");
    if (find) {
      const look = { top: Math.round(find.getBoundingClientRect().top), ghost: Boolean(document.querySelector("#pages-count [data-ghost]")) };
      const last = window.findTops[window.findTops.length - 1];
      if (!last || last.top !== look.top || last.ghost !== look.ghost) window.findTops.push(look);
    }
    requestAnimationFrame(note);
  };
  requestAnimationFrame(note);
})();`;

async function main() {
  const { work, info } = await startPreview("cockpit-pages-count-ghost-");
  const browser = await chromium.launch({ executablePath: CHROMIUM });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    for (const [width, height, scheme] of [[1434, 911, "light"], [390, 844, "light"], [1434, 911, "dark"]]) {
      const label = `${width} px ${scheme}`;
      const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme,
        extraHTTPHeaders: { Cookie: `${info.name}=${info.value}` } });
      await context.addInitScript(WATCH);
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.route(/\/api\/pages(\?|$)/, async (route) => { await sleep(600); await route.continue(); });
      await page.goto(`${info.origin}/pages`);
      await page.waitForFunction(() => !document.querySelector("#pages-count [data-ghost]"), null, { timeout: 30e3 });
      await sleep(300);
      const tops = await page.evaluate(() => window.findTops);
      await page.screenshot({ path: path.join(work, `pages-${width}-${scheme}.png`) });
      const moved = Math.max(...tops.map((look) => look.top)) - Math.min(...tops.map((look) => look.top));
      check(`${label}: the count's placeholder drew first`, tops.length > 0 && tops[0].ghost, JSON.stringify(tops));
      check(`${label}: the search box stays within 1 px as the count arrives`, moved <= 1, JSON.stringify(tops));
      check(`${label}: no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }
  } finally {
    await browser.close();
  }
  const failed = results.filter((result) => !result.ok).length;
  console.error(`${results.length - failed}/${results.length} checks passed`);
  process.exit(failed ? 1 : 0);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
