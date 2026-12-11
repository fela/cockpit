// Run with node tests/browser/press_stuck_before_send.cjs.
// Uses the keyboard fixture's isolated database; never touches live work or real agents.
//
// A press can get stuck in the page before its request goes (SPEC CODE-5): the page's api() call waits for this
// device's storage, and the storage never answers; and every press queued behind that one in `inTurn`, such as a typed
// message sent after a finish, waits with it. On the main page, a step's Done held up that way, and a message queued
// behind it:
// - ask before the page is left or reloaded at once, as leaving would lose them;
// - show "2 waiting to send" 15 s after the presses, and nothing before;
// - log one error each, naming its path and the browser, and only one;
// - once let go, reach Cockpit, and the note and the ask on leaving go.
// It saves a screenshot of the page at 1440 and at 390 px, on the phone's item screen, in its work folder.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { spawn } = require("node:child_process");
const { chromium } = require("./playwright.cjs");
const root = path.resolve(__dirname, "../..");
const work = workFolder("cockpit-press-stuck-");
const server = spawn(path.join(root, ".venv/bin/python"), [path.join(__dirname, "serve_keyboard.py"), work], {
  cwd: root, stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (data) => { serverLog += data; });
server.stderr.on("data", (data) => { serverLog += data; });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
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
  const steps = [...openSteps(await state()).values()];
  assert.equal(steps.length >= 2, true, `the fixture has ${steps.length} open review steps, fewer than this check presses`);
  browser = await chromium.launch(process.env.BROWSER_EXECUTABLE ? { executablePath: process.env.BROWSER_EXECUTABLE } : {});

  for (const [width, height, step] of [[1440, 900, steps[0]], [390, 844, steps[1]]]) {
    const context = await browser.newContext({ viewport: { width, height } });
    await context.setExtraHTTPHeaders({ cookie });
    const page = await context.newPage();
    page.setDefaultTimeout(60000);
    const errors = [], reports = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("request", (request) => {
      if (request.url().endsWith("/api/page-errors")) reports.push(JSON.parse(request.postData()));
    });
    await page.goto(origin + "/");
    await page.waitForFunction(() => typeof api === "function" && window.CockpitOffline);
    await page.locator("#sidebar .sidebar-list li[data-item] > .side-row").first().waitFor({ state: "attached" });
    const done = `/api/steps/${step.id}/done`;
    const text = `Queued behind a stuck Done at ${width} px`;
    // The device store takes this Done and never answers, as a storage that never opens would; `letGo` sends it on.
    // The message goes after the Done, as one typed after a finish does (`afterFinishes`).
    await page.evaluate(({ done, text, target }) => {
      const store = window.CockpitOffline;
      const owns = store.owns, write = store.write;
      store.owns = (path) => path === done || owns(path);
      store.write = (path, body) => path === done ? new Promise((resolve) => { window.letGo = () => resolve(null); }) : write(path, body);
      const outcome = (sending) => sending.then(() => "answered", (error) => `failed: ${error.message}`);
      window.pressed = outcome(inTurn(done, () => api("POST", done, {})));
      window.typed = outcome(afterFinishes("/api/messages",
        () => apiWritten("POST", "/api/messages", { text, target }, { key: "press-stuck-test", text })));
    }, { done, text, target: { item_id: step.item_id, session_id: step.target.session_id } });
    const leaving = () => page.evaluate(() => {
      const event = new Event("beforeunload", { cancelable: true });
      dispatchEvent(event);
      return event.defaultPrevented;
    });
    const unsent = () => page.evaluate(() => document.querySelector("#unsent:not([hidden])")?.textContent || "");
    const stuck = (what) => reports.filter((report) => report.message.startsWith(`${what} was still not sent`));

    assert.equal(await leaving(), true, `${width}: leaving the page did not ask while the presses were stuck before they were sent`);
    await delay(5000);
    assert.equal(await unsent(), "", `${width}: the page said it waits to send before 15 s`);
    await page.waitForFunction(() => document.querySelector("#unsent:not([hidden])")?.textContent === "2 waiting to send", null, { timeout: 25000 })
      .catch(async () => { throw new Error(`${width}: the page did not say "2 waiting to send" for the stuck presses; it read "${await unsent()}"`); });
    // A phone shows the note where the press was made: on the item screen, in the bar at its top.
    await page.locator("#unsent").waitFor({ state: "visible" });
    if (width < 1000) {
      const place = await page.evaluate(() => {
        const box = document.getElementById("unsent").getBoundingClientRect();
        return { list: document.body.classList.contains("phone-list"), bar: Boolean(document.querySelector(".phone-bar #unsent")),
          left: box.left, right: box.right, top: box.top };
      });
      assert.deepEqual([place.list, place.bar], [false, true], `${width}: the note was not in the item screen's bar: ${JSON.stringify(place)}`);
      assert.ok(place.left >= 0 && place.right <= width && place.top >= 0, `${width}: the note stood off the screen: ${JSON.stringify(place)}`);
    }
    await page.screenshot({ path: path.join(work, `stuck-${width}.png`) });
    assert.equal(await leaving(), true, `${width}: leaving the page did not ask with the presses still stuck`);
    await delay(8000);
    const agent = await page.evaluate(() => navigator.userAgent);
    for (const what of [done, "/api/messages"]) {
      assert.equal(stuck(what).length, 1, `${width}: ${what} stuck was logged ${stuck(what).length} times: ${JSON.stringify(reports)}`);
      assert.match(stuck(what)[0].place, /held up before it was sent/);
      assert.equal(stuck(what)[0].message.endsWith(`in ${agent}`), true, `${width}: the log does not name the browser: ${stuck(what)[0].message}`);
    }

    await page.evaluate(() => window.letGo());
    assert.equal(await page.evaluate(() => window.pressed), "answered", `${width}: the Done did not reach Cockpit once let go`);
    assert.equal(await page.evaluate(() => window.typed), "answered", `${width}: the message did not reach Cockpit once let go`);
    const after = await state();
    assert.equal(openSteps(after).has(step.id), false, `${width}: Cockpit did not close the step`);
    assert.equal(JSON.stringify(after).includes(text), true, `${width}: Cockpit does not have the message`);
    assert.equal(await unsent(), "", `${width}: the page still says it waits to send`);
    assert.equal(await leaving(), false, `${width}: leaving the page still asks once the presses reached Cockpit`);
    assert.equal(reports.filter((report) => /held up before it was sent/.test(report.place)).length, 2, `${width}: a stuck press was logged again`);
    assert.deepEqual(errors, []);
    await context.close();
  }
  console.log("PASS 1440 and 390: a Done stuck before its request and a message queued behind it ask on leaving at once, show \"2 waiting to send\" after 15 s, are logged once each with path and browser, and reach Cockpit once let go");
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
}).finally(async () => {
  await browser?.close();
  server.kill();
});
