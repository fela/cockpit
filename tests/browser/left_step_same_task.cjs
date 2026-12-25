// A step that leaves the queue while the user holds it on the card (SPEC NEXT-70, NEXT-28). Checks, at 1280 and
// 390 px:
// - an agent closing the card's step shows it as "Left your queue" on the card;
// - when the task gets a new open step, the card shows that step, with the user's draft moved into its box, and a
//   message sent there goes to the open step;
// - when the user is still typing in the closed step's box, Send sends nothing and shows the open step with the words;
//   Send there then goes to the open step.
// Saves screenshots of the card before and after in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/left_step_same_task.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
// The harness's agent token and second fake session (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const TOKEN = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "left-step-test" };

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("left-step-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const cookie = { cookie: `${info.name}=${info.value}`, origin: info.origin };
    const agent = (method, url, body) => call(info.origin, { ...TOKEN, "content-type": "application/json" }, method, url, JSON.stringify(body));
    const user = (method, url, body) => call(info.origin, { ...cookie, "content-type": "application/json" }, method, url,
      body === undefined ? undefined : JSON.stringify(body));
    // The fixture database's open steps are snoozed, so this run's steps make the queue.
    const initial = await user("GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));

    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const [width, height] of [[1280, 900], [390, 844]]) {
      const at = `${width} px`;
      const run = `${width}-${Date.now()}`;
      const put = async (slug, title, score) => {
        const key = `note:${slug}-${run}`;
        const item = await agent("PUT", "/api/items", { key, title, project: "tasks", priority: "urgent" });
        return { item, step: await ask(key, slug, title, score) };
      };
      const ask = async (key, need, title, score) => (await agent("POST", "/api/steps", {
        item_key: key, need: `${need}-${run}`, ask: `${title}?`, score, session_id: SESSION_B, body: "Say yes or no.",
      })).step.id;
      const report = await put("report", "Check the report", 100);
      const other = await put("export", "Check the export", 90);

      const context = await browser.newContext({ viewport: { width, height } });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      page.setDefaultTimeout(30e3);
      await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click()
        .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
      await page.addLocatorHandler(page.locator("#idle-veil:popover-open"), async () => {
        await page.mouse.move(10, 10);
        await page.mouse.move(20, 20);
      }, { noWaitAfter: true });
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      const card = (id) => page.locator(`#next [data-step="${id}"]`).first();
      await card(report.step).waitFor();

      // The user writes in the card's box and leaves it; then the agent closes the step.
      const box = card(report.step).locator(`textarea[data-key="msg:step:${report.step}"]`);
      await box.fill("did that");
      await card(report.step).locator('input[type="file"]').first()
        .setInputFiles({ name: "report-notes.txt", mimeType: "text/plain", buffer: Buffer.from("done\n") });
      await box.blur();
      await page.waitForFunction((id) => ui.held.has(id), report.step);
      await agent("POST", `/api/steps/${report.step}/done`, { note: "Done elsewhere" });
      const leftNote = card(report.step).locator(".left-note");
      await leftNote.waitFor({ timeout: 15e3 }).catch(() => {});
      check(`${at}: the closed step shows on the card as left`, await leftNote.count() === 1, `${await leftNote.count()} notes`);
      await page.locator("#next").screenshot({ path: path.join(work, `left-${width}.png`) });

      // The session asks the next thing on the same task.
      const share = await ask(report.item.key, "share", "Share the report", 40);
      const next = card(share);
      await next.waitFor({ timeout: 15e3 }).catch(() => {});
      check(`${at}: the card shows the task's open step`, await next.count() === 1 && await card(report.step).count() === 0,
        `${await next.count()} open, ${await card(report.step).count()} closed`);
      const moved = next.locator(`textarea[data-key="msg:step:${share}"]`);
      check(`${at}: the draft moved to the open step's box`, await moved.inputValue().catch(() => "") === "did that",
        JSON.stringify(await moved.inputValue().catch(() => null)));
      const chips = await next.locator(`[data-staged="msg:step:${share}"] .file-chip-name`).allTextContents();
      check(`${at}: the staged file moved to the open step's box`, chips.join() === "report-notes.txt", JSON.stringify(chips));
      await page.locator("#next").screenshot({ path: path.join(work, `open-${width}.png`) });
      // A queued step's Send hands the step off with the words.
      const sentTo = async (press) => {
        const posted = page.waitForRequest((request) => request.method() === "POST"
          && (/\/api\/messages$/.test(request.url()) || /\/api\/steps\/\d+\/hand-off$/.test(request.url())), { timeout: 3e3 });
        await press();
        return posted.then((request) => request.url().match(/\/api\/steps\/(\d+)\/hand-off$/)?.[1]
          ?? String(request.postDataJSON().target?.step_id), () => "nothing");
      };
      const first = await sentTo(() => next.locator("button.send").first().click());
      check(`${at}: the words go to the open step`, first === String(share), first);

      // The user is still typing in the box when the agent closes the step and asks again on the same task.
      await card(other.step).waitFor();
      const typing = card(other.step).locator(`textarea[data-key="msg:step:${other.step}"]`);
      await typing.fill("yes");
      await page.waitForFunction((id) => ui.held.has(id), other.step);
      // Typing starts the user's timer, and an agent's close waits while it runs: the timer stops first, as when the
      // user pauses, and the box keeps the focus.
      const timed = (await user("GET", "/api/state")).timer;
      if (timed) await user("POST", `/api/steps/${timed.step_id}/timer/pause`);
      const closed = await agent("POST", `/api/steps/${other.step}/done`, { note: "Done elsewhere" });
      check(`${at}: the agent's close goes through`, !JSON.stringify(closed).includes("wait"), JSON.stringify(closed));
      const kept = await page.waitForFunction((id) => ui.left.has(id), other.step, { timeout: 15e3 }).then(() => true, () => false);
      check(`${at}: the step the user is typing in stays on the card as left`, kept, JSON.stringify(await page.evaluate((id) => ({
        held: [...ui.held.keys()], left: [...ui.left.keys()], selected: selectedItem(), draft: ui.drafts.get(`msg:step:${id}`),
        focus: document.activeElement?.dataset?.key, shown: [...document.querySelectorAll("#next [data-step]")].map((one) => one.dataset.step),
      }), other.step)));
      const confirm = await ask(other.item.key, "confirm", "Confirm the export", 30);
      await page.waitForFunction((id) => typeof stepOnPage === "function" && stepOnPage(id), confirm, { timeout: 15e3 });
      const early = await sentTo(() => typing.press("Control+Enter"));
      check(`${at}: Send on the closed step sends nothing`, early === "nothing", early);
      const shown = card(confirm).locator(`textarea[data-key="msg:step:${confirm}"]`);
      await shown.waitFor({ timeout: 5e3 }).catch(() => {});
      check(`${at}: Send shows the open step with the words`, await card(other.step).count() === 0
        && await shown.inputValue().catch(() => "") === "yes", JSON.stringify(await shown.inputValue().catch(() => null)));
      const second = await sentTo(() => shown.press("Control+Enter"));
      check(`${at}: Send again goes to the open step`, second === String(confirm), second);

      check(`${at}: no page errors`, errors.length === 0, errors.join(" | "));
      // The next width starts from an empty queue.
      const left = await user("GET", "/api/state");
      await Promise.all([...left.queue, ...left.ready_next].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  console.error(`screenshots in ${work}`);
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  if (failed.length) process.exitCode = 1;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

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
