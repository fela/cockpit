// A step that left the queue while the user was on it gives Next up back once the user shows another item (NEXT-28).
// Checks, at 1280 px:
// - the queue's first step, held on the card, that an agent closes stays on Next up as "Left your queue";
// - once the user picks another item's row and answers its step, Next up shows the queue's first live step, and the
//   step that left is gone from the page;
// - a step the user was on that an agent closes after the user picked another row goes the same way;
// - a step that left holding an unsent draft comes back to Next up with its words, so the user can still send them;
// - a step the user picked from its own row that an agent closes stays kept as "Left your queue";
// - the page has no page errors.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/left_step_gives_way.cjs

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

    // The fixture database's open steps are snoozed, so this run's steps make up the queue.
    const initial = await user("GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
    const run = Date.now();
    const put = async (slug, title, score) => {
      const key = `note:${slug}-${run}`;
      const item = await agent("PUT", "/api/items", { key, title, priority: "urgent" });
      const answer = await agent("POST", "/api/steps", {
        item_key: key, need: `${slug}-${run}`, ask: `${title}?`, score, session_id: SESSION_B, body: "Say yes or no.",
        answers: [{ text: "Yes, close it", closes: true }],
      });
      return { item: item.id, step: answer.step.id };
    };
    const leaving = await put("left-plain", "Check the report", 100);
    const second = await put("left-second", "Rename the export", 90);
    const picked = await put("left-picked", "Trim the old logs", 80);

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    page.setDefaultNavigationTimeout(60e3);
    await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click()
      .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
    await page.addLocatorHandler(page.locator("#idle-veil:popover-open"), async () => {
      await page.mouse.move(10, 10);
      await page.mouse.move(20, 20);
    }, { noWaitAfter: true });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${info.origin}/`);
    const onCard = (id) => page.locator(`#next [data-step="${id}"]`).first();
    await onCard(leaving.step).waitFor({ timeout: 30e3 });

    // The user works on the queue's first step, and an agent closes it meanwhile.
    await page.evaluate((id) => holdPlace(id), leaving.step);
    await page.waitForFunction((id) => ui.held.has(id), leaving.step, { timeout: 15e3 });
    await agent("POST", `/api/steps/${leaving.step}/done`, { note: "Done elsewhere" });
    const leftNote = onCard(leaving.step).locator(".left-note");
    const kept = await leftNote.waitFor({ timeout: 15e3 }).then(() => true, () => false);
    check("a step an agent closes while the user is on it stays on Next up as \"Left your queue\"", kept, "no left note");

    // The user picks another item's row and answers its step.
    const answerOn = async (target) => {
      await page.locator(`#sidebar li[data-item="${target.item}"] button.side-row`).first().click();
      const card = onCard(target.step);
      await card.waitFor({ timeout: 15e3 });
      await card.locator(".answers button", { hasText: "Yes, close it" }).click();
    };
    await answerOn(picked);
    const followed = await onCard(second.step).waitFor({ timeout: 15e3 }).then(() => true, () => false);
    check("after the user answers another item's step, Next up shows the queue's first live step", followed,
      await page.locator("#next [data-step]").evaluateAll((cards) => cards.map((card) => card.dataset.step).join(", ")));
    check("the step that left without a draft is gone from the page",
      await page.evaluate((id) => !ui.left.has(id) && !document.querySelector(`[data-step="${id}"]`), leaving.step), "still shown");
    await page.screenshot({ path: path.join(work, "left-step-after-answer.png") });

    // The user is on the step Next up shows, picks another row, and only then an agent closes the first step.
    const fourth = await put("left-fourth", "Sort the shared folder", 60);
    const fifth = await put("left-fifth", "Renew the test domain", 50);
    // An open step stays held when the user moves on, so it is still held when the agent closes it.
    await page.evaluate((id) => { ui.expanded.add(`step:${id}`); holdPlace(id); }, second.step);
    await page.waitForFunction((id) => ui.held.has(id), second.step, { timeout: 15e3 });
    await page.locator(`#sidebar li[data-item="${fourth.item}"] button.side-row`).first().click();
    await onCard(fourth.step).waitFor({ timeout: 15e3 });
    check("the open step is still held once the user picked another row", await page.evaluate((id) => ui.held.has(id), second.step));
    await agent("POST", `/api/steps/${second.step}/done`, { note: "Done elsewhere" });
    await page.waitForFunction((id) => !ui.state.queue.some((step) => step.id === id), second.step, { timeout: 15e3 });
    await onCard(fourth.step).locator(".answers button", { hasText: "Yes, close it" }).click();
    const followedLate = await onCard(fifth.step).waitFor({ timeout: 15e3 }).then(() => true, () => false);
    check("a step closed after the user picked another row does not take Next up back", followedLate,
      await page.locator("#next [data-step]").evaluateAll((cards) => cards.map((card) => card.dataset.step).join(", ")));

    // A step that leaves holding an unsent draft comes back to Next up with its words.
    const drafted = await put("left-draft", "Move the backups", 100);
    const third = await put("left-third", "Check the mail filter", 70);
    // The step Next up shows holds its place, so the user takes the new one to the top.
    await page.waitForFunction((id) => drawn(ui.state).queue.some((step) => step.id === id), drafted.step, { timeout: 15e3 });
    await page.evaluate((id) => takeStep(stepOnPage(id)), drafted.step);
    await onCard(drafted.step).waitFor({ timeout: 15e3 });
    const box = () => onCard(drafted.step).locator(`textarea[data-key="msg:step:${drafted.step}"]`);
    await box().fill("Keep the March ones");
    await box().blur();
    await page.waitForFunction((id) => ui.held.has(id), drafted.step, { timeout: 15e3 });
    await agent("POST", `/api/steps/${drafted.step}/done`, { note: "Done elsewhere" });
    await onCard(drafted.step).locator(".left-note").waitFor({ timeout: 15e3 }).catch(() => {});
    await answerOn(third);
    const back = await onCard(drafted.step).locator(".left-note").waitFor({ timeout: 15e3 }).then(() => true, () => false);
    check("a step that left with a draft comes back to Next up after the user answers another step", back,
      await page.locator("#next [data-step]").evaluateAll((cards) => cards.map((card) => card.dataset.step).join(", ")));
    check("its box still holds the draft", await box().inputValue().catch(() => "") === "Keep the March ones", await box().inputValue().catch((error) => error.message));
    await page.screenshot({ path: path.join(work, "left-step-draft.png") });

    // The user picks a step's own row, so Next up shows it, and an agent closes it there.
    const sixth = await put("left-sixth", "Answer the venue", 40);
    await page.locator(`#sidebar li[data-item="${sixth.item}"] button.side-row`).first().click();
    await onCard(sixth.step).waitFor({ timeout: 15e3 });
    await page.evaluate((id) => holdPlace(id), sixth.step);
    await page.waitForFunction((id) => ui.held.has(id), sixth.step, { timeout: 15e3 });
    await agent("POST", `/api/steps/${sixth.step}/done`, { note: "Done elsewhere" });
    const pickedKept = await page.waitForFunction((id) => ui.left.has(id), sixth.step, { timeout: 15e3 }).then(() => true, () => false);
    check("a step the user picked from its own row stays kept when an agent closes it, so words typed in its box stay reachable", pickedKept);

    check("no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length}/${results.length} passed; screenshots in ${work}`);
  if (failed.length) process.exitCode = 1;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body });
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
