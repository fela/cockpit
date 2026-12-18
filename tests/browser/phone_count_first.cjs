// On a phone, the count beside the bar's "Your items" shows its number from its first drawing or stays hidden until it
// has one (SPEC UI-91, UI-48): the bar is built before the page's first drawing of the board, and an empty count would
// show as a bare pill until then.
//
// At 390 px light and dark, on a synthetic database through serve_preview.py: opens the page with Cockpit's state held
// 1 s, as over a slow network, then reloads with the board in the saved copy and the state held again. Records the
// count on every frame of each load. Checks that no frame shows the count without a number, and that the count shows
// the number of steps in the queue once the state arrives.
//
// Starts serve_preview.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check
// and exits 1 when one failed. Saves a screenshot of each load in its work folder.
//
// Usage, from the checkout: node tests/browser/phone_count_first.cjs
"use strict";

const path = require("node:path");
const { startPreview } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Each new look of the count through the load: whether it is drawn, and its text.
const WATCH = `(() => {
  window.countLooks = [];
  const note = () => {
    const count = document.querySelector(".phone-count");
    if (count) {
      const box = count.getBoundingClientRect();
      const look = { drawn: box.width > 0 && box.height > 0, text: count.textContent };
      const last = window.countLooks[window.countLooks.length - 1];
      if (!last || last.drawn !== look.drawn || last.text !== look.text) window.countLooks.push(look);
    }
    requestAnimationFrame(note);
  };
  requestAnimationFrame(note);
})();`;

async function main() {
  const { work, info } = await startPreview("cockpit-phone-count-");
  const browser = await chromium.launch({ executablePath: CHROMIUM });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    for (const scheme of ["light", "dark"]) {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 }, colorScheme: scheme, hasTouch: true,
        isMobile: true, extraHTTPHeaders: { Cookie: `${info.name}=${info.value}` } });
      await context.addInitScript(WATCH);
      const page = await context.newPage();
      page.setDefaultTimeout(30e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.route(/\/api\/state(\?|$)/, async (route) => { await sleep(1000); await route.continue(); });
      for (const load of ["first visit", "reload"]) {
        const label = `390 px ${scheme}, ${load}`;
        if (load === "first visit") await page.goto(`${info.origin}/`);
        else {
          await page.evaluate(async () => {
            const before = (await window.CockpitOffline.peek("/api/state"))?.savedAt;
            saveBoard();
            while ((await window.CockpitOffline.peek("/api/state"))?.savedAt === before) await new Promise((done) => setTimeout(done, 100));
          });
          await page.reload();
        }
        await page.waitForFunction(() => typeof ui !== "undefined" && ui.state && !ui.savedState);
        await sleep(500);
        const looks = await page.evaluate(() => window.countLooks);
        const queued = await page.evaluate(() => drawn(ui.state).queue.length);
        await page.screenshot({ path: path.join(work, `${scheme}-${load.replace(" ", "-")}.png`) });
        check(`${label}: no frame shows the count without a number`, looks.every((look) => !look.drawn || /^\d+$/.test(look.text)),
          JSON.stringify(looks));
        check(`${label}: the count shows the ${queued} steps in the queue`, queued > 0 && looks.at(-1).drawn && looks.at(-1).text === String(queued),
          JSON.stringify(looks));
        check(`${label}: no page errors`, errors.length === 0, errors.join("; "));
      }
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
