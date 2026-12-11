// The question after a stretch away is never a dead end (TRACK-5): Return and Add close it with the press, also while
// the page's stop of the timer is still on its way, and run the timer on once the stop went through. When the
// device copy's IndexedDB never opens, a stop that waits on it (offline.js) never leaves, and "Back after Xm" would
// stay open with both buttons waiting for it.
// Checks, at desktop and phone width, with IndexedDB's open of the device copy never answering and Cockpit's reply to
// each stop held back until after the press:
// - the page still draws Next up and starts the step's timer;
// - two minutes away ask "Back after …", and the stop leaves the page;
// - Return closes the question before the stop's reply, and Cockpit takes the answer and runs the timer on after it;
// - Add does the same, counting the time away;
// - at phone width, going back to the list after Return or Add, while the stop's reply is held, leaves the timer
//   paused once the reply comes: the pause wins over the answer, which reached Cockpit after it.
//
// Usage, from the checkout: node tests/browser/idle_storage_hang.cjs [screenshot folder]

"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("./playwright.cjs");
const { startPreview } = require("./work.cjs");

// The harness's agent token and second fake session (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "idle-storage-hang-test", "content-type": "application/json" };

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

async function main() {
  const shots = process.argv[2] || null;
  if (shots) fs.mkdirSync(shots, { recursive: true });
  const { info } = await startPreview("cockpit-idle-storage-hang-");
  const cookie = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
  const agent = (method, url, body) => call(info.origin, AGENT, method, url, body);
  const user = (method, url, body) => call(info.origin, cookie, method, url, body);
  const timerUntil = async (done, ms) => {
    let timer = null;
    for (const end = Date.now() + ms; Date.now() < end; await sleep(200)) {
      timer = (await user("GET", "/api/state")).timer;
      if (done(timer)) break;
    }
    return timer;
  };
  const results = [];
  const check = (name, ok, detail) => {
    results.push(ok);
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };

  const initial = await user("GET", "/api/state");
  await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE });
  try {
    for (const width of [1440, 390]) {
      const key = `note:idle-storage-hang-${width}-${Date.now()}`;
      await agent("PUT", "/api/items", { key, title: "Idle storage hang test", priority: "urgent" });
      const id = (await agent("POST", "/api/steps", {
        item_key: key, need: `review:idle-storage-hang-${width}`, ask: "Idle storage hang test", score: 100, session_id: SESSION_B,
        body: "The device's storage never opens on this page.",
      })).step.id;

      const context = await browser.newContext({ viewport: { width, height: 900 }, isMobile: width < 600, hasTouch: width < 600 });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      // The device copy's database never opens: its request neither succeeds nor fails.
      await context.addInitScript(() => {
        const open = IDBFactory.prototype.open;
        IDBFactory.prototype.open = function (name, version) {
          if (!String(name).startsWith("cockpit-offline-v1-")) return open.call(this, name, version);
          window.storageHung = true;
          return {};
        };
      });
      const page = await context.newPage();
      page.setDefaultTimeout(30000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      const sent = [];
      page.on("request", (request) => {
        const match = /\/api\/steps\/\d+\/timer\/(away|answer|pause)$/.exec(new URL(request.url()).pathname);
        if (match && request.method() === "POST") sent.push({ kind: match[1], body: request.postDataJSON() });
      });
      const replies = [];
      page.on("response", (response) => {
        if (/\/api\/steps\/\d+\/timer\/answer$/.test(new URL(response.url()).pathname)) replies.push(response.json().catch(() => null));
      });
      // Cockpit applies each stop at once, and its reply reaches the page only once the test releases it.
      let release = null;
      let held = null;
      let applied = 0;
      const hold = () => { held = new Promise((resolve) => { release = resolve; }); };
      hold();
      await page.route(/\/api\/steps\/\d+\/timer\/away$/, async (route) => {
        const response = await route.fetch();
        applied += 1;
        await held;
        await route.fulfill({ response });
      });
      await page.clock.install();
      await page.goto(`${info.origin}/`);
      const card = page.locator(`#next [data-step="${id}"]`);
      const drawnCard = await card.waitFor({ timeout: 60000 }).then(() => true, () => false);
      check(`${width}: with the device's storage never opening, the page draws Next up`, drawnCard, "no card");
      check(`${width}: the device copy's database was asked and never answered`,
        await page.evaluate(() => window.storageHung === true && !window.CockpitOffline.status().shellReady), "the database opened");
      await page.mouse.move(40, 300);
      await page.mouse.move(80, 320);
      const started = await timerUntil((timer) => timer && timer.step_id === id, 10000);
      check(`${width}: the first move starts the step's timer`, started && started.step_id === id, JSON.stringify(started));

      const box = page.locator("dialog#idle[open]");
      // Behind another window, with the mouse still, for over two minutes.
      const away = async () => {
        await page.evaluate(() => { document.hasFocus = () => false; });
        await page.clock.runFor("02:30");
        return box.waitFor({ timeout: 10000 }).then(() => true, () => false);
      };
      const listShown = () => page.evaluate(() => document.body.classList.contains("phone-list"));
      // `leave`: back to the list after the press, while the stop's reply is held.
      const answer = async (button, shot, leave) => {
        const asked = await away();
        check(`${width}: two minutes away ask "Back after …"`, asked, "no question");
        for (const end = Date.now() + 10000; Date.now() < end && !sent.some((each) => each.kind === "away"); await sleep(100));
        check(`${width}: the stop leaves the page`, sent.some((each) => each.kind === "away"), JSON.stringify(sent));
        for (const end = Date.now() + 10000; Date.now() < end && !applied; await sleep(100));
        check(`${width}: Cockpit applies the stop before the press`, applied > 0, "no reply from Cockpit");
        if (shots && shot) await page.screenshot({ path: path.join(shots, `${shot}-asked-${width}.png`) });
        if (asked) await box.getByRole("button", { name: button }).click();
        const closed = await box.waitFor({ state: "detached", timeout: 3000 }).then(() => true, () => false);
        check(`${width}: ${button} closes the question while the stop is on its way`, closed, "the question stays");
        if (leave) {
          await page.evaluate(() => showPhoneList());
          await page.waitForFunction(() => document.body.classList.contains("phone-list"));
          for (const end = Date.now() + 10000; Date.now() < end && !sent.some((each) => each.kind === "pause"); await sleep(100));
          check(`${width}: back to the list after ${button} sends its pause while the stop's reply is held`,
            sent.some((each) => each.kind === "pause") && !sent.some((each) => each.kind === "answer"), JSON.stringify(sent));
          // Cockpit keeps spans to the second and gives a second two spans share to the earlier one. The page's clock
          // ran ahead, so the stop ended the span at Cockpit's now: Return's span must start in a later second, as it
          // does after a real two minutes away.
          await sleep(1100);
        }
        release();
        const isAnswer = (each) => each.kind === "answer" && each.body.add === (button !== "Return");
        for (const end = Date.now() + 10000; Date.now() < end && !(sent.some(isAnswer) && replies.length); await sleep(100));
        const reply = await replies[0];
        check(`${width}: Cockpit takes ${button}`, sent.some(isAnswer) && reply && reply.answered === true,
          `reply ${JSON.stringify(reply)}, requests ${JSON.stringify(sent)}`);
        if (leave) {
          const paused = await timerUntil((timer) => !timer, 10000);
          await sleep(1500);
          const still = (await user("GET", "/api/state")).timer;
          check(`${width}: ${button} then the list leaves the timer paused`, !paused && !still,
            `timer ${JSON.stringify(paused)}, then ${JSON.stringify(still)}, requests ${JSON.stringify(sent)}`);
        } else {
          const running = await timerUntil((timer) => timer && timer.step_id === id, 10000);
          check(`${width}: ${button} runs the timer on`, running && running.step_id === id,
            `timer ${JSON.stringify(running)}, requests ${JSON.stringify(sent)}`);
        }
        if (shots && shot) {
          await page.locator("#toast:not([hidden])").waitFor({ timeout: 3000 }).catch(() => {});
          await page.screenshot({ path: path.join(shots, `${shot}-answered-${width}.png`) });
        }
        sent.length = 0;
        replies.length = 0;
        applied = 0;
        hold();
        await page.evaluate(() => { document.hasFocus = () => true; });
        if (leave) {
          // Back on the item screen, the step's timer starts again on its own with the next move.
          await page.evaluate(() => setPhoneScreen(false, true));
          await page.waitForFunction(() => !document.body.classList.contains("phone-list"));
        }
        await page.mouse.move(120, 340 + Math.random() * 100);
        if (leave) {
          const again = await timerUntil((timer) => timer && timer.step_id === id, 10000);
          check(`${width}: back on the item screen the step's timer runs again`, again && again.step_id === id && !(await listShown()),
            JSON.stringify(again));
          await page.waitForFunction((stepId) => drawn(ui.state).timer?.step_id === stepId, id, { timeout: 10000 });
        }
      };
      await answer("Return", "return", false);
      await answer("Add", null, false);
      if (width < 600) {
        await answer("Return", null, true);
        await answer("Add", null, true);
      }
      check(`${width}: no page errors`, !errors.length, errors.join("; "));
      await context.close();
      // The next width's step takes Next up with no timer running.
      await user("POST", `/api/steps/${id}/timer/pause`);
      await user("POST", `/api/steps/${id}/snooze`, { until: "2099-01-01T08:00:00Z" });
    }
  } finally {
    await browser.close();
  }
  if (results.some((ok) => !ok)) process.exitCode = 1;
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
