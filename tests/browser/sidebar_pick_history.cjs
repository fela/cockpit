// Picking a Busy task in the sidebar draws its card whole: the history is fetched while the pointer rests on the row, so
// the card does not show a ghost that the history then replaces, pushing the sessions, the controls and Close down
// under the pointer. The preview answers each history after 500 ms, as a slow server would; the pointer rests on the
// row for 700 ms before the click, as a hand does on its way in. Checks, at 1434 px: - the page had not fetched the
// task's history before the hover (so the check means something); - from the click on, no frame shows the history's
// ghost; - the controls row stays within the card's slide of where it first drew. Starts serve_preview.py (this checkout's Cockpit on a
// synthetic database; README.md says what it needs) and drives a headless Chromium. Exits 1 when a check failed. A
// run takes about 15 s.
// Usage, from the checkout: node tests/browser/sidebar_pick_history.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const PYTHON = path.join(__dirname, "..", "..", ".venv", "bin", "python");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  for (let i = 0; i < 600; i++) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      if (await fetch(`${info.origin}/healthz`).then((r) => r.ok, () => false)) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up");
}

// Runs in the page: for `ms`, notes on every frame whether the card shows the history's ghost and where the controls
// row is.
function watchCard(ms) {
  return new Promise((done) => {
    const frames = [];
    const end = performance.now() + ms;
    const tick = () => {
      const live = (sel) => [...document.querySelectorAll(sel)].find((el) => !el.closest(".motion-ghost") && el.checkVisibility());
      const controls = live("#next .item-actions");
      frames.push({ ghost: Boolean(live("#next .hist-ghost")), controls: controls ? Math.round(controls.getBoundingClientRect().y) : null });
      if (performance.now() < end) requestAnimationFrame(tick);
      else done(frames);
    };
    tick();
  });
}

async function main() {
  const work = workFolder("cockpit-sidebar-pick-history-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const failures = [];
  const check = (name, ok, detail) => {
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
    if (!ok) failures.push(name);
  };
  try {
    const info = await harnessUp(work, server);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 1434, height: 911 }, colorScheme: "light" });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.route("**/api/items/*/history", async (route) => {
      await sleep(500);
      await route.continue();
    });
    await page.goto(`${info.origin}/`);
    const busy = page.locator("#sidebar .sidebar-group.busy");
    await busy.waitFor({ state: "attached", timeout: 60e3 });
    if (!await busy.evaluate((el) => el.open)) await busy.locator(":scope > summary").click();
    const row = busy.locator("li[data-item] .side-row").first();
    const itemId = Number(await row.evaluate((el) => el.closest("li").dataset.item));
    const fetched = await page.evaluate((id) => ui.histories.has(id), itemId);
    check("the task's history was not fetched before the hover", !fetched, "the page already had it");
    await row.hover();
    await sleep(700);
    const watched = page.evaluate(watchCard, 1500);
    await row.click();
    const frames = (await watched).filter((frame) => frame.controls !== null);
    check("the card shows its controls", frames.length > 0, "no controls row on the card");
    const ghosts = frames.filter((frame) => frame.ghost).length;
    check("no frame shows the history's ghost", ghosts === 0, `${ghosts} of ${frames.length} frames showed it`);
    // The card's own slide in moves it a few pixels; the history arriving moved it about 150.
    const places = frames.map((frame) => frame.controls);
    const moved = Math.max(...places) - Math.min(...places);
    check("the controls row stays where the card first drew it", moved <= 10, `it moved ${moved} px, from y ${places[0]} to ${places.at(-1)}`);
    check("no page errors", errors.length === 0, errors.join("; "));
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  if (failures.length) {
    console.error(`${failures.length} check(s) failed`);
    process.exit(1);
  }
  console.error("all checks passed");
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
