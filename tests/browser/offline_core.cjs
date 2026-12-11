"use strict";
const assert = require("node:assert/strict");
const { chromium } = require("./playwright.cjs");
const { startPreview } = require("./work.cjs");

// Use a deterministic safe adapter to isolate durable queue behavior from a part's data rules.
async function adapter(page) {
  await page.evaluate(() => CockpitOffline.register({ name: "Example", label: () => "Counter", root: "/api/example/", send: "/api/example/queue", saves: (pathname) => ["/api/example/counter", "/api/example/log"].includes(pathname), prepare(path, body, reads, at) {
    if (path !== "/api/example/counter/value") return null;
    const before = reads.get("/api/example/counter") || { score: 0 };
    return { path: "/api/example/queue", body: { kind: "counter_value", score: body.score, at },
      reads: new Map([["/api/example/counter", { ...before, score: body.score }]]) };
  } }));
}

(async () => {
  const { info } = await startPreview("cockpit-offline-core-");
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE });
  const context = await browser.newContext({ serviceWorkers: "allow" });
  await context.addCookies([{ name: info.name, value: info.value, url: info.origin.replace("http:", "https:"), secure: true }]);
  const page = await context.newPage();
  page.setDefaultTimeout(30000);
  const calls = []; let mode = "refuse-second";
  await page.route("**/api/example/queue", async (route) => {
    const request = route.request(), body = request.postDataJSON();
    calls.push({ action: request.headers()["x-cockpit-action"], body });
    if (mode === "malformed") await route.fulfill({ status: 200, contentType: "application/json", body: "{" });
    else if (mode === "unconfirmed") await route.fulfill({ json: {} });
    else if (mode === "refuse-second" && body.score === 2) await route.fulfill({ status: 422, contentType: "application/json", body: '{"detail":"This value is no longer editable"}' });
    else await route.fulfill({ json: { ok: true } });
  });
  await page.route("**/auth/google", (route) => route.fulfill({ contentType: "text/html", body: "<h1>Signed out</h1>" }));
  try {
    await page.goto(info.origin);
    await page.waitForFunction(() => Boolean(ui.state) && CockpitOffline.status().shellReady);
    await adapter(page);
    await page.evaluate(async () => {
      const state = structuredClone(ui.state);
      state.claude_sign_ins = [{ code: "NEVER_SAVE_AUTH" }];
      state.codex_sign_ins = [{ user_code: "NEVER_SAVE_AUTH" }];
      state.hub = { client_keys: ["NEVER_SAVE_AUTH"] };
      state.permission_requests = [{ tool_input: "NEVER_SAVE_AUTH" }];
      state.queue.push({ signin: { code: "NEVER_SAVE_AUTH" }, permission: "NEVER_SAVE_AUTH", command: "NEVER_SAVE_AUTH" });
      state.timer = { id: "NEVER_SAVE_AUTH" };
      await CockpitOffline.save("/api/state", state, Date.now());
      await CockpitOffline.save("/api/example/counter", { score: 0 }, Date.now());
      await CockpitOffline.save("/api/permissions", { allow: ["NEVER_SAVE_AUTH"] }, Date.now());
      await CockpitOffline.save("/api/example/secret/now", { token: "NEVER_SAVE_AUTH" }, Date.now());
    });
    assert.equal(await page.evaluate(async () => JSON.stringify(await CockpitOffline.peek("/api/state")).includes("NEVER_SAVE_AUTH")), false);
    assert.equal(await page.evaluate(() => CockpitOffline.peek("/api/permissions")), null);
    assert.equal(await page.evaluate(() => CockpitOffline.peek("/api/example/secret/now")), null);
    // Remove the synthetic incomplete card before using the board snapshot on the next reload.
    await page.evaluate(() => CockpitOffline.save("/api/state", ui.state, Date.now()));
    await page.evaluate(async () => {
      await CockpitOffline.read("/api/example/counter", () => new Promise((resolve) => { window.releaseOldCounterRead = resolve; }));
      await CockpitOffline.readFresh("/api/example/counter", async () => ({ score: 4 }));
      window.releaseOldCounterRead({ score: 0 });
    });
    await page.waitForFunction(async () => (await CockpitOffline.peek("/api/example/counter")).data.score === 4);
    // A tab saving a copy it read before another tab's newer save keeps the newer copy (UI-94).
    const kept = await page.evaluate(async () => {
      const now = Date.now();
      await CockpitOffline.save("/api/example/counter", { score: 7 }, now);
      await CockpitOffline.save("/api/example/counter", { score: 6 }, now - 1000);
      return (await CockpitOffline.peek("/api/example/counter")).data.score;
    });
    assert.equal(kept, 7);
    // The same across two tabs: this tab saves a copy it read before a second tab's newer save, and both tabs and the
    // stored copy keep the newer one.
    {
      const second = await context.newPage();
      const openSecond = async () => {
        await second.goto(info.origin);
        await second.waitForFunction(() => Boolean(ui.state) && CockpitOffline.status().shellReady);
        await adapter(second);
      };
      await openSecond();
      const now = Date.now();
      await second.evaluate((now) => CockpitOffline.save("/api/example/counter", { score: 9 }, now), now);
      await page.evaluate((now) => CockpitOffline.save("/api/example/counter", { score: 8 }, now - 1000), now);
      const score = (tab) => tab.evaluate(async () => (await CockpitOffline.peek("/api/example/counter")).data.score);
      assert.equal(await score(page), 9);
      assert.equal(await score(second), 9);
      await openSecond();
      assert.equal(await score(second), 9);
      await second.close();
    }
    // A failed board save keeps its copy, and the tab's next save tries to write it again.
    const retried = await page.evaluate(async () => {
      const save = CockpitOffline.save, sent = [];
      CockpitOffline.save = (path, board, readAt) => { sent.push(readAt); return sent.length === 1 ? Promise.reject(new Error("disk full")) : save(path, board, readAt); };
      try {
        boardToSave = { board: ui.state, readAt: 12345 };
        saveBoard();
        await new Promise((resolve) => setTimeout(resolve));
        const kept = boardToSave?.readAt;
        saveBoard();
        return { kept, sent, after: boardToSave };
      } finally { CockpitOffline.save = save; }
    });
    assert.deepEqual(retried, { kept: 12345, sent: [12345, 12345], after: null });
    // When two board saves both fail, the newer copy waits for the next save, whichever failure comes back first.
    for (const order of [[0, 1], [1, 0]]) {
      const newest = await page.evaluate(async (order) => {
        const save = CockpitOffline.save, fails = [];
        CockpitOffline.save = () => new Promise((_, reject) => fails.push(() => reject(new Error("disk full"))));
        try {
          boardToSave = { board: ui.state, readAt: 1000 };
          saveBoard();
          boardToSave = { board: ui.state, readAt: 2000 };
          saveBoard();
          for (const which of order) {
            fails[which]();
            await new Promise((resolve) => setTimeout(resolve));
          }
          return boardToSave?.readAt;
        } finally { CockpitOffline.save = save; boardToSave = null; }
      }, order);
      assert.equal(newest, 2000, `failures in order ${order}`);
    }
    await page.evaluate(async () => {
      await CockpitOffline.save("/api/example/counter", { score: 0 }, Date.now());
    });
    await context.setOffline(true);
    for (const path of ["/api/example/secret/now", "/api/example/log?limit=99"]) {
      const message = await page.evaluate((path) => CockpitOffline.read(path, () => new Promise(() => {})).then(() => "unexpected success", (error) => error.message), path);
      assert.match(message, /Connect to Cockpit/);
    }
    const receipts = await page.evaluate(async () => [await CockpitOffline.write("/api/example/counter/value", { score: 1 }), await CockpitOffline.write("/api/example/counter/value", { score: 2 })]);
    assert.notEqual(receipts[0].action, receipts[1].action);
    assert.equal(await page.evaluate(async () => (await CockpitOffline.peek("/api/example/counter")).data.score), 2);
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => CockpitOffline.status().pending === 2);
    await adapter(page);
    await page.evaluate(() => {
      let calls = 0;
      window.beforeAckRead = CockpitOffline.readFresh("/api/example/counter", () => ++calls === 1
        ? new Promise((resolve) => { window.releaseBeforeAckRead = resolve; }) : Promise.resolve({ score: 1 }));
    });
    assert.equal(await page.evaluate(async () => (await CockpitOffline.peek("/api/example/counter")).data.score), 2);
    const quick = await page.evaluate(() => Promise.race([
      CockpitOffline.read("/api/example/counter", () => new Promise(() => {})),
      new Promise((_, reject) => setTimeout(() => reject(new Error("Cached read waited for network")), 100)),
    ]));
    assert.equal(quick.score, 2);
    await context.setOffline(false);
    await page.evaluate(() => CockpitOffline.replay());
    await page.waitForFunction(() => CockpitOffline.status().refused === 1 && CockpitOffline.status().pending === 0);
    await page.evaluate(async () => { window.releaseBeforeAckRead({ score: 0 }); await window.beforeAckRead; });
    assert.deepEqual(calls.slice(0, 2).map((entry) => entry.action), receipts.map((entry) => entry.action));
    const refused = await page.evaluate(() => CockpitOffline.status().failures[0]);
    await page.evaluate((id) => CockpitOffline.discard(id), refused.id);
    assert.equal(await page.evaluate(async () => (await CockpitOffline.peek("/api/example/counter")).data.score), 1, "Accepting the first edit must not commit the later refused projection");
    mode = "malformed";
    const third = await page.evaluate(() => CockpitOffline.write("/api/example/counter/value", { score: 3 }));
    await page.waitForFunction(() => CockpitOffline.status().sendError?.includes("incomplete"));
    assert.equal(await page.evaluate(() => CockpitOffline.status().pending), 1);
    // A reply that does not confirm the edit is the server's, not this device's storage, and the note says so.
    mode = "unconfirmed";
    await page.evaluate(() => CockpitOffline.replay());
    await page.waitForFunction(() => CockpitOffline.status().sendError?.includes("did not confirm"));
    await page.waitForFunction(() => document.getElementById("offline-announcement").textContent.includes("did not confirm"));
    const unconfirmed = await page.evaluate(() => ({ note: document.getElementById("offline-announcement").textContent, error: CockpitOffline.status().error }));
    assert.match(unconfirmed.note, /Sending saved edits: Example did not confirm the saved edit; it will be checked again/);
    assert.doesNotMatch(unconfirmed.note, /Device storage/);
    assert.equal(unconfirmed.error, null);
    // Another tab sends the edit; once it leaves the shared queue, this tab's warning goes too, and this tab hears that
    // Cockpit took it.
    await page.evaluate(() => { window.sentElsewhere = []; addEventListener("cockpit:offline-sent", (event) => window.sentElsewhere.push(event.detail.id)); });
    const other = await context.newPage();
    await other.route("**/api/example/queue", async (route) => {
      calls.push({ action: route.request().headers()["x-cockpit-action"], body: route.request().postDataJSON() });
      await route.fulfill({ json: { ok: true } });
    });
    await other.goto(info.origin);
    await other.waitForFunction(() => Boolean(ui.state) && CockpitOffline.status().shellReady);
    await adapter(other);
    await other.evaluate(() => CockpitOffline.replay());
    await other.waitForFunction(() => CockpitOffline.status().pending === 0);
    await page.waitForFunction(() => CockpitOffline.status().pending === 0 && CockpitOffline.status().sendError === null);
    await page.waitForFunction(() => window.sentElsewhere.length === 1);
    await other.close();
    mode = "ok";
    assert.deepEqual(calls.slice(-3).map((entry) => entry.action), [third.action, third.action, third.action]);
    console.log("pass: cached reads, secret stripping, reload-surviving ordered edits, refusal/discard isolation and truncated-ACK retry, with an unconfirmed reply worded apart from storage");
    // Drain any earlier replay before saving the next edit, so it cannot send using an already verified sign-in.
    await context.setOffline(true);
    await page.evaluate(() => {
      return navigator.locks.request(`cockpit-offline-${CockpitOffline.user}`, () => {});
    });
    await page.evaluate(() => {
      window.replayTimeoutTest = { fetch: window.fetch.bind(window), timeout: AbortSignal.timeout, mode: "principal", principalAborts: 0, postAborts: [] };
      AbortSignal.timeout = (ms) => window.replayTimeoutTest.timeout(ms === 30000 ? 50 : ms);
      window.fetch = (input, options) => {
        const test = window.replayTimeoutTest, path = new URL(input instanceof Request ? input.url : input, location.href).pathname;
        const hold = (timedOut) => new Promise((_, reject) => {
          options.signal.addEventListener("abort", () => {
            if (options.signal.reason.name === "TimeoutError") timedOut();
            reject(options.signal.reason);
          }, { once: true });
        });
        if (path === "/api/offline/session") {
          if (test.mode === "principal") return hold(() => test.principalAborts++);
          return Promise.resolve(Response.json({ user: CockpitOffline.user, until: CockpitOffline.until }));
        }
        if (path === "/api/example/queue" && test.mode === "post") return hold(() => test.postAborts.push(options.headers["x-cockpit-action"]));
        return test.fetch(input, options);
      };
    });
    const fourth = await page.evaluate(() => CockpitOffline.write("/api/example/counter/value", { score: 4 }));
    await context.setOffline(false);
    await page.waitForFunction(() => window.replayTimeoutTest.principalAborts > 0 && !CockpitOffline.status().replaying);
    assert.equal(await page.evaluate(() => CockpitOffline.status().pending), 1);
    await page.evaluate(async () => { window.replayTimeoutTest.mode = "post"; await CockpitOffline.replay(); });
    await page.waitForFunction(() => window.replayTimeoutTest.postAborts.length > 0 && !CockpitOffline.status().replaying);
    assert.equal(await page.evaluate(() => CockpitOffline.status().pending), 1);
    assert.equal(await page.evaluate(() => CockpitOffline.status().refused), 0);
    assert.ok(await page.evaluate((id) => window.replayTimeoutTest.postAborts.every((action) => action === id), fourth.action));
    await page.evaluate(() => { window.fetch = window.replayTimeoutTest.fetch; AbortSignal.timeout = window.replayTimeoutTest.timeout; });
    await page.evaluate(() => CockpitOffline.replay());
    await page.waitForFunction(() => CockpitOffline.status().pending === 0);
    assert.equal(calls.at(-1).action, fourth.action);
    console.log("pass: principal and queued POST deadlines retain the edit and retry its stable action id");
    await context.setOffline(true);
    await page.evaluate(() => localStorage.setItem("cockpit.local-secret", "synthetic-local-credential"));
    await page.locator('form[action="/auth/sign-out"]').evaluate((form) => form.requestSubmit());
    await page.waitForURL(info.origin + "/");
    await page.waitForFunction(() => !window.CockpitOffline);
    assert.match(await page.locator("body").innerText(), /signed in and connected/);
    assert.equal(await page.evaluate(async () => (await caches.keys()).some((name) => name.startsWith("cockpit-shell-v1-"))), false);
    assert.equal(await page.evaluate(() => localStorage.getItem("cockpit.offline-sign-out")), "1");
    assert.equal(await page.evaluate(() => localStorage.getItem("cockpit.local-secret")), "synthetic-local-credential");
    console.log("pass: explicit offline sign-out clears saved shell and personal storage before navigation");
    await context.setOffline(false);
    await page.goto(info.origin);
    await page.getByRole("heading", { name: "Signed out" }).waitFor();
    assert.equal(await page.evaluate(() => localStorage.getItem("cockpit.offline-sign-out")), null);
    assert.equal(await page.evaluate(() => localStorage.getItem("cockpit.local-secret")), null);
    assert.ok(!(await context.cookies()).some((cookie) => cookie.name === info.name));
    console.log("pass: reconnecting after offline sign-out clears the server cookie before reopening the account");
  } finally { await context.close(); await browser.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
