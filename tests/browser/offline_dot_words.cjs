// A session dot's hover words follow the page's link to the server: while the browser is offline, the dot in a task
// row's reply box and the dot on a session in the Ctrl+K list read "last seen working at HH:MM", and "working" again once Cockpit
// answers. Synthetic records only.
// PYTHON=/path/to/python node tests/browser/offline_dot_words.cjs
"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv", "bin", "python");
const SESSION = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "offline-dot-words-browser", "content-type": "application/json" };
const SEEN = /^last seen working at \d{2}:\d{2}$/;
// What the dot's tooltip says: motion.js moves a title into data-tip.
const tip = (dot) => dot.evaluate((el) => el.getAttribute("title") || el.dataset.tip || null);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function harnessUp(work, server) {
  for (const end = Date.now() + 60e3; Date.now() < end; await sleep(100)) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    const file = path.join(work, "cookie.json");
    if (!fs.existsSync(file)) continue;
    const info = JSON.parse(fs.readFileSync(file, "utf8"));
    if (await fetch(`${info.origin}/healthz`).then((res) => res.ok, () => false)) return info;
  }
  throw new Error("serve_preview.py did not become ready within 60 s");
}

async function main() {
  const work = workFolder("cockpit-offline-dot-words-");
  const shots = process.env.SHOTS || work;
  fs.mkdirSync(shots, { recursive: true });
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], {
    env: { ...process.env, PYTHONPATH: "src" }, stdio: ["ignore", "ignore", "inherit"],
  });
  let browser;
  try {
    const info = await harnessUp(work, server);
    const response = await fetch(`${info.origin}/api/items`, { method: "PUT", headers: AGENT,
      body: JSON.stringify({ key: "note:offline-dot-words", title: "Sort the seed packets", stage: "building", sessions: [SESSION] }) });
    assert(response.ok, `PUT /api/items: ${response.status}`);
    const item = await response.json();
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    for (const width of [1280, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 }, isMobile: width < 600, hasTouch: width < 600,
        reducedMotion: "reduce", colorScheme: "light", extraHTTPHeaders: { cookie: `${info.name}=${info.value}` } });
      const page = await context.newPage();
      page.setDefaultTimeout(15e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      try {
        await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 60e3 });
        await page.waitForFunction((id) => ui.state?.items.some((row) => row.id === id), item.id);
        // A task's row in Search, opened: its reply box picks where the words go, beside the session's dot.
        await page.evaluate((id) => { setFind("seed packets", false, null, true); ui.expanded.add(`item:${id}`); render(false); }, item.id);
        const composer = page.locator(`#work .row[data-item="${item.id}"] .composer`);
        await composer.locator("textarea").fill(`Plant the beans first (${width})`);
        const dot = composer.locator(".composer-target > .dot");
        assert.equal(await tip(dot), "working", "the reply box's dot reads working while Cockpit is in touch");
        const paletteDot = async () => {
          await page.evaluate(() => document.activeElement?.blur());
          await page.keyboard.press("Control+k");
          await page.locator(".command-dialog input[type=search]").fill(SESSION);
          const mark = page.locator(".command-dialog li.command-session .dot").first();
          await mark.waitFor();
          return mark;
        };
        await context.setOffline(true);
        await page.waitForFunction(() => document.body.classList.contains("out-of-touch"));
        await dot.evaluate((el) => el.scrollIntoView({ block: "center" }));
        await dot.hover();
        await page.locator(".tip").filter({ hasText: "working" }).waitFor();
        await page.screenshot({ path: path.join(shots, `offline-dot-words-${width}.png`) });
        assert.match(await tip(dot), SEEN, "offline, the reply box's dot reads last seen working");
        let mark = await paletteDot();
        await mark.hover();
        await page.locator(".tip").filter({ hasText: "working" }).waitFor();
        await page.screenshot({ path: path.join(shots, `offline-dot-words-list-${width}.png`) });
        assert.match(await tip(mark), SEEN, "offline, the Ctrl+K dot reads last seen working");
        await page.keyboard.press("Escape");

        await context.setOffline(false);
        await page.waitForFunction(() => !document.body.classList.contains("out-of-touch"), null, { timeout: 30e3 });
        assert.equal(await tip(dot), "working", "back in touch, the reply box's dot reads working again");
        mark = await paletteDot();
        assert.equal(await tip(mark), "working", "back in touch, the Ctrl+K dot reads working again");
        await page.keyboard.press("Escape");
        assert.deepEqual(errors, [], "page logs no uncaught errors");
        console.log(`PASS ${width}px: the reply box's and the Ctrl+K list's session dots follow the link to the server`);
      } finally {
        await context.close();
      }
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
    await new Promise((resolve) => server.exitCode !== null || server.signalCode !== null ? resolve() : server.once("exit", resolve));
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
