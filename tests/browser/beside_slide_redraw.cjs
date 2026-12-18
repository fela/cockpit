// A redraw of Cockpit's page while a step's card slides to or from its column beside a page (page-overlay.js) lets
// the slide go on. It checks, at 1440 px in light and at 1280 px in dark, the two ways a redraw lands mid-slide:
// on opening, the page's own draw one frame into the slide (as the step's timer starting or a poll brings it), and
// on closing with Escape, the redraw the history's Back brings. In each, the redraw comes
// while the card has most of its way left, and in the frames after it the card goes on moving toward its place, never
// away from it and never faster than the slide itself moves at its start, and ends there. No page errors.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs)
// and drives headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/beside_slide_redraw.cjs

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
// The slide's length and its easing, cubic-bezier(.2, .8, .2, 1), in page-overlay.js: it starts at 0.8 / 0.2 = 4
// times its mean speed, its fastest. A frame may move a little faster than that from rounding to whole pixels.
const SLIDE_MS = 320;
const TOP_SPEED = 4;
const SPEED_MARGIN = 1.25;

const { chromium } = require("./playwright.cjs");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-beside-redraw-");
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
      const key = `note:redraw-${label}`;
      const item = await agent("PUT", "/api/items", { key, title: `Redraw test ${label}`, priority: "urgent", sessions: [SESSION_B] });
      const report = await agent("POST", `/api/items/${item.id}/pages`, { title: "Exports report", html: REPORT });
      const { step } = await agent("POST", "/api/steps", {
        item_key: key, need: `redraw-${label}`, ask: "Ship the exports report?", score: 100, session_id: SESSION_B,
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
      // The page's first input starts the step's timer, which redraws the page at a time of its own. It runs, and the
      // state after it is drawn, before the filmed click, so the only redraw in the slide is the one this check makes.
      const started = page.waitForResponse((response) => new URL(response.url()).pathname === `/api/steps/${step.id}/timer/start`);
      await link.hover();
      await started;
      await page.waitForResponse((response) => new URL(response.url()).pathname === "/api/state");
      await sleep(500);

      // Each frame: its time, where the card is, how many slides run and how many redraws the page has made. The
      // filming starts with the next frame and goes on until `window.__stop` is set and 900 ms have passed after it.
      // Each redraw notes, as it starts, where the card is and how many slides run: on closing, the redraw comes
      // before the next frame.
      await page.evaluate((stepId) => {
        const card = () => [...document.querySelectorAll(`#next [data-step="${stepId}"]`)].find((el) => !el.closest(".motion-ghost, .close-copy"));
        const slides = () => document.getAnimations().filter((animation) => animation.id === "beside-slide" && animation.playState === "running").length;
        window.__redraws = [];
        const draw = window.render;
        window.render = (keepFocused) => {
          const box = card().getBoundingClientRect();
          window.__redraws.push({ left: box.left, top: box.top, slides: slides() });
          draw(keepFocused);
        };
        window.__film = () => {
          window.__frames = [];
          window.__filmed = false;
          window.__stop = Infinity;
          const sample = (time) => {
            const box = card().getBoundingClientRect();
            window.__frames.push({
              time,
              left: box.left,
              top: box.top,
              beside: document.documentElement.classList.contains("page-beside"),
              slides: slides(),
              redraws: window.__redraws.length,
            });
            if (performance.now() < window.__stop + 900) requestAnimationFrame(sample);
            else window.__filmed = true;
          };
          requestAnimationFrame(sample);
        };
      }, String(step.id));

      // Opening: the page draws Cockpit's page anew one frame into the slide, as the step's timer starting or a poll
      // bringing a change does.
      await page.evaluate(() => {
        window.__film();
        const shown = new MutationObserver(() => {
          if (!document.documentElement.classList.contains("page-beside")) return;
          shown.disconnect();
          window.__stop = performance.now();
          requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(() => render(false))));
        });
        shown.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
      });
      await link.click();
      await page.waitForFunction(() => window.__filmed);
      const opening = await page.evaluate(() => window.__frames);
      judge(check, `${at}, opening`, opening, opening.findIndex((frame) => frame.beside), await page.evaluate(() => window.__redraws));

      // Closing with Escape on the card, where it stands in its column: the page closes, and the history's Back draws
      // Cockpit's page anew. Opening moves the keyboard into the opened page, so the page sends the Escape to the card.
      await page.evaluate((stepId) => {
        window.__film();
        requestAnimationFrame(() => {
          window.__stop = performance.now();
          document.querySelector(`#next [data-step="${stepId}"]`)
            .dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
        });
      }, String(step.id));
      await page.waitForFunction(() => window.__filmed);
      const closing = await page.evaluate(() => window.__frames);
      judge(check, `${at}, closing`, closing, closing.findIndex((frame) => !frame.beside) - 1, await page.evaluate(() => window.__redraws));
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

// The frames of one slide, from `start`, the last frame where the card stands at the place it slides from; the last
// frame is where the card rests. `redraws` are the moments each redraw started, in order.
function judge(check, at, frames, start, redraws) {
  const rest = frames[frames.length - 1];
  const away = (frame) => Math.hypot(frame.left - rest.left, frame.top - rest.top);
  const way = start < 0 ? 0 : away(frames[start]);
  const base = start < 0 ? 0 : frames[start].redraws;
  const redraw = redraws[base];
  const redrawn = frames.findIndex((frame, n) => n > start && frame.redraws > base);
  check(`${at}: a redraw comes while the card slides, with most of its way left`,
    start >= 0 && way > 50 && redraw && redrawn > 0 && redraw.slides > 0 && away(redraw) >= 0.4 * way,
    `the card has ${Math.round(way)} px to go from frame ${start}; the redraw comes before frame ${redrawn}, `
      + `${redraw ? `${Math.round(away(redraw))} px from its place with ${redraw.slides} slides running` : "never"}`);
  if (!(redraw && redrawn > 0)) return;
  const after = frames.slice(redrawn - 1);
  const moved = after.filter((frame, n) => n > 0 && away(frame) < away(after[n - 1]) - 0.5).length;
  check(`${at}: the card goes on sliding after the redraw and ends at its place`, moved >= 3 && rest.slides === 0,
    `it moved in ${moved} frames after the redraw; ${rest.slides} slides still run at the end; frames took `
      + JSON.stringify(after.slice(1, 8).map((frame, n) => Math.round(frame.time - after[n].time))) + " ms");
  const top = SPEED_MARGIN * TOP_SPEED * way / SLIDE_MS;
  const jumps = after.map((frame, n) => n === 0 ? null : {
    frame: redrawn - 1 + n,
    from: Math.round(away(after[n - 1])),
    to: Math.round(away(frame)),
    speed: (away(after[n - 1]) - away(frame)) / (frame.time - after[n - 1].time),
  }).filter((step) => step && (step.to > step.from + 1 || step.speed > top));
  check(`${at}: no frame after the redraw jumps the card ahead or back`, jumps.length === 0,
    `the slide moves at most ${top.toFixed(2)} px/ms; ${jumps.length} frames jumped (px from its place, px/ms): `
      + JSON.stringify(jumps.slice(0, 4).map((step) => ({ ...step, speed: Number(step.speed.toFixed(2)) }))));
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
