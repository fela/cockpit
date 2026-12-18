// How many more new cards today (SPEC FLASH-26). README.md says what this checks.
//
// Starts serve_flashcards.py with "more": twelve new Spanish cards and one new card a day, back to back. Prints one line
// per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcards_more.cjs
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

async function until(test, ms) {
  for (const end = Date.now() + ms; Date.now() < end; await delay(100)) if (await test()) return true;
  return false;
}

async function main() {
  const work = workFolder("cockpit-flashcards-more-");
  const server = spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(__dirname, "serve_flashcards.py"), work, "more"], {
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
    const settings = await fetch(origin + "/api/flashcards/settings", { method: "PUT",
      headers: { Cookie: cookie, Origin: origin, "content-type": "application/json" },
      body: JSON.stringify({ shift: 0, back_to_back: true, paused_until: null }) });
    if (!settings.ok) throw new Error(`Back to back: ${await settings.text()}`);
    browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    for (const [width, height, scheme] of [[390, 844, "dark"], [1280, 900, "light"]]) {
      const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width, height },
        colorScheme: scheme, timezoneId: "Europe/Amsterdam" });
      const page = await context.newPage();
      page.setDefaultTimeout(30e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      const board = () => page.evaluate(async () => (await (await fetch("/api/state")).json()).flashcards);
      const next = page.locator("#next");
      const more = next.locator(".fc-more");
      await page.goto(origin + "/");
      if (width === 390) {
        // The day's one new card first; rated, the next new card asks how many more.
        await next.locator('.fc[data-card="es-00"] .fc-newtag').waitFor({ timeout: 15e3 });
        await page.keyboard.press(" ");
        await page.keyboard.press("3");
      }
      await more.waitFor({ timeout: 15e3 });
      check(`${width} px: once the day's new card is done, the next asks how many more`,
        (await more.innerText()).replace(/\s+/g, " ").trim() === "Today's 1 new card is done 11 more wait. Take more today? 5 more 10 more All 11 Enough for today X",
        await more.innerText());
      const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      check(`${width} px: nothing is wider than the window`, wide <= 0, `${wide} px too wide`);
      await next.screenshot({ path: path.join(work, `flashcard-more-${width}.png`) });
      if (width === 1280) {
        await page.keyboard.press("d");
        await page.waitForTimeout(1000);
        check("D, Drop's key, leaves the question: only X or the button stops new cards for today",
          await more.isVisible() && (await board()).cards.some((card) => card.ask_more), await next.innerText());
        await page.keyboard.press("x");
        const gone = await until(async () => !await more.count() && !(await board()).cards.some((card) => card.ask_more), 10e3);
        check("X stops new cards for today: the question goes, on Cockpit too", gone, JSON.stringify((await board()).cards));
        await page.locator(".toast button", { hasText: "Undo" }).click();
        check("Undo brings the question back", await more.waitFor({ timeout: 10e3 }).then(() => true, () => false), await next.innerText());
        const back = await until(async () => (await board()).cards.some((card) => card.ask_more), 10e3);
        check("Undo brings the question back on Cockpit too", back, JSON.stringify((await board()).cards));
        // Cockpit's answer to 5 more is slow, and the first of them is rated before it arrives.
        await page.route("**/api/flashcards/new-today", async (route) => { await delay(2000); await route.continue(); });
        await more.locator("button", { hasText: "5 more" }).click();
        check("5 more shows the first of them at once, as a new card",
          await next.locator('.fc[data-card="es-01"] .fc-newtag').isVisible() && !await more.count(), await next.innerText());
        await next.locator('.fc[data-card="es-01"] .fc-show').click();
        await next.locator('.fc[data-card="es-01"] .fc-rate button[data-grade="3"]').click();
        const taken = await until(async () => {
          const cards = (await board()).cards;
          return cards.length === 5 && cards[0].id === "es-02" && cards.at(-1).ask_more?.today === 6 && cards.at(-1).ask_more?.waiting === 6;
        }, 10e3);
        check("Cockpit then lists the other four of the five, and the next asks again after them", taken, JSON.stringify((await board()).cards.map((card) => [card.id, card.ask_more])));
      }
      check(`${width} px: the page logs no error`, errors.length === 0, errors.join("; "));
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  if (process.env.SHOTS) for (const file of fs.readdirSync(work).filter((name) => name.endsWith(".png"))) fs.copyFileSync(path.join(work, file), path.join(process.env.SHOTS, file));
  const failed = results.filter((result) => !result.ok).length;
  console.error(`${results.length - failed} passed, ${failed} failed; pictures in ${work}`);
  process.exit(failed ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
