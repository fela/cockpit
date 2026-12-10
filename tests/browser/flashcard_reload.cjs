// A flashcard on Next up stays through a reload, from the page's first drawing (SPEC FLASH-8, UI-91). README.md says
// what this checks.
//
// Starts serve_flashcards.py and shows the most overdue card in Next up at 1434 px. Reloads the page with its saved copy
// drawn before the page finished loading: Cockpit's state comes 2 s late and one script after app.js 1 s late. Records
// every step and card Next up shows through the load. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcard_reload.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function fixtureUp(work, server, log) {
  const runtime = path.join(work, "runtime.json");
  for (let at = 0; !fs.existsSync(runtime); at++) {
    if (at > 600 || server.exitCode !== null) throw new Error(`Fixture failed: ${log()}`);
    await delay(100);
  }
  const info = JSON.parse(fs.readFileSync(runtime, "utf8"));
  for (let at = 0; ; at++) {
    try { if ((await fetch(info.origin + "/healthz")).ok) return info; } catch {}
    if (at > 50) throw new Error(`Fixture did not listen: ${log()}`);
    await delay(100);
  }
}

// Every card or step Next up shows from the page's start, in order, and whether the saved copy drew it before the page
// finished loading.
const WATCH = `(() => {
  window.nextShown = [];
  let loaded = false;
  document.addEventListener("DOMContentLoaded", () => { loaded = true; });
  const note = () => {
    const next = document.getElementById("next");
    const shown = next?.querySelector(".fc[data-card], [data-step]");
    if (!shown) return;
    const what = shown.dataset.card ? "card " + shown.dataset.card : "step " + shown.dataset.step;
    const last = window.nextShown[window.nextShown.length - 1];
    if (!last || last.what !== what) window.nextShown.push({ what, saved: typeof ui !== "undefined" && Boolean(ui.savedState), loaded });
  };
  new MutationObserver(note).observe(document, { childList: true, subtree: true });
})();`;

async function main() {
  const work = workFolder("cockpit-flashcard-reload-");
  const server = spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(__dirname, "serve_flashcards.py"), work], {
    cwd: ROOT, stdio: ["ignore", "pipe", "pipe"],
  });
  let serverLog = "";
  server.stdout.on("data", (data) => { serverLog += data; });
  server.stderr.on("data", (data) => { serverLog += data; });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  let browser = null;
  try {
    const { origin, cookie } = await fixtureUp(work, server, () => serverLog);
    browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1434, height: 911 },
      timezoneId: "America/Los_Angeles" });
    await context.addInitScript(WATCH);
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const card = page.locator('#next .fc[data-card="calendar-years"]');
    await page.goto(origin + "/");
    await card.waitFor({ timeout: 15e3 });
    check("the most overdue card shows in Next up", await card.isVisible(), await page.locator("#next").innerText());

    await page.route("**/api/state*", async (route) => { await delay(2000); await route.continue(); });
    await page.route("**/static/flashes.js*", async (route) => { await delay(1000); await route.continue(); });
    await page.evaluate(() => reloadKeepingPlace());
    await page.waitForFunction(() => typeof ui !== "undefined" && ui.state && !ui.savedState, null, { timeout: 15e3 });
    await page.waitForTimeout(500);
    const shown = await page.evaluate(() => window.nextShown);
    check("the saved copy drew Next up before the page finished loading",
      shown.length > 0 && shown[0].saved && !shown[0].loaded, JSON.stringify(shown));
    check("Next up shows the card from its first drawing on, and no step before it",
      shown.length === 1 && shown[0].what === "card calendar-years", JSON.stringify(shown));
    check("no page errors", errors.length === 0, errors.join("; "));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
