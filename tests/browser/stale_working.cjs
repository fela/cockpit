// While the page cannot reach the server, a working row reads as last known from the moment the header dot turns red:
// its activity says when Cockpit last saw the work and its dot holds still. Background work reads the same way. The
// same goes while the browser is offline, until Cockpit answers a read asked after it went offline (boot.js's first
// read included), and for the dot on Search's task row, with its filter focused too. Both come back in place, with no
// change tint, and a session that stopped during the outage shows as stopped there, not working.
"use strict";
const { spawn } = require("node:child_process");
const fs = require("node:fs"), path = require("node:path"), assert = require("node:assert/strict");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");
const work = workFolder("cockpit-stale-working-");
const server = spawn(path.join(__dirname, "../../.venv/bin/python"), [path.join(__dirname, "serve_preview.py"), work],
  { stdio: ["ignore", "ignore", "inherit"] });
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
const STATE = /\/api\/state(\?|$)/;
const SESSION = "22222222-2222-4222-8222-222222222222";
// Where a row sits once no redraw moves it: the same box twice, a moment apart.
async function steadyBox(row) {
  for (let last = null; ;) {
    const box = await row.boundingBox();
    if (box && JSON.stringify(box) === JSON.stringify(last)) return box;
    last = box;
    await pause(300);
  }
}

(async () => {
  let browser;
  try {
    const file = path.join(work, "cookie.json");
    for (let n = 0; !fs.existsSync(file) && n < 480; n++) { if (server.exitCode !== null) throw Error("fixture exited"); await pause(250); }
    const info = JSON.parse(fs.readFileSync(file, "utf8")), cookie = `${info.name}=${info.value}`;
    const headers = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "browser-check", "content-type": "application/json" };
    const put = await fetch(`${info.origin}/api/items`, { method: "PUT", headers, body: JSON.stringify({
      key: "note:working", title: "Prepare weekly reminders", stage: "building", sessions: ["22222222-2222-4222-8222-222222222222"] }) });
    assert(put.ok, await put.clone().text());
    const { id } = await put.json();
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE });
    for (const width of [1280, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme: "light", extraHTTPHeaders: { cookie } });
      const page = await context.newPage(), errors = [];
      page.on("pageerror", (e) => errors.push(e.message));
      await page.addLocatorHandler(page.locator("dialog#idle[open]"), (d) => d.locator("button", { hasText: "Return" }).click());
      // Moving the pointer clears the timer's idle veil before a click lands.
      await page.addLocatorHandler(page.locator("#idle-veil:popover-open"), async () => {
        await page.mouse.move(10, 10);
        await page.mouse.move(20, 20);
      }, { noWaitAfter: true });
      await page.goto(info.origin);
      const busy = page.locator("#sidebar .sidebar-group.busy");
      await busy.waitFor({ state: "attached" });
      if (width === 390 && !await busy.isVisible()) await page.locator(".phone-back").click();
      if (!await busy.evaluate((e) => e.open)) await busy.locator(":scope > summary").click();
      const row = busy.locator(`li[data-item="${id}"]`);
      const activity = row.locator(".sidebar-activity"), dot = row.locator(".sidebar-working");
      await activity.filter({ hasText: "Working now" }).waitFor();
      await dot.evaluate((e) => new Promise((done) => { const look = () => getComputedStyle(e).animationName === "lamp-pulse" ? done() : requestAnimationFrame(look); look(); }));
      const box = await steadyBox(row);
      await page.screenshot({ path: path.join(work, `stale-working-${width}-live.png`) });

      // What the row says in the same moment the header dot turns red, after the poll's tries through a restart (~30 s).
      await page.evaluate((item) => {
        const live = document.getElementById("live");
        new MutationObserver(() => {
          if (!live.classList.contains("fail") || window.atRed) return;
          const li = document.querySelector(`#sidebar .sidebar-group.busy li[data-item="${item}"]`);
          window.atRed = li.querySelector(".sidebar-activity").textContent;
        }).observe(live, { attributes: true, attributeFilter: ["class"] });
        new MutationObserver((changes) => {
          if (changes.some((c) => c.target.classList.contains("changed") && c.target.closest(`[data-item="${item}"]`))) window.tinted = true;
        }).observe(document.getElementById("sidebar"), { attributes: true, attributeFilter: ["class"], subtree: true });
      }, id);
      await page.route(STATE, (route) => route.abort("connectionrefused"));
      await page.waitForFunction(() => window.atRed, null, { timeout: 60000 });
      assert.match(await page.evaluate(() => window.atRed), /^Working at \d{2}:\d{2}$/);
      assert.match(await activity.textContent(), /^Working at \d{2}:\d{2}$/);
      assert.match(await dot.getAttribute("aria-label"), /^Last seen working at \d{2}:\d{2}$/);
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "none");
      assert.deepEqual(await steadyBox(row), box, "the row moved when its status went stale");
      // Background work runs on after a turn ends, so it reads as last known too; a blocker keeps its words.
      assert.deepEqual(await page.evaluate(() => [activityLine("Background work"), activityLine("Waiting for approval")]
        .map((e) => [e.textContent, e.classList.contains("live-words")])),
      [[await page.evaluate(() => `Background work at ${lastKnown()}`), true], ["Waiting for approval", false]]);
      // After the marks' 200 ms fade to grey.
      await page.screenshot({ path: path.join(work, `stale-working-${width}-out.png`) });

      await page.unroute(STATE);
      await activity.filter({ hasText: "Working now" }).waitFor({ timeout: 15000 });
      assert.equal(await page.evaluate(() => document.body.classList.contains("out-of-touch")), false);
      assert.equal(await dot.getAttribute("aria-label"), "A session is working on this");
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "lamp-pulse");
      assert.deepEqual(await steadyBox(row), box, "the row moved when its status came back");

      // A browser that knows it is offline holds the poll without failing it, so the dot stays grey; the row reads
      // as last known all the same, and live again once the browser is back online.
      await context.setOffline(true);
      await activity.filter({ hasText: /^Working at \d{2}:\d{2}$/ }).waitFor({ timeout: 5000 });
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "none");
      // Back online, the row stays last known until Cockpit answers, even through a redraw before then.
      let held = 0, release;
      const answer = new Promise((r) => { release = r; });
      // A held read the page has since given up on is already handled, so it needs no answer.
      await page.route(STATE, async (route) => { held++; await answer; await route.continue().catch(() => {}); });
      await context.setOffline(false);
      await page.waitForFunction(() => navigator.onLine);
      for (let n = 0; !held && n < 50; n++) await pause(100);
      assert(held, "the page did not ask for the state on reconnect");
      await page.evaluate(() => safeRender());
      assert.match(await activity.textContent(), /^Working at \d{2}:\d{2}$/);
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "none");
      release();
      await page.unroute(STATE);
      await activity.filter({ hasText: "Working now" }).waitFor({ timeout: 15000 });
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "lamp-pulse");
      assert.deepEqual(await steadyBox(row), box, "the row moved after the browser was offline");

      // A read asked before the browser went offline that answers after it does not bring the live words back: the
      // browser is still offline, so Cockpit is still out of touch.
      let asked = 0, letGo;
      const late = new Promise((r) => { letGo = r; });
      await page.route(STATE, async (route) => {
        const response = await route.fetch();
        asked++;
        await late;
        await route.fulfill({ response }).catch(() => {});
      });
      for (let n = 0; !asked && n < 100; n++) await pause(100);
      assert(asked, "the page did not poll the state");
      const before = await page.evaluate(() => ui.lastOk.getTime());
      await context.setOffline(true);
      await activity.filter({ hasText: /^Working at \d{2}:\d{2}$/ }).waitFor({ timeout: 5000 });
      letGo();
      await page.waitForFunction((at) => ui.lastOk.getTime() > at, before);
      await page.evaluate(() => safeRender());
      assert.match(await activity.textContent(), /^Working at \d{2}:\d{2}$/, "a late answer read the row as live while offline");
      assert.equal(await dot.evaluate((e) => getComputedStyle(e).animationName), "none");
      await page.screenshot({ path: path.join(work, `stale-working-${width}-late.png`) });
      await page.unroute(STATE);
      await context.setOffline(false);
      await activity.filter({ hasText: "Working now" }).waitFor({ timeout: 15000 });

      // boot.js asks for the first state before app.js counts anything (UI-39). The page takes that answer in a read
      // it starts after the browser went offline here, yet the answer is older than going offline.
      let bootAsked = false, bootGo;
      const bootGate = new Promise((r) => { bootGo = r; });
      await page.route(STATE, async (route) => {
        if (!route.request().headers()["x-boot-check"]) return route.continue();
        const response = await route.fetch();
        bootAsked = true;
        await bootGate;
        await route.fulfill({ response }).catch(() => {});
      });
      await page.evaluate(() => {
        window.heldBoot = readThroughRestart("/api/state", { method: "GET", headers: { "x-cockpit-sync": "1", "x-boot-check": "1" }, credentials: "same-origin" });
        addEventListener("offline", () => {
          window.bootRaced = ui.refreshing;
          window.CockpitBoot = { state: window.heldBoot };
          refresh();
        }, { once: true });
      });
      for (let n = 0; !bootAsked && n < 100; n++) await pause(100);
      assert(bootAsked, "the boot read was not sent");
      // Right after a poll lands, the next one is POLL_MS away, so none is in flight when the browser goes offline.
      const polled = await page.evaluate(() => ui.lastOk.getTime());
      await page.waitForFunction((at) => ui.lastOk.getTime() > at && !ui.refreshing, polled);
      await context.setOffline(true);
      assert.equal(await page.evaluate(() => window.bootRaced), false, "a poll was in flight when the browser went offline");
      await activity.filter({ hasText: /^Working at \d{2}:\d{2}$/ }).waitFor({ timeout: 5000 });
      const bootBefore = await page.evaluate(() => ui.lastOk.getTime());
      bootGo();
      await page.waitForFunction((at) => window.CockpitBoot === null && ui.lastOk.getTime() > at, bootBefore);
      await page.evaluate(() => safeRender());
      assert.match(await activity.textContent(), /^Working at \d{2}:\d{2}$/, "boot.js's answer read the row as live while offline");
      await page.unroute(STATE);
      await context.setOffline(false);
      await activity.filter({ hasText: "Working now" }).waitFor({ timeout: 15000 });
      assert.equal(await page.evaluate(() => Boolean(window.tinted)), false, "the row was tinted as changed");
      assert.deepEqual(errors, []);
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "page overflows");

      // Search's task row says the same in its dot's hover text.
      await page.goto(`${info.origin}/#find/${encodeURIComponent("Prepare weekly reminders")}`);
      const workDot = page.locator(`#work [data-item="${id}"] .dots .dot`);
      const tip = () => workDot.evaluate((e) => e.dataset.tip || e.title);
      await workDot.waitFor();
      assert.match(await tip(), /: working$/);
      await context.setOffline(true);
      await page.waitForFunction((item) => /: last seen working at \d{2}:\d{2}$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 5000 });
      await workDot.hover();
      await pause(800);
      await page.screenshot({ path: path.join(work, `stale-working-${width}-search.png`) });
      await context.setOffline(false);
      await page.waitForFunction((item) => /: working$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 15000 });
      // A focused filter holds Search through redraws, and its dot's words change in place all the same. The idle
      // question takes focus when it shows, so input now, and the question it brings after a long quiet stretch
      // answered, keep it out of this check. Clicking the filter answers the question first (the handler above).
      await page.mouse.move(5, 5);
      await page.mouse.move(15, 15);
      await pause(2000);
      const filter = page.locator("#work .find-field");
      await filter.click();
      await context.setOffline(true);
      await page.waitForFunction((item) => /: last seen working at \d{2}:\d{2}$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 5000 });
      await context.setOffline(false);
      await page.waitForFunction((item) => /: working$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 15000 });
      assert(await filter.evaluate((e) => e === document.activeElement), "the filter lost its focus");
      // A session that stopped during the outage does not pulse on as working once Cockpit answers. The answers come
      // whole, not as changes, so the stop shows in them.
      await context.setOffline(true);
      await page.waitForFunction((item) => /: last seen working at \d{2}:\d{2}$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 5000 });
      await page.route(STATE, async (route) => {
        const headers = { ...route.request().headers() };
        delete headers["x-cockpit-since"];
        const response = await route.fetch({ headers }).catch(() => null);
        if (!response) { await route.abort(); return; }
        const state = await response.json();
        for (const one of state.sessions) if (one.session_id === SESSION) Object.assign(one, { state: "stopped", working_now: false });
        await route.fulfill({ response, json: state });
      });
      await context.setOffline(false);
      await page.waitForFunction((item) => /: stopped$/
        .test(document.querySelector(`#work [data-item="${item}"] .dots .dot`)?.dataset.tip || ""), id, { timeout: 15000 });
      assert.equal(await workDot.evaluate((e) => e.className), "dot stopped", "the stopped session's dot reads as working");
      assert(await filter.evaluate((e) => e === document.activeElement), "the filter lost its focus");
      await page.unroute(STATE);
      assert.deepEqual(errors, []);
      await context.close();
    }
    console.log("Working rows read as last known during an outage and come back on reconnect. Screenshots:", work);
  } finally { if (browser) await browser.close(); server.kill(); }
})().catch((e) => { console.error(e); process.exitCode = 1; });
