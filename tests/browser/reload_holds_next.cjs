// A reload keeps Next up on the step the user is on (SPEC VIEW-36, NEXT-16, UI-52). On the keyboard fixture's
// database, with the seeded steps snoozed, puts one step, presses Next up's ask (which holds the step on the server),
// then a session asks for a dialog, a warning that takes Next up from any step the user is not on, and an agent puts a
// stronger step, which joins the queue above it in Cockpit's order. Next up stays on the pressed step before the
// reload and after it, though its timer stopped and the reload forgot the page's own record of the press.
//
// Starts serve_keyboard.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check
// and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/reload_holds_next.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const root = path.resolve(__dirname, "../..");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const STATE = /\/api\/state(\?|$)/;
// The fixture's session (tests/conftest.py) and agent token.
const SESSION_A = "11111111-1111-4111-8111-111111111111";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "reload-holds", "content-type": "application/json" };

async function main() {
  const work = workFolder("cockpit-reload-holds-");
  const server = spawn(path.join(root, ".venv/bin/python"), [path.join(__dirname, "serve_keyboard.py"), work],
    { cwd: root, stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const { origin, cookie } = await fixtureUp(work, server);
    const user = { cookie, origin, "content-type": "application/json" };
    const call = async (who, method, url, body) => {
      const response = await fetch(`${origin}${url}`, { method, headers: who, body: body === undefined ? undefined : JSON.stringify(body) });
      if (!response.ok) throw new Error(`${method} ${url}: HTTP ${response.status} ${await response.text()}`);
      return response.json();
    };
    const initial = await call(user, "GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) =>
      call(user, "POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
    const key = `note:reload-holds-${Date.now()}`;
    await call(AGENT, "PUT", "/api/items", { key, title: "Export fix", stage: "building", sessions: [SESSION_A] });
    const step = (await call(AGENT, "POST", "/api/steps", { item_key: key, need: "n0", ask: "Read the export result",
      session_id: SESSION_A, score: 60 })).step;

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${origin}/`);
    await page.locator(`#next [data-step="${step.id}"]`).waitFor();

    const held = page.waitForResponse((response) => response.url().endsWith(`/api/steps/${step.id}/hold`));
    await page.locator("#next .ask").click();
    check("pressing Next up's ask holds its step on the server", (await (await held).json()).held === true, "not held");
    // The user stops the step's timer, as stepping away does: the step stays the one they are on.
    await page.waitForFunction((id) => ui.state.timer && ui.state.timer.step_id === id && ui.state.timer.started_at, step.id, { timeout: 20e3 });
    await call(user, "POST", `/api/steps/${step.id}/timer/pause`, { ago_ms: 0 });

    const asked = await call(AGENT, "POST", "/api/permissions/requests", { kind: "asked", session_id: SESSION_A, cwd: work,
      tool_name: "Bash", tool_input: { command: "cat reminders/weekly.txt", description: "Read the reminder draft" },
      tool_use_id: "", reason: "" });
    const dialogRow = `#sidebar li.warn-row[data-request="${asked.id}"]`;
    await page.locator(dialogRow).waitFor({ state: "attached", timeout: 20e3 });
    await page.waitForFunction(() => !ui.state.timer || !ui.state.timer.started_at, null, { timeout: 20e3 });
    const strongKey = `note:reload-strong-${Date.now()}`;
    await call(AGENT, "PUT", "/api/items", { key: strongKey, title: "Billing alert", stage: "building", sessions: [SESSION_A] });
    const strong = (await call(AGENT, "POST", "/api/steps", { item_key: strongKey, need: "n0", ask: "Check the billing alert",
      session_id: SESSION_A, score: 90 })).step;
    await page.waitForFunction((id) => ui.state.queue.some((one) => one.id === id), strong.id, { timeout: 20e3 });
    const shown = () => page.evaluate(() => ({ step: ui.next ? ui.next.id : null, warning: ui.shownWarning }));
    const before = await shown();
    check("before the reload, Next up stays on the pressed step while the dialog waits", before.step === step.id && !before.warning,
      JSON.stringify(before));

    await page.reload();
    await page.locator(dialogRow).waitFor({ state: "attached" });
    await sleep(1000);
    const after = await shown();
    const order = (await call(user, "GET", "/api/state")).queue.map((one) => one.id);
    check("Cockpit's order puts the stronger step first", order[0] === strong.id && order.includes(step.id), JSON.stringify(order));
    check("after the reload, Next up still shows the pressed step, not the dialog", after.step === step.id && !after.warning,
      JSON.stringify(after));
    await page.screenshot({ path: path.join(work, "after-reload.png") });

    // A reload draws the board the page saved last before the server answers. With nothing changed since, the server's
    // state matches the saved copy, and the page draws it only once. The copy leaves out the session's request and the
    // timer, so the server's own state here always differs from it: after this reload, the server's answers are the
    // copy itself, taken once the page has drawn it, and the dialog does not show.
    let copy = null;
    const sameBoard = async (route) => {
      // The page before the reload asks only for changes since its last read.
      if (route.request().headers()["x-cockpit-since"]) { await route.continue(); return; }
      copy ??= page.waitForFunction(() => typeof ui !== "undefined" && ui.savedState, null, { timeout: 20e3 })
        .then(() => page.evaluate(async () => (await window.CockpitOffline.peek("/api/state")).data));
      await route.fulfill({ json: { ...await copy, now: new Date().toISOString() } });
    };
    await page.route(STATE, sameBoard);
    await page.reload();
    await page.waitForFunction(() => !ui.savedState, null, { timeout: 20e3 });
    await sleep(1000);
    const again = await shown();
    await page.unroute(STATE, sameBoard);
    check("a second reload with nothing changed keeps the pressed step", again.step === step.id && !again.warning, JSON.stringify(again));

    // The user starts the step's timer again: the saved copy then shows it running, below the stronger step.
    await call(user, "POST", `/api/steps/${step.id}/timer/start`, { press: "reload-holds-1" });
    await page.waitForFunction((id) => ui.state.timer && ui.state.timer.step_id === id && ui.state.timer.started_at, step.id, { timeout: 20e3 });
    await page.waitForFunction(async (id) => {
      const saved = await window.CockpitOffline.peek("/api/state");
      const one = saved && saved.data.queue.find((each) => each.id === id);
      return Boolean(one && one.timer && one.timer.started_at);
    }, step.id, { timeout: 60e3, polling: 500 });
    await page.reload();
    await page.locator(dialogRow).waitFor({ state: "attached" });
    await sleep(1000);
    const running = await shown();
    check("a reload with the step's timer running keeps the pressed step", running.step === step.id && !running.warning,
      JSON.stringify(running));

    check("the page logged no error", errors.length === 0, errors.join(" | "));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok).length;
  console.error(`${results.length - failed}/${results.length} checks passed`);
  if (failed) process.exitCode = 1;
}

async function fixtureUp(work, server) {
  const runtime = path.join(work, "runtime.json");
  const end = Date.now() + 120e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_keyboard.py exited with ${server.exitCode}`);
    if (fs.existsSync(runtime)) {
      const info = JSON.parse(fs.readFileSync(runtime, "utf8"));
      if (await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false)) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_keyboard.py did not come up within 120 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
