// A timer press goes through a connection that is not back yet.
// Checks, at phone width:
// A pause is the page's own (idle, or another item shown; the card has no Pause since VIEW-29).
// A play is tried twice at most, and only online (app.js `apiStart`); a pause waits until Cockpit has it.
// - a play whose first request fails to connect shows at once, reaches Cockpit on the second, and shows no failure;
// - a play pressed offline fails at once with "Timer not started", goes back, is not sent and is not logged;
// - a play Cockpit never receives shows "Timer start not confirmed" after its two tries, goes back and is logged;
// - a pause still offline a minute after it was made shows as waiting, reaches Cockpit once online, and stops the timer
//   when it was pressed; a play made behind it is given up unsent, shows "Timer not started" with Start now, and
//   Start now starts it;
// - a pause Cockpit refuses shows "Timer not paused" with a Pause button, which pauses it;
// - a pause held offline while another page paused and started the step again moves the other page's pause back to its
//   press and leaves the new timer running.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
// A run takes about two minutes.
//
// Usage, from the checkout: node tests/browser/timer_retry.cjs

"use strict";

const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
// The harness's agent token and second fake session (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "timer-test", "content-type": "application/json" };

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-timer-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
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
    const serverTimer = async () => ((await user("GET", "/api/state")).timer || {}).step_id || null;
    // Waits up to `ms` for Cockpit's running timer to be `want` (a step id, or null).
    const timerBecomes = async (want, ms) => {
      const end = Date.now() + ms;
      let now = await serverTimer();
      while (now !== want && Date.now() < end) {
        await sleep(250);
        now = await serverTimer();
      }
      return now;
    };

    // The fixture database's open steps are snoozed, so this run's two steps take the user's places.
    const initial = await user("GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
    const run = Date.now();
    const steps = {};
    for (const name of ["one", "two"]) {
      await agent("PUT", "/api/items", { key: `note:timer-${run}-${name}`, title: `Timer test: ${name}`, priority: "urgent" });
      const answer = await agent("POST", "/api/steps", {
        item_key: `note:timer-${run}-${name}`, need: `timer-${name}-${run}`, ask: `Timer test: ${name}`, score: 100,
        body: "Timer test body: the overlay over it is the timer's play.", session_id: SESSION_B,
      });
      steps[name] = answer.step.id;
    }

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    // Every toast the page shows, in order.
    await context.addInitScript(() => {
      window.__toasts = [];
      addEventListener("DOMContentLoaded", () => {
        const el = document.getElementById("toast");
        new MutationObserver(() => { if (!el.hidden) window.__toasts.push(el.textContent); }).observe(el, { childList: true, subtree: true, attributes: true });
      });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const reports = [];
    page.on("request", (request) => {
      if (request.url().endsWith("/api/page-errors") && request.method() === "POST") reports.push(JSON.parse(request.postData()).message);
    });
    await page.goto(`${info.origin}/`);
    // The card shows Next up's item; step one is the step on it.
    const shownId = Number(await page.locator("#next .next-card[data-step]").getAttribute("data-step"));
    if (shownId === steps.two) [steps.one, steps.two] = [steps.two, steps.one];
    else if (shownId !== steps.one) throw new Error(`the card shows step ${shownId}, not one of this run's`);
    const card = (id) => page.locator(`#next .next-card[data-step="${id}"]`);
    // The page starts Next up's timer itself on the user's first input; marked as started already, it leaves the
    // starts to this test's presses, so the press that opens the menu does not start it before Start the timer.
    await page.evaluate((id) => { ui.autoStarted = id; }, steps.one);
    // Start the timer is in the card's ⋯ menu (VIEW-29). Step two is another item's, which the card does not show, and
    // showing it would stop step one's timer itself (TRACK-8), so its plays go through the call the menu makes.
    const play = async (id) => {
      if (!(await card(id).count())) return page.evaluate((stepId) => { void setTimer(stepId, true); }, id);
      await card(id).locator(".step-menu > summary").click();
      await card(id).locator('.step-menu [data-timer="start"]').click();
    };
    // The card has no Pause (VIEW-29): the page pauses a step itself, when the user goes idle or moves to another
    // step, through the same call; like a press, it returns once the page has made it, not when Cockpit answers.
    const pause = (id) => page.evaluate((stepId) => { void setTimer(stepId, false); }, id);
    // The card's ⋯ menu shows its step's running timer; for step two, off the card, the timer the page draws.
    const runningOn = async (id) => (await card(id).count())
      ? card(id).locator('.step-menu [data-timer="running"]').count().then((n) => n > 0)
      : page.evaluate((stepId) => (drawn(ui.state).timer || {}).step_id === stepId, id);
    const toasts = () => page.evaluate(() => window.__toasts.slice());
    const failed = async () => (await toasts()).filter((text) => /^Timer (start )?not /.test(text));

    // 1. The first try fails to connect, as on a phone whose connection is not back yet; the second, half a second
    // later, reaches Cockpit.
    let refusedStarts = 0;
    await page.route("**/timer/start", (route) => {
      if (refusedStarts < 1) { refusedStarts += 1; return route.abort("internetdisconnected"); }
      return route.continue();
    });
    await play(steps.one);
    await sleep(300);
    check("a play shows at once while its first try fails", await runningOn(steps.one), "the step shows no running timer");
    const afterRetry = await timerBecomes(steps.one, 15e3);
    check("the second try reaches Cockpit", afterRetry === steps.one, `Cockpit's timer is on ${afterRetry}`);
    check("the failed try made one request", refusedStarts === 1, `${refusedStarts} were refused`);
    check("no failure shows", (await failed()).length === 0, (await failed()).join(" | "));
    await page.unroute("**/timer/start");

    // 2. A play pressed offline is not tried: it fails at once, goes back, and is not logged, as the device was offline.
    const reportsOffline = reports.length;
    await context.setOffline(true);
    await play(steps.two);
    await sleep(1500);
    const offlineFailed = await failed();
    check("a play pressed offline fails at once", offlineFailed.length === 1 && /^Timer not started: Connect to Cockpit/.test(offlineFailed[0]),
      offlineFailed.join(" | ") || "no failure");
    check("the offline play goes back", !(await runningOn(steps.two)), "step two still shows a running timer");
    await context.setOffline(false);
    await sleep(2000);
    check("the offline play is not sent once online", await serverTimer() === steps.one, `Cockpit's timer is on ${await serverTimer()}`);
    check("the offline play is not logged as a page error", !reports.slice(reportsOffline).some((message) => /Timer not started/.test(message)), JSON.stringify(reports));

    // 3. Cockpit never receives the play: after its two tries the failure shows, the play goes back, and it is logged.
    await page.route("**/timer/start", (route) => route.abort("connectionrefused"));
    const reportsBefore = reports.length;
    const failedBeforeRefused = (await failed()).length;
    await play(steps.two);
    await sleep(300);
    check("the play shows while it is tried", await runningOn(steps.two), "the step shows no running timer");
    const end = Date.now() + 15e3;
    while ((await failed()).length <= failedBeforeRefused && Date.now() < end) await sleep(250);
    const shown = (await failed()).slice(failedBeforeRefused);
    check("the failure shows after the two tries", shown.length === 1 && /^Timer start not confirmed: Failed to fetch/.test(shown[0]),
      shown.join(" | ") || "no failure");
    await sleep(1000);
    check("the play goes back", !(await runningOn(steps.two)), "step two still shows a running timer");
    check("Cockpit's timer stays on step one", await serverTimer() === steps.one, `Cockpit's timer is on ${await serverTimer()}`);
    check("the failure reaches the error log", reports.slice(reportsBefore).some((message) => /Timer start not confirmed: Failed to fetch/.test(message)), JSON.stringify(reports));
    await page.unroute("**/timer/start");

    // 4. Offline for over a minute after a pause: it waits, then reaches Cockpit and stops the timer at the press. A play
    // of step two made just after it waits behind the pause; once the pause lands that play is over a minute old, so it
    // is given up without a try, with Start now, which starts it.
    const failedBefore = (await failed()).length;
    await context.setOffline(true);
    await pause(steps.one);
    const pausedAt = Date.now();
    await sleep(300);
    await play(steps.two);
    await sleep(65e3);
    const waiting = await page.locator("#unsent").evaluate((el) => el.hidden ? "" : el.textContent).catch(() => "");
    check("the pause shows as waiting to send", waiting === "1 waiting to send", `the header shows "${waiting}"`);
    check("Cockpit's timer runs while the pause is offline", await serverTimer() === steps.one, `Cockpit's timer is on ${await serverTimer()}`);
    await context.setOffline(false);
    const afterPause = await timerBecomes(null, 15e3);
    check("back online, the pause reaches Cockpit", afterPause === null, `Cockpit's timer is on ${afterPause}`);
    const [pausedSpan] = spans(work, steps.one).slice(-1);
    const late = Math.abs(Date.parse(pausedSpan.ended_at) - pausedAt) / 1000;
    check("the timer stopped when the pause was pressed", pausedSpan.ended_by === "pause" && late <= 3,
      `the span ended by ${pausedSpan.ended_by} at ${pausedSpan.ended_at}, ${late} s from the press`);
    await sleep(2000);
    const queuedFailed = (await failed()).slice(failedBefore);
    check("the late pause shows no failure, and the play behind it shows as not started", queuedFailed.length === 1
      && /^Timer not started/.test(queuedFailed[0]), queuedFailed.join(" | ") || "no failure");
    check("the play behind the pause is not sent", await serverTimer() === null && !(await runningOn(steps.two)),
      `Cockpit's timer is on ${await serverTimer()}`);
    check("the page shows step one paused", !(await runningOn(steps.one)), "step one still shows a running timer");
    await page.locator("#toast .toast-action", { hasText: "Start now" }).click();
    const startedNow = await timerBecomes(steps.two, 10e3);
    check("Start now starts the timer", startedNow === steps.two, `Cockpit's timer is on ${startedNow}`);
    await pause(steps.two);
    await timerBecomes(null, 10e3);
    await sleep(1500);

    // 8. Cockpit refuses a pause: the failure offers Pause, which pauses the timer.
    await play(steps.one);
    check("step one runs once more", await timerBecomes(steps.one, 15e3) === steps.one, `Cockpit's timer is on ${await serverTimer()}`);
    await page.route("**/timer/pause", (route) => route.fulfill({ status: 500, contentType: "application/json", body: '{"detail": "test refusal"}' }));
    await pause(steps.one);
    const retry = page.locator("#toast button", { hasText: "Pause" });
    const offered = await retry.waitFor({ timeout: 10e3 }).then(() => true, () => false);
    check("a refused pause shows the failure with Pause", offered && (await failed()).some((text) => /Timer not paused/.test(text)),
      (await failed()).join(" | ") || "no failure");
    check("the refused pause goes back", await runningOn(steps.one), "step one shows no running timer");
    await page.unroute("**/timer/pause");
    if (offered) await retry.click();
    const retried = await timerBecomes(null, 15e3);
    check("Pause on the failure pauses the timer", retried === null, `Cockpit's timer is on ${retried}`);

    // 9. A pause held offline while another page pauses and starts the step again: the span that ran at the press
    // ends at the press, and the one started since runs on.
    await play(steps.one);
    check("step one runs for the last time", await timerBecomes(steps.one, 15e3) === steps.one, `Cockpit's timer is on ${await serverTimer()}`);
    await context.setOffline(true);
    await pause(steps.one);
    const heldAt = Date.now();
    await sleep(5000);
    await user("POST", `/api/steps/${steps.one}/timer/pause`);
    await user("POST", `/api/steps/${steps.one}/timer/start`);
    const elsewhere = spans(work, steps.one).length;
    const heldAnswer = page.waitForResponse(/\/timer\/pause$/, { timeout: 15e3 }).then((response) => response.status(), () => "none");
    await context.setOffline(false);
    const heldStatus = await heldAnswer;
    await sleep(1500);
    const [atPress, since] = spans(work, steps.one).slice(-2);
    const heldLate = Math.abs(Date.parse(atPress.ended_at) - heldAt) / 1000;
    check("the held pause went through", heldStatus === 200, `Cockpit answered ${heldStatus}`);
    check("the held pause ends the span that ran at the press then", atPress.ended_by === "pause" && heldLate <= 2,
      `the span ended by ${atPress.ended_by} at ${atPress.ended_at}, ${heldLate} s from the press`);
    check("the held pause leaves the timer started elsewhere running", await serverTimer() === steps.one && spans(work, steps.one).length === elsewhere
      && since.ended_at === null, `Cockpit's timer is on ${await serverTimer()}`);
    // The page draws the confirmed pause until a state asked for after it arrives (it polls every 5 s).
    const shownEnd = Date.now() + 8000;
    while (!(await runningOn(steps.one)) && Date.now() < shownEnd) await sleep(250);
    check("the page shows step one running again", await runningOn(steps.one), "step one shows no running timer");
    console.error(`  toasts: ${(await toasts()).join(" | ")}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failedChecks = results.filter((result) => !result.ok);
  console.error(failedChecks.length ? `${failedChecks.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failedChecks.length ? 1 : 0;
}

// The step's time spans in the harness's synthetic database, oldest first.
function spans(work, stepId) {
  const script = "import json, sqlite3, sys; conn = sqlite3.connect(sys.argv[1]); conn.row_factory = sqlite3.Row; "
    + "print(json.dumps([dict(r) for r in conn.execute('SELECT started_at, ended_at, ended_by FROM time_spans WHERE step_id = ? ORDER BY id', (int(sys.argv[2]),))]))";
  const out = spawnSync(PYTHON, ["-c", script, path.join(work, "cockpit.db"), String(stepId)], { encoding: "utf8" });
  if (out.status !== 0) throw new Error(`reading the spans failed: ${out.stderr}`);
  return JSON.parse(out.stdout);
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

// The harness's cookie file, once it is written and the server answers.
async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  const end = Date.now() + 60e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      const up = await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false);
      if (up) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up within 60 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
