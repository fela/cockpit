// When an agent's new step takes Next up while the user only reads, the new card shows where the old one was (SPEC UI-16).
// The new card slides up 6 px as it fades in; a second poll redraw during that slide (a history arriving, the next poll)
// used to hold the card at its lowered top and keep the rest of the slide as room at the column's top, so the whole
// column settled 6 px lower and the page grew. Checks, at 1434 and 390 px, with a second redraw forced into the slide:
// - the step takes Next up; - 1.5 s later the main column keeps no room at its top; - the new card's top is the old
// card's top. Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs)
// and drives a headless Chromium. Exits 1 when a check failed. A run takes about half a minute.
// Usage, from the checkout: node tests/browser/next_replaced_room.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const PYTHON = path.join(__dirname, "..", "..", ".venv", "bin", "python");
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "next-room-test", "content-type": "application/json" };
const CARD = "#next > [data-step]:not(.motion-ghost)";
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

async function agent(origin, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers: AGENT, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${await response.text()}`);
  return response.json();
}

async function main() {
  const work = workFolder("cockpit-next-room-");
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
    for (const [width, height] of [[1434, 911], [390, 844]]) {
      const context = await browser.newContext({ viewport: { width, height }, colorScheme: "light" });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.waitForSelector(CARD, { timeout: 60e3 });
      await page.waitForLoadState("networkidle", { timeout: 60e3 });
      await sleep(1500);
      const was = await page.locator(CARD).evaluate((card) => ({ step: card.dataset.step, top: card.getBoundingClientRect().top }));
      // The poll's redraw that shows the new card is followed at once by another poll redraw, mid-slide.
      await page.evaluate((step) => {
        new MutationObserver((changes, observer) => {
          const card = document.querySelector("#next > [data-step]:not(.motion-ghost)");
          if (!card || card.dataset.step === step) return;
          observer.disconnect();
          Promise.resolve().then(() => safeRender());
        }).observe(document.getElementById("next"), { childList: true, subtree: true });
      }, was.step);
      const key = `note:next-room-${width}`;
      await agent(info.origin, "PUT", "/api/items", { key, title: `New top item ${width}`, stage: "building" });
      const { step } = await agent(info.origin, "POST", "/api/steps", { item_key: key, need: `next-room-${width}`, ask: "A new top step", score: width === 390 ? 100 : 99 });
      await page.waitForFunction((id) => document.querySelector("#next > [data-step]:not(.motion-ghost)")?.dataset.step === id,
        String(step.id), { timeout: 15e3 }).catch(() => {});
      const shown = await page.locator(CARD).getAttribute("data-step");
      check(`${width} px: the agent's new step takes Next up`, shown === String(step.id), `Next up shows step ${shown}`);
      await sleep(1500);
      const room = await page.evaluate(() => parseFloat(getComputedStyle(document.querySelector(".layout > .primary")).marginTop));
      check(`${width} px: the main column keeps no room at its top`, room === 0, `${room} px`);
      const top = await page.locator(CARD).evaluate((card) => card.getBoundingClientRect().top);
      check(`${width} px: the new card's top is the old card's top`, Math.abs(top - was.top) < 0.5, `old ${was.top}, new ${top}`);
      check(`${width} px: no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }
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
