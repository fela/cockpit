// When the picked task in the list at the left goes to Busy and the task below it takes the pick, the move reads as
// one step (SPEC UI-96). On a synthetic database, at 1440 px, after Send on the picked task, with Busy folded and open:
// - the picked task flies off toward Busy as a small copy that fades out;
// - the highlight bar holds on the emptied place, then steps down onto the next task, which is picked; until then the
//   next task shows no pick of its own, also when a redraw (as the server's answer brings) draws it anew;
// - the tasks below hold still until the step is done, then climb into the gap together with the bar;
// - at the end the next task is picked in place, the sent task's row is in Busy, and no copies are left;
// - picking another task before the bar lands removes the bar at once and leaves only that task picked;
// - with reduced motion none of this plays;
// - no page errors.
// Saves slowed-down frames, light and dark, in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/busy_pick_step.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const AGENT_TOKEN = "t".repeat(40);
const SESSION = "22222222-2222-4222-8222-222222222222";
const TITLES = ["Backup schedule", "Export format", "Reminder sounds", "Share sheet"];

async function main() {
  const work = workFolder("cockpit-busy-pick-");
  const server = spawn(path.join(__dirname, "..", "..", ".venv", "bin", "python"), [path.join(__dirname, "serve_preview.py"), work],
    { stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const user = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    const agent = { authorization: `Bearer ${AGENT_TOKEN}`, "x-cockpit-as": "busy-pick-test", "content-type": "application/json" };
    const call = async (method, url, headers, body) => {
      const response = await fetch(`${info.origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
      const text = await response.text();
      if (!response.ok) throw new Error(`${method} ${url}: HTTP ${response.status}: ${text}`);
      return JSON.parse(text);
    };
    // The fixture database's open steps are snoozed, so this run's steps fill the queue.
    const initial = await call("GET", "/api/state", user);
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => call("POST", `/api/steps/${step.id}/snooze`, user, { until: "2099-01-01T08:00:00Z" })));
    // Each round sends the queue's first task; it gets four fresh tasks so the picked one always has three below it.
    let round = 0;
    let leftovers = [];
    const seed = async () => {
      round += 1;
      await Promise.all(leftovers.map((step) => call("POST", `/api/steps/${step}/snooze`, user, { until: "2099-01-01T08:00:00Z" })));
      const made = [];
      for (const [index, title] of TITLES.entries()) {
        const key = `note:busy-pick-${round}-${index}-${Date.now()}`;
        const id = (await call("PUT", "/api/items", agent, { key, title: `${title} ${round}`, stage: "building", priority: "urgent", sessions: [SESSION] })).id;
        const step = (await call("POST", "/api/steps", agent, { item_key: key, need: "decide:pick", ask: `Decide ${title}`, score: 100 - index, session_id: SESSION })).step;
        made.push({ id, step: step.id });
      }
      leftovers = made.slice(1).map((one) => one.step);
      return made;
    };

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 2 });
    await context.setExtraHTTPHeaders({ cookie: user.cookie });
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${info.origin}/`);
    await page.locator("#sidebar .sidebar-groups").waitFor({ timeout: 60000 });

    // Seeds four tasks, picks the first, sets Busy folded or open, and returns the four rows' tops before Send.
    const ready = async (busyOpen) => {
      const made = await seed();
      await page.waitForFunction((ids) => ids.every((id) => document.querySelector(`#sidebar li.side-item[data-item="${id}"]`)), made.map((one) => one.id), { timeout: 20000 });
      await page.evaluate((id) => selectItem(id), made[0].id);
      await page.waitForFunction((id) => document.querySelector(`#sidebar li.side-item.sel[data-item="${id}"]`), made[0].id);
      await page.locator("#sidebar .sidebar-group.busy").evaluate((el, want) => {
        if (el.open !== want) el.querySelector(":scope > summary .sidebar-group-name").click();
      }, busyOpen);
      await sleep(900);
      const tops = await page.evaluate((ids) => ids.map((id) => document.querySelector(`#sidebar li.side-item[data-item="${id}"]`).getBoundingClientRect().top), made.map((one) => one.id));
      return { made, tops };
    };
    const send = async (step) => {
      const card = page.locator(`#next [data-step="${step}"]`).first();
      await card.locator(`textarea[data-key="msg:step:${step}"]`).fill("Go ahead");
      await card.locator(".composer:not(.feedback-box) button.send").first().click();
    };
    // Records every animation frame for two seconds: the second and third rows' tops, the bar's top, the flying
    // copy's top and opacity, and which row is picked. Times are the bar animation's own clock, so a slow frame after
    // Send, which starts every animation late, does not shift them.
    const record = (ids) => page.evaluate((ids) => new Promise((resolve) => {
      const frames = [];
      const start = performance.now();
      let redrawn = false;
      const top = (el) => (el ? el.getBoundingClientRect().top : null);
      const row = (id) => document.querySelector(`#sidebar .sidebar-groups li.side-item[data-item="${id}"]:not(.motion-ghost)`);
      const tick = () => {
        const ghost = document.querySelector("#sidebar .motion-pick-ghost");
        const bar = document.querySelector("#sidebar .motion-pick-bar");
        const clock = bar?.getAnimations()[0]?.currentTime;
        frames.push({
          t: clock ?? null,
          second: top(row(ids[1])), third: top(row(ids[2])),
          bar: top(document.querySelector("#sidebar .motion-pick-bar")),
          ghost: top(ghost), ghostOpacity: ghost ? Number(getComputedStyle(ghost).opacity) : null,
          secondPicked: Boolean(row(ids[1])?.classList.contains("sel")),
          secondColour: row(ids[1]) ? getComputedStyle(row(ids[1]).querySelector(".side-row")).backgroundColor : null,
        });
        frames[frames.length - 1].at = performance.now();
        const shown = frames.find((frame) => frame.bar !== null);
        // A redraw mid-pick, as when the server confirms the Send, draws the rows anew under the moving bar.
        if (shown && !redrawn && performance.now() > shown.at + 100) { redrawn = true; render(false); }
        const until = shown ? shown.at + 1800 : start + 6000;
        if (performance.now() < until) requestAnimationFrame(tick);
        else resolve(frames);
      };
      requestAnimationFrame(tick);
    }), ids);

    for (const busyOpen of [false, true]) {
      const label = busyOpen ? "Busy open" : "Busy folded";
      const { made, tops } = await ready(busyOpen);
      const recording = record(made.map((one) => one.id));
      await send(made[0].step);
      const all = await recording;
      const first = all.findIndex((frame) => frame.bar !== null);
      check(`${label}: the highlight bar shows when the picked task leaves`, first >= 0, "no .motion-pick-bar in any frame");
      if (first < 0) continue;
      const frames = all.slice(first);
      const near = (a, b) => a !== null && Math.abs(a - b) < 2;
      const during = (from, to) => frames.filter((frame) => frame.t !== null && frame.t >= from && frame.t <= to);
      check(`${label}: the bar starts on the emptied place`, near(frames[0].bar, tops[0]), `bar at ${frames[0].bar}, picked row was at ${tops[0]}`);
      const held = during(0, 600);
      check(`${label}: the tasks below hold still for the first 600 ms`,
        held.length > 0 && held.every((frame) => near(frame.second, tops[1]) && near(frame.third, tops[2])),
        JSON.stringify(held.filter((frame) => !near(frame.second, tops[1]) || !near(frame.third, tops[2])).slice(0, 3)));
      const early = during(0, 500);
      check(`${label}: the next task shows no pick of its own until the bar reaches it, through a redraw`,
        early.length > 0 && early.every((frame) => frame.secondColour === "rgba(0, 0, 0, 0)" && !frame.secondPicked),
        JSON.stringify(early.filter((frame) => frame.secondColour !== "rgba(0, 0, 0, 0)" || frame.secondPicked).slice(0, 2)));
      const stepped = during(640, 700);
      check(`${label}: the bar steps down onto the next task before the climb`,
        stepped.length > 0 && stepped.every((frame) => near(frame.bar, tops[1])), JSON.stringify(stepped.slice(0, 3)));
      check(`${label}: the next task is picked by the time the bar lands`,
        stepped.length > 0 && stepped.every((frame) => frame.secondPicked), JSON.stringify(stepped.slice(0, 3)));
      const climbing = during(780, 900);
      check(`${label}: the tasks below climb together with the bar`,
        climbing.some((frame) => frame.second < tops[1] - 2 && frame.second > tops[0] + 2)
          && climbing.length > 0 && climbing.every((frame) => near(frame.bar, frame.second)),
        JSON.stringify(climbing.slice(0, 3)));
      const ghosts = frames.filter((frame) => frame.ghost !== null);
      check(`${label}: a copy of the sent task flies down and fades out`,
        ghosts.length > 1 && ghosts[ghosts.length - 1].ghost > ghosts[0].ghost + 20 && ghosts[ghosts.length - 1].ghostOpacity < 0.5,
        JSON.stringify(ghosts.slice(-2)));
      const last = frames[frames.length - 1];
      check(`${label}: the next task ends picked in the sent task's place`,
        near(last.second, tops[0]) && near(last.third, tops[1]) && last.secondPicked, JSON.stringify(last));
      const leftovers = await page.locator("#sidebar .motion-pick-bar, #sidebar .motion-pick-ghost, #sidebar li.motion-picking").count();
      check(`${label}: no bar, copy or picking mark is left`, leftovers === 0, `${leftovers} left`);
      const inBusy = await page.locator(`#sidebar .sidebar-group.busy li.side-item[data-item="${made[0].id}"]`).count();
      check(`${label}: the sent task's row is in Busy`, inBusy === 1, `${inBusy} rows`);
    }

    // Picking another task before the bar lands ends the step at once: no bar stays, and only that task is picked.
    {
      const { made } = await ready(false);
      await send(made[0].step);
      await page.locator("#sidebar .motion-pick-bar").waitFor();
      await page.evaluate((id) => selectItem(id), made[2].id);
      const picks = () => page.evaluate(() => ({
        bars: document.querySelectorAll("#sidebar .motion-pick-bar").length,
        picking: document.querySelectorAll("#sidebar li.motion-picking").length,
        sel: [...document.querySelectorAll("#sidebar li.side-item.sel[data-item]")].map((li) => li.dataset.item),
      }));
      await sleep(150);
      const soon = await picks();
      check("picking another task mid-step removes the bar at once", soon.bars === 0 && soon.picking === 0, JSON.stringify(soon));
      await sleep(1200);
      const later = await picks();
      check("after an interrupted step only the task picked is lit", later.sel.length === 1 && later.sel[0] === String(made[2].id), JSON.stringify(later));
    }

    // Slowed frames for a look: one mid-step, one mid-climb, light and dark.
    const cdp = await context.newCDPSession(page);
    for (const scheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: scheme });
      const { made } = await ready(false);
      await cdp.send("Animation.enable");
      await cdp.send("Animation.setPlaybackRate", { playbackRate: 0.1 });
      await send(made[0].step);
      await page.locator("#sidebar .motion-pick-bar").waitFor();
      const shoot = async (name) => {
        const box = await page.locator("#sidebar").boundingBox();
        await page.screenshot({ path: path.join(work, `${name}-${scheme}.png`), clip: { x: box.x, y: box.y, width: box.width, height: 420 } });
      };
      await sleep(1500);
      await shoot("pick-fly");
      await sleep(3500);
      await shoot("pick-step");
      await sleep(2500);
      await shoot("pick-climb");
      await cdp.send("Animation.setPlaybackRate", { playbackRate: 1 });
      await sleep(1500);
    }
    await page.emulateMedia({ colorScheme: "light" });

    await page.emulateMedia({ reducedMotion: "reduce" });
    {
      const { made } = await ready(false);
      const recording = record(made.map((one) => one.id));
      await send(made[0].step);
      const frames = await recording;
      check("with reduced motion, no bar or flying copy plays", frames.every((frame) => frame.bar === null && frame.ghost === null),
        JSON.stringify(frames.find((frame) => frame.bar !== null || frame.ghost !== null)));
    }
    check("no page errors", errors.length === 0, errors.join(" | "));
    console.error(`  screenshots in ${work}`);
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failedChecks = results.filter((result) => !result.ok);
  console.error(failedChecks.length ? `${failedChecks.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failedChecks.length ? 1 : 0;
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
