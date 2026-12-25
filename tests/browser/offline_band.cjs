// Offline for two seconds, the page says so (SPEC UI-99): an amber band at the foot of the left bar on a desktop and on a
// phone's list screen, "Offline 09:28" in the bar of a phone's item screen, an amber key in a view opened over it, and the band above
// a page opened beside a step's card or over the whole window. All of it goes once the browser is back online. A status
// update that cancels the timer draws the sign itself. A press held up while offline logs no page error; one held up
// online still does. Synthetic records only.
// PYTHON=/path/to/python node tests/browser/offline_band.cjs
"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv", "bin", "python");
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "offline-card-browser", "content-type": "application/json" };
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

// A page opened beside a step's card hides the left bar, so the band shows above the page.
async function besideCheck(page, info, shots) {
  const call = async (method, url, body) => {
    const response = await fetch(`${info.origin}${url}`, { method, headers: AGENT, body: JSON.stringify(body) });
    if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${await response.text()}`);
    return response.json();
  };
  const item = await call("PUT", "/api/items", { key: "note:offline-beside", title: "Plan the herb garden", priority: "urgent",
    sessions: ["22222222-2222-4222-8222-222222222222"] });
  const report = await call("POST", `/api/items/${item.id}/pages`, { title: "Herb garden plan",
    html: "<!doctype html><html><body><h1>Herb garden plan</h1><p>Basil by the wall, thyme at the front.</p></body></html>" });
  const made = await call("POST", "/api/steps", { item_key: "note:offline-beside", need: "beside", ask: "Plant the herb garden?",
    score: 100, session_id: "22222222-2222-4222-8222-222222222222", body: `Read [the plan](${report.url}).` });
  await page.goto(`${info.origin}/#home/item/${item.id}`);
  const step = page.locator(`#next [data-step="${made.step.id}"]`).first();
  await step.locator(`a[href*="/pages?id=${report.id}"]:visible`).first().click();
  await page.waitForFunction(() => document.documentElement.classList.contains("page-beside"));
  const layer = await (await page.locator("dialog.page-overlay[open]:not(.page-overlay-loading-page) iframe.page-overlay-frame").elementHandle()).contentFrame();
  await layer.waitForFunction(() => [...document.querySelectorAll("iframe")].some((frame) => frame.src.includes("/figure")));
  await sleep(1e3);
  await page.context().setOffline(true);
  const band = page.locator('dialog.page-overlay-beside[open] > .page-overlay-offline [data-warning="offline"]');
  await band.waitFor({ state: "visible", timeout: 5e3 });
  const [bandBox, frameBox] = await Promise.all([band, page.locator("dialog.page-overlay-beside[open] iframe.page-overlay-frame")].map((each) => each.boundingBox()));
  assert(bandBox.y >= 0 && bandBox.y + bandBox.height <= frameBox.y, "the offline band sits above the page");
  await page.screenshot({ path: path.join(shots, "offline-band-beside-1280.png") });
  await page.context().setOffline(false);
  await band.waitFor({ state: "detached", timeout: 10e3 });
}

// A page opened over the whole window, as on a phone, covers the left bar and the phone's bar, so it shows the band
// above the page; online the page has the whole window.
async function overPageCheck(page, info, shots, width) {
  const call = async (method, url, body) => {
    const response = await fetch(`${info.origin}${url}`, { method, headers: AGENT, body: JSON.stringify(body) });
    if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${await response.text()}`);
    return response.json();
  };
  const item = await call("PUT", "/api/items", { key: "note:offline-over-page", title: "Water the seedlings" });
  const report = await call("POST", `/api/items/${item.id}/pages`, { title: "Watering plan",
    html: "<!doctype html><html><body><h1>Watering plan</h1><p>Mornings, twice a week.</p></body></html>" });
  // Any link to a shared page opens it over the window; a phone never opens one beside a card.
  await page.evaluate((href) => {
    const link = Object.assign(document.createElement("a"), { href, textContent: "Watering plan", id: "over-page-link" });
    link.style.cssText = "position: fixed; left: 8px; bottom: 8px; z-index: 30";
    document.body.append(link);
  }, report.url);
  await page.locator("#over-page-link").click();
  const layer = page.locator("dialog.page-overlay[open]:not(.page-overlay-beside):not(.page-overlay-loading-page)");
  await layer.waitFor({ state: "visible" });
  const frame = layer.locator("iframe.page-overlay-frame");
  assert.equal((await frame.boundingBox()).y, 0, "online, the page starts at the window's top");
  await page.context().setOffline(true);
  const band = layer.locator('.page-overlay-offline [data-warning="offline"]');
  await band.waitFor({ state: "visible", timeout: 5e3 });
  const [bandBox, frameBox, shutBox] = await Promise.all([band, frame, layer.locator(".page-overlay-close")].map((each) => each.boundingBox()));
  assert(bandBox.y >= 0 && bandBox.y + bandBox.height <= frameBox.y, "the offline band sits above the page");
  assert(frameBox.y + frameBox.height <= 821, "the page fits below the band");
  assert(shutBox.y >= frameBox.y, "the X stays on the page, below the band");
  await page.screenshot({ path: path.join(shots, `offline-band-over-page-${width}.png`) });
  await page.context().setOffline(false);
  await band.waitFor({ state: "detached", timeout: 10e3 });
  assert.equal((await frame.boundingBox()).y, 0, "back online, the page has the whole window again");
}

async function main() {
  const work = workFolder("cockpit-offline-band-");
  const shots = process.env.SHOTS || work;
  fs.mkdirSync(shots, { recursive: true });
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], {
    env: { ...process.env, PYTHONPATH: "src" }, stdio: ["ignore", "ignore", "inherit"],
  });
  let browser;
  try {
    const info = await harnessUp(work, server);
    const response = await fetch(`${info.origin}/api/items`, { method: "PUT", headers: AGENT,
      body: JSON.stringify({ key: "note:offline-band", title: "Sort the seed packets", stage: "building" }) });
    assert(response.ok, `PUT /api/items: ${response.status}`);
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    for (const width of [1280, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 820 }, isMobile: width < 600, hasTouch: width < 600,
        reducedMotion: "reduce", colorScheme: "light", extraHTTPHeaders: { cookie: `${info.name}=${info.value}` } });
      const page = await context.newPage();
      page.setDefaultTimeout(15e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      const logged = [];
      page.on("request", (request) => {
        if (request.url().endsWith("/api/page-errors")) logged.push(request.postData() || "");
      });
      try {
        await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 60e3 });
        await page.waitForFunction(() => ui.state?.items?.length >= 1);
        const phone = width < 1000;
        // The sign that is in view: the band at the bar's foot on a desktop, the phone bar's key on a phone's item screen.
        const band = page.locator('.rail-offline [data-warning="offline"]');
        const sign = phone ? page.locator(".phone-bar .offline-note-key.offline") : band;
        assert.equal(await page.locator('[data-warning="offline"], .offline-note-key.offline').count(), 0, "online, no offline sign");
        const nextBefore = await page.locator("#next").boundingBox();

        // An online press held up past 15 s is still the page's fault and logged.
        if (width === 1280) {
          await page.evaluate(() => { beforeSend("/api/held-online", new Promise(() => {})); });
          await sleep(16e3);
          assert(logged.some((body) => body.includes("/api/held-online")), "a press held up online is logged");
        }

        await context.setOffline(true);
        await page.evaluate(() => { beforeSend("/api/held-offline", new Promise(() => {})); });
        // A status update landing after the two seconds, while the timer that draws the sign has not fired yet,
        // cancels that timer; the update itself then draws the sign.
        if (phone) {
          await page.evaluate(() => clearTimeout(offlineNoteTimer));
          await sleep(2.5e3);
          assert.equal(await sign.count(), 0, "with its timer cancelled, nothing else draws the sign");
          await page.evaluate(() => dispatchEvent(new Event("cockpit:offline-status")));
          await sign.waitFor({ state: "visible", timeout: 1e3 });
        }
        await sign.waitFor({ state: "visible", timeout: 5e3 });
        const inView = async (locator, what) => {
          const box = await locator.boundingBox();
          assert(box.y >= 0 && box.y + box.height <= 820 && box.x >= 0 && box.x + box.width <= width, `${what} is in view`);
        };
        if (phone) {
          assert.match(await sign.locator(".offline-key-words").textContent(), /^Offline \d{2}:\d{2}$/);
          await inView(sign, "the phone bar's Offline key");
          await inView(page.locator(".phone-bar .phone-add"), "Add, beside the Offline key");
          assert(!(await band.isVisible()), "the item screen hides the left bar's band");
          // While an Undo is on offer the key keeps its place as a bare amber key; Feedback makes the room.
          await page.evaluate(() => document.querySelector(".phone-bar .phone-items").classList.add("holding"));
          await inView(sign, "the Offline key beside an Undo");
          assert(!(await sign.locator(".offline-key-words").isVisible()), "beside an Undo the key drops its words");
          assert(!(await page.locator(".phone-bar .phone-feedback").isVisible()), "beside an Undo, Feedback steps aside");
          await page.evaluate(() => document.querySelector(".phone-bar .phone-items").classList.remove("holding"));
          assert(await sign.locator(".offline-key-words").isVisible(), "the words come back when the Undo ends");
        } else {
          assert.match(await band.locator(".offline-band-head").textContent(), /^Offline since \d{2}:\d{2}$/);
          assert.match(await band.locator(".offline-band-more").textContent(), /^Showing \d{2}:\d{2}; edits send when you're back$/);
          await inView(band, "the band at the bar's foot");
          assert.equal((await page.locator(".rail .offline-note-key .offline-key-words").boundingBox()), null,
            "beside the band, the bar's key stays a bare icon");
        }
        assert.deepEqual(await page.locator("#next").boundingBox(), nextBefore, "the sign leaves the page's content in place");
        await page.screenshot({ path: path.join(shots, `offline-band-${width}.png`) });

        // A view opened over the page: on a desktop the left bar and its band stay in view beside it; on a phone it
        // covers the bar, and its own key says Offline.
        await page.evaluate(() => openCenter("time"));
        const over = phone ? page.locator(".center-layer:not([hidden]) .center-head .offline-note-key.offline") : band;
        await over.waitFor({ state: "visible", timeout: 5e3 });
        await inView(over, "the sign over an opened view");
        if (phone) assert(!(await over.locator(".offline-key-words").isVisible()), "an opened view's key stays a bare amber key");
        await page.screenshot({ path: path.join(shots, `offline-band-view-${width}.png`) });
        if (phone) {
          // The phone's list screen is the left bar, so the band shows at its foot.
          await page.evaluate(() => closeCenter(false));
          await page.locator(".phone-bar .phone-back").click();
          await band.waitFor({ state: "visible", timeout: 5e3 });
          await inView(band, "the band on the list screen");
          await page.evaluate(() => Promise.all(document.getAnimations().map((animation) => animation.finished)));
          await page.screenshot({ path: path.join(shots, `offline-band-list-${width}.png`) });
        }
        if (!phone) await sleep(16e3);

        await context.setOffline(false);
        await page.locator('[data-warning="offline"], .offline-note-key.offline').first().waitFor({ state: "detached", timeout: 10e3 });
        assert.equal(await page.locator('[data-warning="offline"], .offline-note-key.offline').count(), 0, "back online, no offline sign");
        await sleep(2e3);
        assert(!logged.some((body) => body.includes("/api/held-offline")), "a press held up offline is not logged");
        if (width === 1280) await besideCheck(page, info, shots);
        else await overPageCheck(page, info, shots, width);
        assert.deepEqual(errors, [], "page logs no uncaught errors");
        console.log(`PASS ${width}px: offline shows the band or the Offline key, which go once back online`);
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
