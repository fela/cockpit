// After a reload, Next up's card draws at its full height from the saved copy's first drawing (SPEC UI-91, UI-48): the
// saved copy keeps Next up's history beside the board, so the card shows its history line at once rather than a
// loading ghost that the history then replaces, moving the card's text. The live history still replaces the saved one.
//
// At 1434 px light, 390 px light and 1434 px dark, on a synthetic database through serve_preview.py: opens the page,
// saves the board once a poll after the history leaves one (as the page's 30-second save does; the save on pagehide
// does not finish before a reload in headless Chromium), then reloads with Cockpit's state held 0.8 s and every history
// read held 1.5 s with its start time changed, so the live history differs from the saved one. Records each drawing of
// Next up through the load. Checks that no drawing shows the ghost, that the card's body never moves, and that the live
// history replaces the saved one.
//
// Starts serve_preview.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check and
// exits 1 when one failed. Saves a screenshot of each width in its work folder.
//
// Usage, from the checkout: node tests/browser/reload_next_history.cjs
"use strict";

const path = require("node:path");
const { startPreview } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const LIVE_START = "2026-01-02T03:04:05Z";

// Each new look of Next up through the load: its step, whether it shows the ghost or the history line, the start time
// that line names, and the top of the card's body.
const WATCH = `(() => {
  window.nextLooks = [];
  const note = () => {
    const card = document.querySelector("#next [data-step]");
    const body = card && card.querySelector(".body");
    if (body) {
      const fold = card.querySelector(".hist-fold-card [data-time]");
      const look = { step: card.dataset.step, ghost: Boolean(card.querySelector(".hist-ghost")), start: fold ? fold.dataset.time : null,
        top: Math.round(body.getBoundingClientRect().top), saved: typeof ui !== "undefined" && Boolean(ui.savedState) };
      const last = window.nextLooks[window.nextLooks.length - 1];
      if (!last || JSON.stringify({ ...last, saved: 0 }) !== JSON.stringify({ ...look, saved: 0 })) window.nextLooks.push(look);
    }
    requestAnimationFrame(note);
  };
  requestAnimationFrame(note);
})();`;

async function main() {
  const { work, info } = await startPreview("cockpit-reload-next-history-");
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
      page.setDefaultTimeout(30e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator("#next .hist-fold-card").waitFor();
      // A poll after the history loaded leaves a board to save, which the test saves as the page's 30-second save does.
      await page.waitForFunction(() => boardToSave !== null, null, { timeout: 30e3, polling: 200 });
      await page.evaluate(async () => {
        const before = (await window.CockpitOffline.peek("/api/state")).savedAt;
        saveBoard();
        while ((await window.CockpitOffline.peek("/api/state")).savedAt === before) await new Promise((done) => setTimeout(done, 100));
      });

      // Cockpit's state comes after the saved copy has drawn, as it does over a real network.
      await page.route(/\/api\/state(\?|$)/, async (route) => { await sleep(800); await route.continue(); });
      await page.route(/\/api\/items\/\d+\/history$/, async (route) => {
        const response = await route.fetch();
        const data = await response.json();
        data.start.at = LIVE_START;
        await sleep(1500);
        await route.fulfill({ response, json: data });
      });
      await page.reload();
      await page.waitForFunction((start) => document.querySelector(`#next .hist-fold-card [data-time="${start}"]`), LIVE_START);
      await sleep(500);
      const looks = await page.evaluate(() => window.nextLooks);
      await page.screenshot({ path: path.join(work, `reload-${width}-${scheme}.png`) });
      check(`${label}: the saved copy drew Next up first`, looks.length > 0 && looks[0].saved, JSON.stringify(looks));
      check(`${label}: no drawing of Next up shows the history ghost`, looks.every((look) => !look.ghost), JSON.stringify(looks));
      check(`${label}: Next up's body stays in place through the load`, new Set(looks.map((look) => look.top)).size === 1,
        JSON.stringify(looks));
      check(`${label}: the live history replaces the saved one`, looks.at(-1).start === LIVE_START && looks[0].start !== LIVE_START,
        JSON.stringify(looks));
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
