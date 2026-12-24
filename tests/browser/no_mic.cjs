// No mic (SPEC VIEW-38): skipping every card that needs a microphone for a while, at 1280 px in the light look and
// 390 px in the dark. Checks that
// - a step's ⋯ holds No mic with 1 hour, 3 hours, 12 hours and 3 days, folded until it is pressed;
// - a time puts the step to sleep at once, also while Cockpit has not answered, marks it as needing a mic, and says
//   until when with Undo; Undo brings the step back unmarked;
// - Waiting's Snoozed by you starts with one No mic row while it lasts, and the step's own row gives the reason; both
//   hold after a reload;
// - pressing the No mic row wakes every step it put to sleep, and the next No mic on one step takes the others marked
//   before along;
// - a step snoozed longer by hand keeps its own snooze when No mic ends;
// - a flashcard's ⋯ holds the same No mic; it takes the card and the steps away, tags the card, and Undo brings the
//   card and the steps back and takes the tag off;
// - a second No mic pressed before Cockpit answered the first, then Undo, leaves the first one's time;
// - a refusal puts the step back and says so;
// - nothing is wider than the window, and the page throws no errors.
//
// Serves this checkout with serve_flashcards.py. Prints one line per check, saves screenshots as no-mic-<width>-*.png
// in the work folder, and exits 1 when a check failed.
//
// Usage, from the checkout: node tests/browser/no_mic.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const TIMES = ["1 hour", "3 hours", "12 hours", "3 days"];

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

let failures = 0;
function check(ok, words, detail) {
  console.log(`${ok ? "ok  " : "FAIL"} ${words}${ok || detail === undefined ? "" : `: ${JSON.stringify(detail)}`}`);
  if (!ok) failures += 1;
}

async function until(test, ms = 10e3) {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (await test()) return true;
    await sleep(60);
  }
  return Boolean(await test());
}

async function main() {
  const work = workFolder("cockpit-no-mic-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_flashcards.py"), work], { cwd: ROOT, stdio: ["ignore", "inherit", "inherit"] });
  let browser;
  try {
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const { origin, cookie } = await fixtureUp(work, server);
    for (const [width, scheme] of [[1280, "light"], [390, "dark"]]) await look(browser, origin, cookie, work, width, scheme);
  } finally {
    try {
      if (browser) await browser.close();
    } finally {
      server.kill();
      await new Promise((resolve) => (server.exitCode !== null || server.signalCode !== null ? resolve() : server.once("exit", resolve)));
    }
  }
  console.log(`screenshots in ${work}`);
  process.exitCode = failures ? 1 : 0;
}

async function look(browser, origin, cookie, work, width, scheme) {
  const phone = width < 600;
  const at = `${width} px ${scheme}`;
  const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme: scheme, hasTouch: phone,
    isMobile: phone, extraHTTPHeaders: { Cookie: cookie } });
  const page = await context.newPage();
  page.setDefaultTimeout(30e3);
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  const server = () => page.evaluate(async () => (await fetch("/api/state")).json());
  const step = async (title) => {
    const state = await server();
    return [...state.queue, ...state.ready_next, ...state.snoozed].find((one) => one.ask === `Review ${title}`);
  };
  const shot = (name) => page.screenshot({ path: path.join(work, `no-mic-${width}-${name}.png`) });
  const cardShown = () => page.evaluate(() => document.querySelector("#next").innerText);
  const toastWords = () => page.evaluate(() => document.getElementById("toast").textContent);
  const undo = () => page.evaluate(() => document.querySelector("#toast button").click());
  // Waiting starts folded and draws its rows as it opens.
  const waiting = () => page.evaluate(() => {
    const list = document.querySelector("#sidebar details.sidebar-group.waiting > .sidebar-list");
    if (!list) return { rows: [], mic: null };
    list.parentElement.open = true;
    drawFolded(list);
    const rows = [...list.querySelectorAll("li.side-item.snoozed")];
    for (const row of rows) for (let group = row.closest("details"); group; group = group.parentElement.closest("details")) group.open = true;
    return { rows: rows.map((row) => [row.querySelector(".sidebar-title").textContent, row.querySelector(".side-row").dataset.tip || row.querySelector(".side-row").title]),
      mic: rows.findIndex((row) => "noMic" in row.dataset) };
  });
  const showStep = async (title) => {
    const { item_id: item } = await step(title);
    await page.evaluate((id) => { ui.placed.clear(); selectItem(id); }, item);
    if (phone) await page.evaluate(() => setPhoneScreen(false, false));
    await until(async () => (await cardShown()).includes(`Review ${title}`));
  };
  const press = async (menu, label) => {
    await page.click(`#next ${menu} > summary`);
    await page.locator(`#next ${menu} .menu-opens`).filter({ hasText: /^No mic$/ }).click();
    const choices = page.locator(`#next ${menu} [aria-label="No mic for"], #next ${menu} .menu-opens:has-text("No mic") + .menu-choices`).first();
    const words = await choices.locator(".menu-label").allTextContents();
    if (label === null) return words;
    await choices.locator("button").filter({ has: page.getByText(label, { exact: true }) }).click();
    return words;
  };

  await page.goto(`${origin}/`);
  await page.waitForFunction(() => typeof ui !== "undefined" && ui.state?.queue, null, { timeout: 60e3 });

  // A step: the menu, a slow press, Undo.
  await showStep("Alpha list reminders");
  const words = await press(".step-menu", null);
  check(JSON.stringify(words) === JSON.stringify(TIMES), `${at}: No mic in a step's ⋯ offers four times`, words);
  await shot("menu");
  await page.keyboard.press("Escape");
  await context.route("**/api/no-mic", async (route) => { await sleep(1500); await route.continue().catch(() => {}); });
  await page.evaluate(() => document.querySelectorAll("#next .step-menu").forEach((menu) => { menu.open = false; }));
  await showStep("Alpha list reminders");
  await page.evaluate(() => ui.open.clear());
  await press(".step-menu", "3 hours");
  check(await until(async () => !(await cardShown()).includes("Review Alpha"), 1000), `${at}: the step leaves before Cockpit answers`, await cardShown());
  check(/^No mic until .*Undo$/.test(await toastWords()), `${at}: the toast says until when, with Undo`, await toastWords());
  await shot("pressed");
  await until(async () => (await step("Alpha list reminders")).snooze_reason === "no mic");
  let alpha = await step("Alpha list reminders");
  check(alpha.needs_mic && alpha.snooze_reason === "no mic", `${at}: Cockpit keeps the mark and the reason`, alpha);
  await undo();
  check(await until(async () => { alpha = await step("Alpha list reminders"); return !alpha.needs_mic && !alpha.snoozed_until; }),
    `${at}: Undo wakes the step and takes the mark off`, alpha);
  check((await server()).no_mic === null, `${at}: Undo ends No mic`);
  await context.unroute("**/api/no-mic");

  // Two marked steps, the rows in Waiting, a reload, and the early end.
  await showStep("Alpha list reminders");
  await press(".step-menu", "1 hour");
  await until(async () => (await step("Alpha list reminders")).snooze_reason === "no mic");
  await showStep("Beta CSV export");
  await press(".step-menu", "3 hours");
  await until(async () => (await step("Beta CSV export")).snooze_reason === "no mic");
  for (const reload of [false, true]) {
    if (reload) { await page.reload(); await page.waitForFunction(() => typeof ui !== "undefined" && ui.state?.queue, null, { timeout: 60e3 }); }
    if (phone) await page.evaluate(() => setPhoneScreen(true, false));
    await until(async () => (await waiting()).rows.length === 3);
    const { rows, mic } = await waiting();
    check(mic === 0 && rows.length === 3 && rows.slice(1).every(([, title]) => title.includes(", no mic")),
      `${at}: Waiting starts with No mic and gives the reason on each step${reload ? ", also after a reload" : ""}`, { mic, rows });
  }
  await page.locator("#sidebar li[data-no-mic]").scrollIntoViewIfNeeded();
  await sleep(300);
  await shot("waiting");
  const height = await page.evaluate(() => document.querySelector("#sidebar li[data-no-mic] .side-row").getBoundingClientRect().height);
  check(height >= (phone ? 40 : 24), `${at}: the No mic row is as tall as the other rows`, height);
  await page.click("#sidebar li[data-no-mic] .side-row");
  check(await until(async () => (await waiting()).rows.length === 0, 2000), `${at}: pressing the row empties Snoozed by you`, await waiting());
  check(await until(async () => { const state = await server(); return state.no_mic === null && !state.snoozed.length; }), `${at}: and wakes both steps`);

  // A longer snooze of the user's own outlasts No mic, which takes the marked steps along.
  const beta = await step("Beta CSV export");
  const later = new Date(Date.now() + 5 * 86400e3).toISOString().replace(/\.\d+Z/, "Z");
  await page.evaluate(([id, time]) => api("POST", `/api/steps/${id}/snooze`, { until: time }), [beta.id, later]);
  await page.evaluate(() => refresh());
  await showStep("Alpha list reminders");
  await press(".step-menu", "1 hour");
  await until(async () => (await server()).no_mic !== null);
  const both = [await step("Alpha list reminders"), await step("Beta CSV export")];
  check(both[0].snooze_reason === "no mic" && both[1].snoozed_until === later && both[1].snooze_reason === null,
    `${at}: a longer snooze of the user's own stays as it is`, both.map((one) => [one.snoozed_until, one.snooze_reason]));
  await page.evaluate(() => setNoMic(null, null, null));
  await until(async () => (await server()).no_mic === null);
  check((await step("Beta CSV export")).snoozed_until === later, `${at}: and still holds once No mic ends`);
  await page.evaluate((id) => api("POST", `/api/steps/${id}/snooze`, { until: null }), beta.id);
  await page.evaluate(() => refresh());

  // A flashcard.
  if (phone) await page.evaluate(() => setPhoneScreen(false, false));
  await page.evaluate(() => { ui.placed.clear(); cockpitPart.pickCard("calendar-years"); });
  const card = page.locator('#next .fc[data-card="calendar-years"]');
  if (!await until(() => card.count(), 5e3)) { await page.locator("#sidebar li").filter({ hasText: "Flashcard" }).first().locator(".side-row").dispatchEvent("click"); }
  await card.waitFor();
  const cardWords = await press(".fc-menu", null);
  check(JSON.stringify(cardWords) === JSON.stringify(TIMES), `${at}: a flashcard's ⋯ offers the same times`, cardWords);
  await shot("flashcard-menu");
  await page.locator('#next .fc-menu .menu-opens:has-text("No mic") + .menu-choices button').nth(1).click();
  check(await until(async () => !await card.count(), 1000), `${at}: the flashcard leaves at once`);
  const file = path.join(work, "cards-repo", "cards", "us-history", "calendar-years.md");
  check(await until(() => fs.readFileSync(file, "utf8").includes("needs::audio-in")), `${at}: the card gets the tag`);
  check(await until(async () => { const state = await server(); return state.no_mic && state.snoozed.length === 2; }), `${at}: the marked steps go with it`);
  await until(async () => /^No mic until/.test(await toastWords()));
  await undo();
  check(await until(() => card.count(), 2000), `${at}: Undo brings the flashcard back`);
  check(await until(async () => !fs.readFileSync(file, "utf8").includes("needs::audio-in") && (await server()).no_mic === null), `${at}: without the tag, and No mic ends`);
  check((await server()).snoozed.length === 0, `${at}: and the steps wake`);

  // Two presses before the first answer, then Undo of the second.
  await context.route("**/api/no-mic", async (route) => { await sleep(1500); await route.continue().catch(() => {}); });
  const [first, second] = await page.evaluate(() => {
    const times = [1, 3].map((hours) => isoUtc(new Date(Date.now() + hours * 3600e3)));
    for (const time of times) setNoMic(time, null, null);
    return times;
  });
  await undo();
  check(await until(async () => await page.evaluate(() => !ui.pending.size) && (await server()).no_mic?.until === first),
    `${at}: Undo of a second No mic goes back to the first one's time`, { first, second, now: (await server()).no_mic });
  await context.unroute("**/api/no-mic");
  await page.evaluate(() => setNoMic(null, null, null));
  await until(async () => (await server()).no_mic === null);

  // A refusal.
  await context.route("**/api/no-mic", (route) => route.fulfill({ status: 422, json: { detail: "Pick a later time" } }));
  await showStep("Gamma list sharing");
  await press(".step-menu", "1 hour");
  check(await until(async () => /No mic not set/.test(await toastWords())), `${at}: a refusal says so`, await toastWords());
  check((await page.evaluate(() => drawn(ui.state).snoozed.length)) === 0, `${at}: and the step is back`);
  await context.unroute("**/api/no-mic");

  const wide = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  check(wide <= 0, `${at}: nothing wider than the window`, wide);
  check(errors.length === 0, `${at}: no page errors`, errors);
  // The next width starts with nothing marked.
  for (const title of ["Alpha list reminders", "Beta CSV export"]) {
    const { id } = await step(title);
    await page.evaluate((one) => api("POST", "/api/no-mic", { until: null, step_id: one, needs_mic: false }), id);
  }
  await context.close();
}

async function fixtureUp(work, server) {
  const file = path.join(work, "runtime.json");
  const end = Date.now() + 180e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_flashcards.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      if (await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false)) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_flashcards.py did not come up within 180 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
