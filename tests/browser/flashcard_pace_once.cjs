// Fewer or More on a flashcard redraws the card once, at the press (SPEC FLASH-8). README.md says what this checks.
//
// Starts serve_flashcards.py at 1434 x 911 with the most overdue card in Next up, and waits for the due count to settle.
// Clicks More under it, leaves the pointer there and counts every time Next up draws the card again over the next 9
// seconds, past the poll that confirms the saved pace. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcard_pace_once.cjs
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

// Each new pace row drawn into Next up from now on, with the ms since the count started and the words it shows.
const COUNT = `(() => {
  const started = performance.now();
  window.paceRows = [];
  new MutationObserver((changes) => {
    for (const change of changes) for (const node of change.addedNodes) {
      if (node.nodeType !== 1) continue;
      const row = node.matches(".fc-settings") ? node : node.querySelector(".fc-settings");
      if (row) window.paceRows.push({ at: Math.round(performance.now() - started), words: row.firstChild.textContent });
    }
  }).observe(document.getElementById("next"), { childList: true, subtree: true });
})()`;

async function main() {
  const work = workFolder("cockpit-flashcard-pace-once-");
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
      timezoneId: "Europe/Amsterdam" });
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(origin + "/");
    const card = page.locator('#next .fc[data-card="calendar-years"]');
    await card.waitFor({ timeout: 15e3 });
    // The fixture's confirmed card counts as due once the page has seeded it, a poll after the first.
    await card.locator(".fc-meta").getByText("3 due", { exact: true }).waitFor({ timeout: 15e3 });
    await page.waitForTimeout(500);
    const before = await card.locator(".fc-settings > span").first().textContent();

    await page.evaluate(COUNT);
    await card.locator(".fc-settings button", { hasText: "More" }).click();
    await page.waitForTimeout(9000);
    const rows = await page.evaluate(() => window.paceRows);
    const after = await page.locator("#next .fc-settings > span").first().textContent();
    check("More changes the pace shown", after !== before, `${before} -> ${after}`);
    check("Next up draws the card once for the press and not again when the poll confirms the pace", rows.length === 1,
      `redraws ${JSON.stringify(rows)}`);
    await page.screenshot({ path: path.join(work, "flashcard-pace-once.png") });
    console.error(`  screenshot: ${path.join(work, "flashcard-pace-once.png")}`);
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
