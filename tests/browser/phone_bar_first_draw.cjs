// On a phone, the bar at the top of the item screen shows the count beside "Your items" and the Back and Forward keys
// from the moment it is built, also when the board was drawn before it (SPEC UI-48). A late app.js draws the saved
// board while it runs, before its load event builds the bar, and the next drawing may come much later.
//
// At 390 px light and dark, on a synthetic database through serve_preview.py: opens the page and saves the board, then
// reloads with app.js held 1 s and Cockpit's state held 3 s, so the saved copy is the only drawing before the bar. The
// offline worker is blocked, so it cannot answer app.js from its copy past the hold.
// Records, as soon as the bar is built, how many drawings came before it, the count and the keys in the bar. Checks
// that the board was drawn before the bar was built, that the count shows the number of steps in the queue, and that
// Back and Forward stand in the bar.
//
// Starts serve_preview.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check
// and exits 1 when one failed. Saves a screenshot of each width in its work folder.
//
// Usage, from the checkout: node tests/browser/phone_bar_first_draw.cjs
"use strict";

const path = require("node:path");
const { startPreview } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The bar as buildPhoneBar leaves it: the observer runs right after the task that filled the bar, before any other.
const WATCH = `(() => {
  window.drawings = 0;
  window.barLook = null;
  document.addEventListener("cockpit:redraw", () => { window.drawings++; });
  new MutationObserver((changes, observer) => {
    const count = document.querySelector(".phone-bar .phone-count");
    if (!count) return;
    observer.disconnect();
    window.barLook = { drawings: window.drawings, hidden: count.hidden, text: count.textContent,
      queued: ui.state ? drawn(ui.state).queue.length : null,
      keys: [...document.querySelectorAll(".phone-bar > .destination-navigation button")].map((key) => key.getAttribute("aria-label")) };
  }).observe(document, { childList: true, subtree: true });
})();`;

async function main() {
  const { work, info } = await startPreview("cockpit-phone-bar-first-");
  const browser = await chromium.launch({ executablePath: CHROMIUM });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    for (const scheme of ["light", "dark"]) {
      const label = `390 px ${scheme}`;
      const context = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: scheme, hasTouch: true,
        isMobile: true, extraHTTPHeaders: { Cookie: `${info.name}=${info.value}` }, serviceWorkers: "block" });
      await context.addInitScript(WATCH);
      const page = await context.newPage();
      page.setDefaultTimeout(30e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.waitForFunction(() => typeof ui !== "undefined" && ui.state && !ui.savedState);
      await page.evaluate(async () => {
        const before = (await window.CockpitOffline.peek("/api/state"))?.savedAt;
        saveBoard();
        while ((await window.CockpitOffline.peek("/api/state"))?.savedAt === before) await new Promise((done) => setTimeout(done, 100));
      });
      await page.route(/\/static\/app\.js(\?|$)/, async (route) => { await sleep(1000); await route.continue(); });
      await page.route(/\/api\/state(\?|$)/, async (route) => { await sleep(3000); await route.continue(); });
      await page.reload();
      await page.waitForFunction(() => window.barLook);
      const look = await page.evaluate(() => window.barLook);
      await page.screenshot({ path: path.join(work, `${scheme}.png`) });
      check(`${label}: the saved board was drawn before the bar was built`, look.drawings > 0, JSON.stringify(look));
      check(`${label}: the count shows the number of steps in the queue once the bar is built`,
        look.queued > 0 && !look.hidden && look.text === String(look.queued), JSON.stringify(look));
      check(`${label}: Back and Forward stand in the bar once it is built`, JSON.stringify(look.keys) === '["Back","Forward"]',
        JSON.stringify(look));
      // Waits for the held state, so no request is left on its way when the page closes.
      await page.waitForFunction(() => ui.state && !ui.savedState);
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
