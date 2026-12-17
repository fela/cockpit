// When the flashcard scheduler's script did not load, the flashcard part still registers its hooks, though it draws no
// card rows; a card picked from Inbox before a reload stays named in the part's memory and the page's history entry, and
// the page says the scheduler is missing (SPEC FLASH-17, UI-13). README.md says what this checks.
//
// Starts serve_flashcards.py at 1434 px, without the offline worker so every script comes from the network, and picks the lower card row in Inbox, which names the most overdue card in the
// page's history entry. Then fails every request for fsrs.js and reloads the page as Reload does; the page reloads
// itself once more for the missing script. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcard_scheduler_missing.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const CARD = "calendar-years";
const NOTICE = "Couldn't load the flashcard scheduler: its script did not load";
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

// Every notice the page shows from its start, in order.
const WATCH = `(() => {
  window.noticesShown = [];
  const note = () => {
    const toast = document.getElementById("toast");
    if (!toast || toast.hidden) return;
    const text = toast.textContent;
    if (window.noticesShown[window.noticesShown.length - 1] !== text) window.noticesShown.push(text);
  };
  new MutationObserver(note).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden"] });
})();`;

async function main() {
  const work = workFolder("cockpit-flashcard-scheduler-missing-");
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
      timezoneId: "America/Los_Angeles", serviceWorkers: "block" });
    await context.addInitScript(WATCH);
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const card = page.locator(`#next .fc[data-card="${CARD}"]`);
    const lowerRow = page.locator("#sidebar details.queue li[data-card]").nth(1);
    await page.goto(origin + "/");
    await card.waitFor({ timeout: 15e3 });
    await lowerRow.locator(".side-row").click();
    await page.waitForFunction((id) => window.cockpitPart.pickedRow(id) === 1, CARD, { timeout: 5e3 });
    const named = () => page.evaluate(() => history.state?.cockpitNavigation?.route);
    check("picking the lower card row names the card in the page's history entry",
      (await named())?.card === CARD && (await named())?.cardRow === 1, JSON.stringify(await named()));

    let blocked = 0;
    await page.route("**/static/fsrs.js*", (route) => { blocked += 1; return route.abort(); });
    await page.reload();
    // The page reloads itself once for the missing script (errors.js); the second load keeps the page as it is.
    await page.waitForFunction(() => typeof ui !== "undefined" && ui.state && document.readyState === "complete",
      null, { timeout: 15e3 });
    await page.waitForTimeout(1500);
    check("fsrs.js was blocked on both loads", blocked === 2, `${blocked} requests`);
    check("no uncaught error reaches the page", errors.length === 0, errors.join("; "));
    const hooks = await page.evaluate(() => ["nextCard", "inboxCards", "pickCard", "pickedRow", "putBack", "cardComing",
      "snoozedCards", "notice"].filter((name) => typeof window.cockpitPart?.[name] !== "function"));
    check("the flashcard part registers every hook", hooks.length === 0, `missing: ${hooks.join(", ")}`);
    const row = await page.evaluate((id) => window.cockpitPart?.pickedRow?.(id), CARD);
    check("after the reload the flashcard part still holds the named card picked on the lower row (cockpitPart.pickedRow)", row === 1, JSON.stringify(row));
    check("the page's history entry still names the card", (await named())?.card === CARD, JSON.stringify(await named()));
    const notices = await page.evaluate(() => window.noticesShown);
    check("the page says once that the scheduler's script did not load",
      notices.filter((text) => text === NOTICE).length === 1 && await page.locator("#toast").innerText() === NOTICE,
      JSON.stringify(notices));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
