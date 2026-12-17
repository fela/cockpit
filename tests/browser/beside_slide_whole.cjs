// A page opened from a step's card on a wide screen moves the card to a column at the left (page-overlay.js).
// It checks, at 1440 px in light and at 1280 px in dark, that the card shows whole in every frame of that slide:
// its left edge, middle and right edge are on screen and take the pointer from the click until the slide ends,
// so it never vanishes for a frame or slides in cut off at the column's edge. Then it opens the page again and
// closes it with Escape while the column still slides: from the close on, the rest of Cockpit's page stands in
// its place in every frame, and the card only moves toward its place and ends there. No page errors.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs)
// and drives headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/beside_slide_whole.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "slide-test", "content-type": "application/json" };
const REPORT = `<!doctype html><html><head><style>body{font:16px/1.5 system-ui;margin:24px}</style></head><body>
<h1>Exports in January</h1>${Array.from({ length: 30 }, (_, n) => `<p>Line ${n + 1} of the report.</p>`).join("")}</body></html>`;

const { chromium } = require("./playwright.cjs");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-beside-slide-");
  const server = spawn(path.join(__dirname, "..", "..", ".venv", "bin", "python"), [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const cookie = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    const agent = (method, url, body) => call(info.origin, AGENT, method, url, body);
    const user = (method, url, body) => call(info.origin, cookie, method, url, body);
    browser = await chromium.launch({ executablePath: CHROMIUM });

    for (const [label, width, height, scheme] of [["wide", 1440, 900, "light"], ["laptop", 1280, 800, "dark"]]) {
      const at = `${width} px ${scheme}`;
      // The step is the only one in the queue, so it is the Next up card.
      const state = await user("GET", "/api/state");
      await Promise.all([...state.queue, ...state.ready_next].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
      const key = `note:slide-${label}`;
      const item = await agent("PUT", "/api/items", { key, title: `Slide test ${label}`, priority: "urgent", sessions: [SESSION_B] });
      const report = await agent("POST", `/api/items/${item.id}/pages`, { title: "Exports report", html: REPORT });
      const { step } = await agent("POST", "/api/steps", {
        item_key: key, need: `slide-${label}`, ask: "Ship the exports report?", score: 100, session_id: SESSION_B,
        body: `Read [the exports report](${report.url}) first.`,
      });

      const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme });
      await context.addCookies([{ name: info.name, value: info.value, domain: new URL(info.origin).hostname, path: "/", secure: true, httpOnly: true, sameSite: "Lax" }]);
      const page = await context.newPage();
      page.setDefaultTimeout(20000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(info.origin);
      const link = page.locator(`#next [data-step="${step.id}"] a[href*="/pages?id=${report.id}"]`).first();
      await link.waitFor();
      // The page loaded ahead and the first redraws settled.
      await sleep(2500);
      // The page's first input starts the step's timer, and a redraw ends a running slide at once (motion.js). So
      // the timer runs, and the state after it is drawn, before the filmed click.
      const started = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/steps/${step.id}/timer/start`);
      await link.hover();
      await started;
      await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/state");
      await sleep(500);

      // Each frame from the click to the slide's end: whether the card's left edge, middle and right edge, a little
      // below its top, are the card at that point on screen.
      await page.evaluate((stepId) => {
        window.__frames = [];
        const end = performance.now() + 900;
        const sample = () => {
          const card = document.querySelector(`#next [data-step="${stepId}"]`);
          const box = card.getBoundingClientRect();
          const y = box.top + 16;
          const hits = [box.left + 12, box.left + box.width / 2, box.right - 12]
            .map((x) => x >= 0 && x < innerWidth && y >= 0 && y < innerHeight && card.contains(document.elementFromPoint(x, y)));
          window.__frames.push({ left: Math.round(box.left), hits });
          if (performance.now() < end) requestAnimationFrame(sample);
        };
        requestAnimationFrame(sample);
      }, String(step.id));
      await link.click();
      await sleep(1100);
      const frames = await page.evaluate(() => window.__frames);
      const beside = await page.evaluate(() => document.documentElement.classList.contains("page-beside"));
      const moved = frames.filter((frame, n) => n > 0 && frame.left !== frames[n - 1].left).length;
      const cut = frames.filter((frame) => !frame.hits.every(Boolean));
      check(`${at}: the page opens beside the card, which slides to the left`, beside && moved >= 3, `beside ${beside}, ${moved} frames moved`);
      check(`${at}: the card shows whole in every frame of the slide`, cut.length === 0,
        `${cut.length} of ${frames.length} frames cut it: ${JSON.stringify(cut.slice(0, 4))}`);

      // Closed in mid-slide. Opening moves the keyboard into the opened page, so Escape goes to the card from here.
      await page.evaluate((stepId) => {
        window.__escape = () => document.querySelector(`#next [data-step="${stepId}"]`)
          .dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
        window.__escape();
      }, String(step.id));
      await sleep(1200);
      const rest = await page.evaluate((stepId) => Math.round(document.querySelector(`#next [data-step="${stepId}"]`).getBoundingClientRect().left), String(step.id));
      // Each frame: whether the page is beside the card, where the rail and the card are, and how many slides run.
      // The page sends the Escape itself, 100 ms after it shows beside the card, so the close comes in mid-slide
      // however long the click took; the frames go on for 900 ms after it.
      await page.evaluate((stepId) => {
        window.__frames = [];
        window.__filmed = false;
        let end = performance.now() + 5000;
        const shown = new MutationObserver(() => {
          if (!document.documentElement.classList.contains("page-beside")) return;
          shown.disconnect();
          setTimeout(() => {
            window.__escape();
            end = performance.now() + 900;
          }, 100);
        });
        shown.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
        const sample = () => {
          const card = document.querySelector(`#next [data-step="${stepId}"]`);
          window.__frames.push({
            beside: document.documentElement.classList.contains("page-beside"),
            rail: Math.round(document.querySelector(".rail").getBoundingClientRect().left),
            card: Math.round(card.getBoundingClientRect().left),
            slides: document.getAnimations().filter((animation) => animation.id === "beside-slide").length,
          });
          if (performance.now() < end) requestAnimationFrame(sample);
          else window.__filmed = true;
        };
        requestAnimationFrame(sample);
      }, String(step.id));
      await link.click();
      await page.waitForFunction(() => window.__filmed);
      const closing = await page.evaluate(() => window.__frames);
      const opened = closing.findIndex((frame) => frame.beside);
      const closed = closing.findIndex((frame, n) => n > opened && !frame.beside);
      const after = opened < 0 || closed < 0 ? [] : closing.slice(closed);
      check(`${at}: Escape closes the page while the card's column still slides`, after.length > 0 && closing[closed - 1].slides > 0,
        `opened at frame ${opened}, closed at frame ${closed}, ${closed > 0 ? closing[closed - 1].slides : 0} slides before the close`);
      const shifted = after.filter((frame) => frame.rail !== 0);
      check(`${at}: from the close on, the rest of Cockpit's page stands in its place`, after.length > 0 && shifted.length === 0,
        `${shifted.length} of ${after.length} frames have the rail off its place: ${JSON.stringify(shifted.slice(0, 4))}`);
      const back = after.filter((frame, n) => n > 0 && Math.abs(frame.card - rest) > Math.abs(after[n - 1].card - rest) + 1);
      check(`${at}: after the close the card only moves toward its place and ends there`, after.length > 0 && back.length === 0 && after[after.length - 1].card === rest,
        `it rests at ${rest} px; ${back.length} frames moved away from there; it ended at ${after.length ? after[after.length - 1].card : "?"} px`);
      check(`${at}: no page errors`, errors.length === 0, errors.join(" | "));
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok).length;
  console.error(`${results.length - failed}/${results.length} checks passed`);
  if (failed) process.exitCode = 1;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  const end = Date.now() + 120e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      const up = await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false);
      if (up) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up within 120 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
