// One-press choices (SPEC UI-97): the keys on Next up's card carry 1 to 9 and the digit presses its key. On a Gemini
// permission card, Allow once and Deny show 1 and 2 as keycaps, and 2 sends Deny. On a step's card every answer and
// Done is numbered in order, a digit typed in the reply goes into the reply, and a digit pressed while the reply holds
// words presses nothing. A touch screen shows no keycaps. Serves this checkout with serve_preview.py and adds the
// Gemini request to each /api/state and /api/listed answer, so no agent runs; the answer is caught before the server.
// Prints one line per check, saves number-keys-<case>.png in the work folder, and exits 1 when one failed.
// Usage, from the checkout: node tests/browser/number_keys.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, fullState } = require("./work.cjs");

const PLAYWRIGHT = process.env.PLAYWRIGHT_MODULE || "playwright";
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const { chromium } = require(PLAYWRIGHT);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const ID = "gemini1";
const request = () => ({
  id: ID, request_id: 7, method: "session/request_permission", provider: "gemini",
  params: { threadId: "44444444-4444-4444-8444-444444444444", reason: "Check the tree",
    cwd: "/home/u/dev/tasks", command: "git status --short", shell: true, paths: [], diffs: [], outsideSandbox: false,
    availableDecisions: ["accept", "decline", "cancel"] },
});

const ANSWERS = ["Yes, go ahead", "Not yet"];

let failures = 0;
function check(ok, words) {
  console.log(`${ok ? "ok  " : "FAIL"} ${words}`);
  if (!ok) failures += 1;
}

// The numbered keys on Next up's card, as the page shows them: digit, words and the keycap's drawn text.
const numbered = (page) => page.evaluate(() => [...document.querySelectorAll("#next [data-choice]")]
  .filter((key) => !key.closest(".motion-ghost"))
  .map((key) => ({ digit: key.dataset.choice, words: key.textContent.trim() || key.getAttribute("aria-label"),
    cap: getComputedStyle(key, "::before").content })));

async function open(browser, info, { gemini, scheme = "light", touch = false }) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, colorScheme: scheme,
    ...(touch ? { hasTouch: true, isMobile: true } : {}) });
  await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
  // Without the Gemini request, each queued step offers two answers, so the step's card has several keys.
  await context.route("**/api/state", async (route) => {
    const full = await fullState(route).catch(() => null);
    if (!full) return;
    const state = await full.response.json();
    const json = gemini ? { ...state, codex_requests: [request()], away: null }
      : { ...state, queue: state.queue.map((step) => ({ ...step, answers: ANSWERS.map((text) => ({ text })) })) };
    await route.fulfill({ ...full, json }).catch(() => {});
  });
  if (gemini) {
    await context.route("**/api/listed", async (route) => {
      const response = await route.fetch().catch(() => null);
      if (!response) return;
      const listed = await response.json();
      await route.fulfill({ response, json: { ...listed, codex_requests: [ID] } }).catch(() => {});
    });
  }
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 120e3 });
  return { context, page, errors };
}

async function main() {
  const work = workFolder("cockpit-number-keys-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
  let browser;
  try {
    browser = await chromium.launch({ executablePath: CHROMIUM });
    const info = await harnessUp(work, server);

    for (const scheme of ["light", "dark"]) {
      const at = `gemini card ${scheme}`;
      const { context, page, errors } = await open(browser, info, { gemini: true, scheme });
      const answers = [];
      await context.route(`**/api/codex/requests/${ID}/answer`, async (route) => {
        answers.push(route.request().postDataJSON());
        await route.fulfill({ status: 200, json: {} });
      });
      await page.waitForSelector(`#sidebar li.warn-row[data-codex="${ID}"]`, { state: "attached", timeout: 60e3 });
      await page.locator(`#sidebar li.warn-row[data-codex="${ID}"] .side-row`).click();
      await page.waitForSelector(`#next [data-codex="${ID}"] [data-choice]`, { timeout: 15e3 });
      await sleep(400);
      const keys = await numbered(page);
      check(keys.length === 2 && keys[0].digit === "1" && keys[0].words === "Allow once" && keys[1].digit === "2" && keys[1].words === "Deny",
        `${at}: Allow once is 1, Deny is 2 ${JSON.stringify(keys)}`);
      check(keys.every((key) => key.cap === `"${key.digit}"`), `${at}: each key shows its digit`);
      await page.screenshot({ path: path.join(work, `number-keys-gemini-${scheme}.png`) });
      await page.locator("body").click({ position: { x: 5, y: 5 } }).catch(() => {});
      await page.keyboard.press("2");
      await sleep(500);
      check(answers.length === 1 && answers[0].decision === "decline", `${at}: 2 sends Deny ${JSON.stringify(answers)}`);
      check(errors.length === 0, `${at}: no page errors ${JSON.stringify(errors)}`);
      await context.close();
    }

    {
      const at = "step card";
      const { context, page, errors } = await open(browser, info, { gemini: false });
      const posts = [];
      page.on("request", (each) => { if (each.method() === "POST" && /\/api\/(steps|items)\//.test(each.url()) && !each.url().endsWith("/hold")) posts.push(each.url()); });
      await page.waitForSelector("#next [data-step] [data-choice]", { timeout: 60e3 });
      await sleep(400);
      const keys = await numbered(page);
      const expected = await page.evaluate(() => {
        const card = [...document.querySelectorAll("#next > .next-card")].find((each) => !each.closest(".motion-ghost"));
        return [...card.querySelectorAll(".actions .button")].filter((key) => key.checkVisibility()).length;
      });
      check(keys.length > 0 && keys.length === Math.min(9, expected), `${at}: every shown key is numbered (${keys.length} of ${expected})`);
      check(keys.every((key, at) => key.digit === String(at + 1)), `${at}: the digits run 1, 2, 3 in order ${JSON.stringify(keys.map((key) => key.words))}`);
      check(keys[0]?.words === ANSWERS[0] && keys[1]?.words === ANSWERS[1], `${at}: the answers come first, in order`);
      await page.screenshot({ path: path.join(work, "number-keys-step.png") });
      const step = await page.evaluate(() => ui.next.id);
      const reply = page.locator(`[data-key="msg:step:${step}"]`).first();
      await reply.click();
      await page.keyboard.type("1");
      const typed = await page.evaluate((id) => ui.drafts.get(`msg:step:${id}`) || document.querySelector(`[data-key="msg:step:${id}"]`)?.value, step);
      check(typed === "1", `${at}: a 1 typed in the reply goes into the reply (${JSON.stringify(typed)})`);
      await page.locator("#next .ask, #next h1").first().click();
      await page.keyboard.press("1");
      await sleep(400);
      const toast = await page.evaluate(() => document.getElementById("toast")?.textContent || "");
      check(posts.length === 0 && toast.includes("Keys paused"), `${at}: with words in the reply, 1 presses nothing (${JSON.stringify(toast)} ${JSON.stringify(posts)})`);
      check(await page.evaluate((id) => ui.next?.id === id, step), `${at}: the step is still Next up`);
      // With the reply empty again, 2 hands the step to its session with the second answer.
      await reply.click();
      await page.keyboard.press("Backspace");
      await page.locator("#next .ask, #next h1").first().click();
      const sent = page.waitForRequest((each) => each.method() === "POST" && (each.postData() || "").includes(ANSWERS[1]), { timeout: 10e3 })
        .then(() => true, () => false);
      await page.keyboard.press("2");
      check(await sent, `${at}: 2 sends "${ANSWERS[1]}"`);
      check(errors.length === 0, `${at}: no page errors ${JSON.stringify(errors)}`);
      await context.close();
    }

    {
      const at = "touch screen";
      const { context, page, errors } = await open(browser, info, { gemini: false, touch: true });
      await page.waitForSelector("#next [data-choice]", { state: "attached", timeout: 60e3 });
      await sleep(400);
      const keys = await numbered(page);
      check(keys.length > 0 && keys.every((key) => key.cap === "none" || key.cap === "normal"), `${at}: no keycaps ${JSON.stringify(keys.map((key) => key.cap))}`);
      check(errors.length === 0, `${at}: no page errors ${JSON.stringify(errors)}`);
      await context.close();
    }
    console.log(`screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  console.log(failures ? `${failures} failed` : "all passed");
  process.exitCode = failures ? 1 : 0;
}

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  const end = Date.now() + 180e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      const up = await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false);
      if (up) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up within 180 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
