// After a press that takes away a long flashcard read while scrolled down it, what replaces the card shows from its top
// at once (SPEC UI-64): a rating, the drop, and a snooze of the card, its tag, its deck or all cards.
// README.md says what this checks.
//
// Starts serve_flashcards.py with "long" (a card whose back scrolls the page, then three short cards in the same deck),
// back to back, at 390 x 844 on a phone, once for each press. Shows the long card's answer and scrolls to its grade
// buttons. Then taps Good or Drop, or picks a snooze from the card's menu by script, which leaves the page scrolled down
// as the Z key does on a desktop. Records the place of what replaces the card in Next up and the page's scroll on every
// frame for a second after the press. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcard_long_top.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const LONG = "amendment-steps";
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

// Every frame from now on: the page's scroll and, once something other than the long card shows in Next up, its top
// and bottom (a flashcard's sheet, a step's card).
const RECORD = `(() => {
  window.frames = [];
  const sample = () => {
    const el = [...document.querySelectorAll("#next > *")].find((child) => !child.classList.contains("motion-ghost")
      && child.dataset.card !== "${LONG}" && !child.querySelector('[data-card="${LONG}"]'));
    const box = el && (el.querySelector(".sheet") || el).getBoundingClientRect();
    window.frames.push({ scroll: Math.round(window.scrollY), top: box ? Math.round(box.top) : null,
      bottom: box ? Math.round(box.bottom) : null });
    requestAnimationFrame(sample);
  };
  requestAnimationFrame(sample);
})()`;

// Picks `choice` (a label, or "last") from the list the long card's menu opens under `opener`, by script, so the page
// does not scroll to the menu.
function fromMenu(opener, choice) {
  return (page) => page.evaluate(([long, opener, choice]) => {
    const menu = document.querySelector(`#next .fc[data-card="${long}"] details.fc-menu`);
    menu.open = true;
    const button = [...menu.querySelectorAll(".menu-opens")].find((el) => el.textContent.startsWith(opener));
    if (!button) throw new Error(`No "${opener}" in the card's menu`);
    button.click();
    const choices = [...button.nextElementSibling.querySelectorAll("button")];
    const pick = choice === "last" ? choices.at(-1) : choices.find((el) => el.querySelector(".menu-label").textContent === choice);
    if (!pick) throw new Error(`No "${choice}" under "${opener}"`);
    pick.click();
  }, [LONG, opener, choice]);
}

const PRESSES = [
  ["Good", (page, card) => card.locator('.fc-rate [data-grade="3"]').tap()],
  ["Drop", (page, card) => card.locator(".fc-acts button", { hasText: "Drop" }).tap()],
  ["Snooze, 2 hours", fromMenu("Snooze", "2 hours")],
  ["Snooze a tag, its own tag", fromMenu("Snooze a tag", "last")],
  ["Snooze the deck, rest of today", fromMenu("Snooze US history cards", "Rest of today")],
  ["Snooze all cards, 30 minutes", fromMenu("Snooze all cards", "30 minutes")],
];

async function afterPress(name, press, check) {
  const work = workFolder("cockpit-flashcard-long-top-");
  const server = spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(__dirname, "serve_flashcards.py"), work, "long"], {
    cwd: ROOT, stdio: ["ignore", "pipe", "pipe"],
  });
  let serverLog = "";
  server.stdout.on("data", (data) => { serverLog += data; });
  server.stderr.on("data", (data) => { serverLog += data; });
  let browser = null;
  try {
    const { origin, cookie } = await fixtureUp(work, server, () => serverLog);
    const settings = await fetch(origin + "/api/flashcards/settings", { method: "PUT",
      headers: { Cookie: cookie, Origin: origin, "content-type": "application/json" },
      body: JSON.stringify({ shift: 0, back_to_back: true, paused_until: null }) });
    if (!settings.ok) throw new Error(`Back to back: ${await settings.text()}`);
    browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 390, height: 844 },
      isMobile: true, hasTouch: true, timezoneId: "Europe/Amsterdam" });
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(origin + "/");
    const card = page.locator(`#next .fc[data-card="${LONG}"]`);
    await card.waitFor({ timeout: 15e3 });
    await card.locator(".fc-show").tap();
    await card.locator('.fc-rate [data-grade="3"]').scrollIntoViewIfNeeded();
    await page.waitForTimeout(1000);
    const scrolled = await page.evaluate(() => window.scrollY);
    check(`${name}: the long card's grade buttons sit well below the page's top`, scrolled > 600, `scrollY ${scrolled}`);

    await page.evaluate(RECORD);
    await press(page, card);
    await page.waitForTimeout(1000);
    const frames = await page.evaluate(() => window.frames);
    const shown = frames.findIndex((frame) => frame.top !== null);
    const first = frames[shown];
    const height = 844;
    check(`${name}: something replaces the long card in Next up`, shown >= 0, JSON.stringify(frames.slice(0, 5)));
    if (shown >= 0) {
      check(`${name}: its top is on screen from its first frame`, first.top >= 0 && first.top < height / 2,
        `first frame: top ${first.top}, bottom ${first.bottom}, scrollY ${first.scroll}`);
      const scrolls = frames.slice(shown).map((frame) => frame.scroll);
      check(`${name}: the page does not scroll once it shows`, Math.max(...scrolls) - Math.min(...scrolls) <= 1,
        `scrollY over the frames: ${scrolls.join(",")}`);
    }
    const shot = path.join(work, "flashcard-long-top.png");
    await page.screenshot({ path: shot });
    console.error(`  screenshot: ${shot}`);
    check(`${name}: no uncaught error reaches the page`, errors.length === 0, errors.join("; "));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
}

async function main() {
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  for (const [name, press] of PRESSES) await afterPress(name, press, check);
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
