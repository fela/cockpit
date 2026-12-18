// The loading placeholders show from 0.2 s into a load, already where the built page has them, and stay put until the
// content replaces them (SPEC UI-48, VIEW-26). The rail at the left and, on a phone, the bar at the top stand in the
// page's markup; sidebar.js and app.js fill them. On a phone the item screen is usable once app.js has drawn the board,
// whatever script still loads after it.
//
// Loads the page with sidebar.js 1 s, app.js 1.5 s, the state 2.5 s and flashes.js (the last script) 6 s late, at
// 1434 px and on a 390 px phone, and records every placeholder's box and opacity on every frame. Checks, at each width:
// - a placeholder shows before the first late script arrives;
// - no placeholder moves, hides or fades out again before the content replaces it;
// - the board shows once app.js has drawn it, while flashes.js is still on its way (on a phone, with the bar's keys);
// - no page errors.
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and drives
// a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/load_layout.cjs
"use strict";

const { chromium } = require("./playwright.cjs");
const { startPreview } = require("./work.cjs");

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const LATE = [[/\/static\/sidebar\.js(\?|$)/, 1000], [/\/static\/app\.js(\?|$)/, 1500], [/\/api\/state(\?|$)/, 2500]];
const FLASHES = /\/static\/flashes\.js(\?|$)/;

// Each frame: when the markup first stood, and each placeholder of the markup with its box and opacity, by the order
// it was first seen. Placeholders drawn later, inside the content, are not the load's.
const WATCH = `(() => {
  window.loadFrames = [];
  const seen = new WeakMap();
  let count = 0;
  const frame = () => {
    if (window.loadParsed === undefined && document.querySelector(".layout")) window.loadParsed = Math.round(performance.now());
    if (window.loadParsed !== undefined) {
      const ghosts = [];
      for (const box of document.querySelectorAll(".layout [data-ghost]")) {
        if (!seen.has(box)) seen.set(box, window.loadState ? -1 : count++);
        const index = seen.get(box);
        if (index < 0) continue;
        const rect = box.getBoundingClientRect();
        const opacity = Number(getComputedStyle(box).opacity);
        const shown = rect.width > 0 && rect.height > 0 && box.checkVisibility({ visibilityProperty: true }) && opacity > 0;
        ghosts.push({ index, name: box.getAttribute("aria-label"), shown, opacity,
          box: [rect.x, rect.y, rect.width, rect.height].map(Math.round) });
      }
      window.loadFrames.push({ at: Math.round(performance.now()), ghosts });
    }
    if (!window.loadDone) requestAnimationFrame(frame);
  };
  requestAnimationFrame(frame);
})();`;

// Every change of a placeholder between two frames other than its fade-in or its removal.
function changes(frames) {
  const found = [];
  const last = new Map();
  for (const frame of frames) {
    for (const ghost of frame.ghosts) {
      const before = last.get(ghost.index);
      last.set(ghost.index, ghost);
      if (!before || !before.shown) continue;
      const where = `${ghost.name} at ${frame.at} ms`;
      if (!ghost.shown) found.push(`${where}: hidden`);
      else if (ghost.box.some((value, i) => Math.abs(value - before.box[i]) > 1)) found.push(`${where}: ${before.box} -> ${ghost.box}`);
      else if (ghost.opacity < before.opacity - 0.01) found.push(`${where}: fades out from ${before.opacity}`);
    }
  }
  return found;
}

async function load(browser, origin, name, options, check) {
  const phone = name === "phone";
  const context = await browser.newContext({ ...options, serviceWorkers: "block" });
  await context.addInitScript(WATCH);
  const page = await context.newPage();
  page.setDefaultTimeout(30e3);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  for (const [pattern, ms] of LATE) {
    let late = true;
    await page.route(pattern, async (route) => {
      if (!late) return route.continue();
      late = false;
      await delay(ms);
      if (pattern.source.includes("sidebar")) await page.evaluate(() => { window.loadScript = Math.round(performance.now()); });
      if (pattern.source.includes("state")) await page.evaluate(() => { window.loadState = true; });
      await route.continue();
    });
  }
  let flashes = false;
  await page.route(FLASHES, async (route) => { await delay(6000); flashes = true; await route.continue(); });
  await page.goto(origin + "/", { waitUntil: "commit" });
  await page.locator("#next [data-step]").first().waitFor({ state: "attached" });
  await page.waitForFunction(() => window.loadFrames.at(-1)?.ghosts.length === 0);
  await page.evaluate(() => { window.loadDone = true; });
  const before = !flashes;
  const step = await page.locator("#next [data-step]").first().isVisible();
  const keys = await page.locator(".phone-bar .phone-back").isVisible();
  const { parsed, script, frames } = await page.evaluate(() => (
    { parsed: window.loadParsed, script: window.loadScript, frames: window.loadFrames }));

  const first = frames.find((frame) => frame.ghosts.some((ghost) => ghost.shown));
  check(`${name}: a placeholder shows before the first late script arrives`, first && first.at < script,
    first ? `first ${first.at - parsed} ms after the markup, sidebar.js ${script - parsed} ms after it` : "none shown");
  const moved = changes(frames);
  check(`${name}: no placeholder moves, hides or fades again before the content replaces it`, moved.length === 0,
    moved.slice(0, 4).join("; "));
  check(`${name}: the board shows once app.js has drawn it, while a later script still loads`, before && step,
    before ? "the step is hidden" : "flashes.js arrived first");
  if (phone) check(`${name}: the bar's keys show with the board, while a later script still loads`, before && keys,
    before ? "no Your items key" : "flashes.js arrived first");
  while (!flashes) await delay(100);
  await page.waitForLoadState("domcontentloaded");
  check(`${name}: no page errors`, errors.length === 0, errors.join("; "));
  await page.unrouteAll({ behavior: "ignoreErrors" });
  await context.close();
}

async function main() {
  const { info } = await startPreview("cockpit-load-layout-");
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
  try {
    const cookie = { Cookie: `${info.name}=${info.value}` };
    await load(browser, info.origin, "desk", { extraHTTPHeaders: cookie, viewport: { width: 1434, height: 911 } }, check);
    await load(browser, info.origin, "phone", { extraHTTPHeaders: cookie, viewport: { width: 390, height: 844 }, isMobile: true,
      hasTouch: true }, check);
  } finally {
    await browser.close();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((error) => { console.error(error); process.exit(1); });
