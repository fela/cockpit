// A rating moves on while text on the card is selected (SPEC FLASH-20). README.md says what this checks.
//
// Starts serve_flashcards.py with "more": the day's one new Spanish card, back to back. Reveals the card, selects its
// question and clicks Again; the card leaves at once and the selection is gone. Prints one line per check and exits 1
// when one failed.
//
// Usage, from the checkout: node tests/browser/flashcard_selected_rate.cjs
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
  const work = workFolder("cockpit-flashcard-selected-");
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
    const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 },
      timezoneId: "Europe/Amsterdam" });
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const next = page.locator("#next");
    const card = next.locator('.fc[data-card="es-00"]');
    await page.goto(origin + "/");
    await card.locator(".fc-newtag").waitFor({ timeout: 15e3 });
    await page.keyboard.press(" ");
    await card.locator('.fc-rate [data-grade="1"]').waitFor();

    await page.evaluate(() => {
      const range = document.createRange();
      range.selectNodeContents(document.querySelector("#next .fc .fc-front"));
      getSelection().removeAllRanges();
      getSelection().addRange(range);
    });
    const selected = await page.evaluate(() => getSelection().toString());
    check("the card's question is selected", selected.trim().length > 0, "nothing selected");
    await card.locator('.fc-rate [data-grade="1"]').click();
    const moved = await until(async () => await card.count() === 0 && await next.locator(".fc-more").count() > 0, 3e3);
    check("Again moves Next up on to what comes after the card", moved, await next.innerText());
    const left = await page.evaluate(() => getSelection().toString());
    check("the press clears the selection", left === "", JSON.stringify(left));

    await page.evaluate(() => {
      const range = document.createRange();
      range.setStart(document.body, 0);
      range.setEndAfter(document.querySelector("#next .fc-more .fc-more-done"));
      getSelection().removeAllRanges();
      getSelection().addRange(range);
    });
    await next.locator(".fc-more button", { hasText: "5 more" }).click();
    const took = await until(async () => await next.locator(".fc-more").count() === 0
      && await next.locator(".fc[data-card]").count() > 0, 3e3);
    check("5 more shows the next card with a selection that runs into Next up from outside", took, await next.innerText());
    check("no page errors", errors.length === 0, errors.join("; "));
    await page.screenshot({ path: path.join(work, "flashcard-selected-rate.png") });
    console.error(`  screenshot: ${path.join(work, "flashcard-selected-rate.png")}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
