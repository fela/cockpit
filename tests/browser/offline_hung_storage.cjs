// Run with node tests/browser/offline_hung_storage.cjs.
// Uses the keyboard fixture's isolated database; never touches live work or real agents.
//
// A browser can leave the open of this device's storage unanswered for a whole visit: no success, no error. On a
// signed-in page whose storage never answers:
// - a step's Done, sent through the page's api() call, reaches Cockpit within five seconds and closes the step;
// - the board shows while the store is still waiting for its storage;
// - past the start-up deadline the store has stopped, with its error logged once, and a second Done reaches
//   Cockpit as well.
// On a page whose storage answers, a Done reaches Cockpit, the store runs, and the page logs no error.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { spawn } = require("node:child_process");
const { chromium } = require("./playwright.cjs");
const root = path.resolve(__dirname, "../..");
const work = workFolder("cockpit-offline-hung-storage-");
const server = spawn(path.join(root, ".venv/bin/python"), [path.join(__dirname, "serve_keyboard.py"), work], {
  cwd: root, stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (data) => { serverLog += data; });
server.stderr.on("data", (data) => { serverLog += data; });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const STORAGE_ERROR = "The browser's storage did not open within 10 seconds";
let browser;

// Every open step in a state, wherever the state lists it.
function openSteps(value, found = new Map()) {
  if (Array.isArray(value)) for (const each of value) openSteps(each, found);
  else if (value && typeof value === "object") {
    if (typeof value.id === "number" && value.need === "review") found.set(value.id, value);
    for (const each of Object.values(value)) openSteps(each, found);
  }
  return found;
}

(async () => {
  const runtime = path.join(work, "runtime.json");
  for (let at = 0; !fs.existsSync(runtime); at++) {
    if (at > 1200 || server.exitCode !== null) throw new Error(`Fixture failed: ${serverLog}`);
    await delay(100);
  }
  const { origin, cookie } = JSON.parse(fs.readFileSync(runtime, "utf8"));
  for (let at = 0; ; at++) {
    try { if ((await fetch(origin + "/healthz")).ok) break; } catch {}
    if (at > 600) throw new Error(`Fixture did not listen: ${serverLog}`);
    await delay(100);
  }
  const state = async () => {
    const response = await fetch(origin + "/api/state", { headers: { cookie } });
    assert.equal(response.ok, true, `the state answered ${response.status}`);
    return response.json();
  };
  const steps = [...openSteps(await state()).keys()];
  assert.equal(steps.length >= 3, true, `the fixture has ${steps.length} open review steps, fewer than this check closes`);
  browser = await chromium.launch(process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {});

  // Opens the board in a fresh browser profile and returns the page with the errors it logs.
  const open = async (hung) => {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.setExtraHTTPHeaders({ cookie });
    if (hung) {
      await context.addInitScript(() => {
        window.storageOpens = 0;
        IDBFactory.prototype.open = () => { window.storageOpens++; return {}; };
      });
    }
    const page = await context.newPage();
    page.setDefaultTimeout(60000);
    const errors = [], logged = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => { if (message.type() === "error") logged.push(message.text()); });
    await page.goto(origin + "/");
    await page.waitForFunction(() => typeof api === "function" && window.CockpitOffline);
    return { context, page, errors, logged };
  };
  // Calls Cockpit's Done route through api(), the page's save call that asks the device store first, and says
  // whether Cockpit answered within five seconds.
  const done = (page, id) => page.evaluate((id) => Promise.race([
    api("POST", `/api/steps/${id}/done`, {}).then(() => "answered"),
    new Promise((resolve) => setTimeout(resolve, 5000, "no answer in five seconds")),
  ]), id);
  const closed = async (id) => !openSteps(await state()).has(id);

  {
    const { context, page, logged, errors } = await open(true);
    assert.equal(await page.evaluate(() => window.storageOpens), 1, "the page did not ask for its storage");
    assert.equal(await done(page, steps[0]), "answered", "a step's Done waited for the device's storage");
    assert.equal(await closed(steps[0]), true, "Cockpit did not close the step");
    await page.locator("#sidebar .sidebar-list li[data-item] > .side-row").first().waitFor({ state: "attached" });
    assert.equal(await page.evaluate(() => window.CockpitOffline.status().stopped), false, "the board waited for the store's start-up deadline");
    await page.waitForFunction(() => window.CockpitOffline.status().stopped, null, { timeout: 30000 });
    await page.screenshot({ path: path.join(work, "hung.png") });
    assert.equal(await done(page, steps[1]), "answered", "a step's Done did not reach Cockpit after the store stopped");
    assert.equal(await closed(steps[1]), true, "Cockpit did not close the second step");
    assert.equal(logged.filter((text) => text.includes(STORAGE_ERROR)).length, 1, `the stopped store logged: ${logged.join(" | ")}`);
    assert.deepEqual(errors, []);
    await context.close();
  }
  {
    const { context, page, logged, errors } = await open(false);
    await page.evaluate(() => window.CockpitOffline.ready);
    assert.equal(await page.evaluate(() => window.CockpitOffline.status().stopped), false, "the store stopped although its storage answered");
    assert.equal(await done(page, steps[2]), "answered", "a step's Done did not reach Cockpit");
    assert.equal(await closed(steps[2]), true, "Cockpit did not close the third step");
    await delay(11000);
    assert.equal(await page.evaluate(() => window.CockpitOffline.status().stopped), false, "the store stopped when the deadline time came");
    assert.deepEqual(logged.filter((text) => text.includes("storage")), []);
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log("PASS 1280: with the storage's open unanswered the board shows and a step's Done reaches Cockpit at once; the store stops at its deadline with one logged error; with a storage that answers the store runs and logs nothing");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
}).finally(async () => {
  await browser?.close();
  server.kill();
});
