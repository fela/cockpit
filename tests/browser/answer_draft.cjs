// Each quick-reply answer carries an attached "+" button that puts its text into the step's reply box to edit
// before sending (SPEC NEXT-71). Checks at desktop light, desktop dark, phone dark and narrow widths, against
// serve_preview.py:
// - ordinary and closing quick replies get an attached "+" (.answer-draft inside .answer-split); Task done and
//   move/action answers (action: "move" / "dismiss") do not;
// - with number keys on, the shortcuts (data-choice 1-9) go on the main answer and Done keys only, never on "+";
// - clicking "+" fills and focuses the reply box with the caret at the end without sending, lets the user edit,
//   appends after an existing draft with a blank line, and reveals "Task done + send" on a closing answer;
// - clicking the main closing answer button closes the task and Undo restores it; with words in the reply box (put
//   there with "+" and edited) it keeps the task open and leaves the words in place (CONTROL-31), and with a file
//   staged and no words it and E keep the task open as Task done does;
// - clicking the main quick reply button still sends immediately as a one-click answer;
// - with Vim editing enabled, clicking "+" inserts into the CodeMirror editor at the end and focuses it;
// - every control in .actions fits inside the card without overlap or horizontal overflow across widths, and no page
//   errors or CSP violations occur.
// Saves screenshots in the work folder.
//
// Usage, from the checkout: node tests/browser/answer_draft.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, fullState } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const TOKEN = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "answer-draft-test" };

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-answer-draft-");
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
    const agent = (method, url, body) => call(info.origin, { ...TOKEN, "content-type": "application/json" }, method, url,
      body === undefined ? undefined : JSON.stringify(body));
    const user = (method, url, body) => call(info.origin, { ...cookie, "content-type": "application/json" }, method, url,
      body === undefined ? undefined : JSON.stringify(body));

    // Snooze the fixture's existing steps so our test steps sit at the top of the queue.
    const initial = await user("GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed]
      .map((step) => user("POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));

    const run = Date.now();
    const makeStep = async (slug, title, ask, answers, score, need = `decide:${slug}`) => {
      const key = `note:answer-draft-${slug}-${run}`;
      await agent("PUT", "/api/items", { key, title, project: "cockpit", priority: "high", sessions: [SESSION_B] });
      const created = await agent("POST", "/api/steps", {
        item_key: key, need, ask, score, session_id: SESSION_B,
        body: "Choose a quick reply or add to it before sending.", answers,
      });
      return { key, itemId: created.step.item_id, stepId: created.step.id };
    };

    const stepA = await makeStep(
      "edit",
      "Update Briefing Settings",
      "How should Settings handle briefings?",
      ["Keep current layout", "Make Settings cover briefing and digest", "Ask the team first"],
      100,
    );
    const stepB = await makeStep(
      "direct",
      "Confirm Quick Send",
      "Send the standard reply?",
      ["Go ahead", "Wait until tomorrow"],
      95,
    );
    const stepC = await makeStep(
      "closing",
      "Close Finished Check",
      "Ready to close this item?",
      [{ text: "I've tested it; close", closes: true }],
      90,
      "complete",
    );
    const stepD = await makeStep(
      "long",
      "Pick Table Layout",
      "Which limits table layout reads better?",
      [
        "The first version, with the summary table and daily breakdown",
        "The second version, with inline sparklines beside every account row",
        "Neither version yet; split the limits table into its own section",
      ],
      85,
    );
    const stepE = await makeStep(
      "vim",
      "Edit With Vim",
      "Pick a reply to tweak in Vim",
      ["Approve the change", "Request a small tweak"],
      80,
    );

    browser = await chromium.launch({ executablePath: CHROMIUM });

    // 1. Desktop dark (1280x900): split buttons, data-choice numbering, + insert/edit/append/send on stepA.
    {
      const at = "desktop dark";
      const { context, page, errors, csp } = await openPage(browser, info, { width: 1280, height: 900, scheme: "dark" });
      const card = page.locator(`#next [data-step="${stepA.stepId}"]`).first();
      await card.waitFor({ timeout: 60e3 });
      await sleep(400);

      const layout = await card.evaluate((el) => {
        const splits = [...el.querySelectorAll(".answers > .answer-split")];
        const pluses = [...el.querySelectorAll(".answers .answer-draft")];
        const taskDoneSplit = el.querySelector(".answers .task-done")?.closest(".answer-split");
        const choices = [...el.querySelectorAll("[data-choice]")].map((node) => ({
          digit: node.dataset.choice,
          isPlus: node.classList.contains("answer-draft"),
          text: node.textContent.trim(),
        }));
        const titles = pluses.map((node) => node.getAttribute("data-tip") || node.getAttribute("title") || "");
        return { splits: splits.length, pluses: pluses.length, taskDoneSplit: Boolean(taskDoneSplit), choices, titles };
      });
      check(`${at}: 3 split answers with + buttons; Task done stays standalone`,
        layout.splits === 3 && layout.pluses === 3 && !layout.taskDoneSplit, JSON.stringify(layout));
      check(`${at}: data-choice numbers only the main buttons, never +`,
        layout.choices.every((c) => !c.isPlus)
        && layout.choices.length === 4 && layout.choices.every((c, idx) => c.digit === String(idx + 1)),
        JSON.stringify(layout.choices));
      check(`${at}: + hover text is short and static`,
        layout.titles.every((t) => t === "Add to reply to edit"), JSON.stringify(layout.titles));
      check(`${at}: every action control stays inside the card`, ...await inside(card));
      await page.screenshot({ path: path.join(work, "answer-draft-desktop-dark.png") });

      // The page starts the step's timer on the user's input (startOpened); that start is not an answer being sent.
      const sends = [];
      page.on("request", (req) => {
        if (req.method() === "POST" && /\/api\/(steps|items)\//.test(req.url()) && !/\/(hold|timer\/start)$/.test(req.url())) {
          sends.push({ url: req.url(), data: req.postDataJSON() });
        }
      });

      // Click + on option 2.
      await card.locator(".answers .answer-draft").nth(1).click();
      await sleep(300);

      const afterPlus = await card.evaluate((el, id) => {
        const area = el.querySelector(`textarea[data-key="msg:step:${id}"]`);
        const composer = area?.closest(".composer");
        const sendBtn = composer?.querySelector(".button.send");
        return {
          focused: document.activeElement === area,
          value: area?.value,
          start: area?.selectionStart,
          end: area?.selectionEnd,
          filled: composer?.classList.contains("filled"),
          drafted: composer?.classList.contains("drafted"),
          sendDisabled: sendBtn?.disabled,
        };
      }, stepA.stepId);
      const option2 = "Make Settings cover briefing and digest";
      check(`${at}: clicking + sends nothing and fills/focuses the reply box at the end`,
        sends.length === 0 && afterPlus.focused && afterPlus.value === option2
        && afterPlus.start === option2.length && afterPlus.end === option2.length
        && afterPlus.filled && afterPlus.drafted && afterPlus.sendDisabled === false,
        JSON.stringify({ sends, afterPlus }));
      await page.screenshot({ path: path.join(work, "answer-draft-after-plus-dark.png") });

      // Type an edit directly into the focused reply box.
      await page.keyboard.type(" and include weekly metrics");
      const editedValue = await card.locator(`textarea[data-key="msg:step:${stepA.stepId}"]`).inputValue();
      check(`${at}: typing right after + appends cleanly`,
        editedValue === `${option2} and include weekly metrics`, JSON.stringify(editedValue));

      // Click + on option 3 when the box already holds text: appends after a blank line.
      await card.locator(".answers .answer-draft").nth(2).click();
      await sleep(250);
      const option3 = "Ask the team first";
      const combinedExpected = `${option2} and include weekly metrics\n\n${option3}`;
      const afterSecond = await card.evaluate((el, id) => {
        const area = el.querySelector(`textarea[data-key="msg:step:${id}"]`);
        return { focused: document.activeElement === area, value: area?.value, start: area?.selectionStart, end: area?.selectionEnd };
      }, stepA.stepId);
      check(`${at}: clicking another + appends with a blank line and keeps caret at the end`,
        afterSecond.focused && afterSecond.value === combinedExpected
        && afterSecond.start === combinedExpected.length && afterSecond.end === combinedExpected.length,
        JSON.stringify(afterSecond));

      // Click Send and verify the edited message reaches the server.
      const handed = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith(`/api/steps/${stepA.stepId}/hand-off`));
      await card.locator(".composer .button.send").click();
      const handoffReq = await handed;
      check(`${at}: Send posts the combined edited message`,
        handoffReq.postDataJSON().text === combinedExpected, JSON.stringify(handoffReq.postDataJSON()));
      await page.locator(`#next [data-step="${stepB.stepId}"]`).first().waitFor({ timeout: 20e3 });
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    // 2. Desktop light (1280x900): visual check + clicking main quick-reply button on stepB still sends immediately.
    {
      const at = "desktop light";
      const { context, page, errors, csp } = await openPage(browser, info, { width: 1280, height: 900, scheme: "light" });
      const card = page.locator(`#next [data-step="${stepB.stepId}"]`).first();
      await card.waitFor({ timeout: 60e3 });
      await sleep(400);
      check(`${at}: every action control stays inside the card`, ...await inside(card));
      await page.screenshot({ path: path.join(work, "answer-draft-desktop-light.png") });

      const handed = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith(`/api/steps/${stepB.stepId}/hand-off`));
      await card.locator(".answers .button.answer", { hasText: "Go ahead" }).click();
      const handoffReq = await handed;
      check(`${at}: clicking the main quick-reply button sends immediately`,
        handoffReq.postDataJSON().text === "Go ahead", JSON.stringify(handoffReq.postDataJSON()));
      await page.locator(`#next [data-step="${stepC.stepId}"]`).first().waitFor({ timeout: 20e3 });
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    // 3. Closing quick reply (desktop dark): plum .answer-split.closes, close + Undo, then + and "Task done + send".
    {
      const at = "closing answer dark";
      const { context, page, errors, csp } = await openPage(browser, info, { width: 1280, height: 900, scheme: "dark" });
      const card = page.locator(`#next [data-step="${stepC.stepId}"]`).first();
      await card.waitFor({ timeout: 60e3 });
      await sleep(400);

      const before = await card.evaluate((el) => {
        const split = el.querySelector(".answers > .answer-split.closes");
        const mainBtn = split?.querySelector(".button.answer");
        const plusBtn = split?.querySelector(".answer-draft");
        const doneBtn = el.querySelector(".answers > .button.task-done");
        return {
          hasSplit: Boolean(split && mainBtn && plusBtn),
          splitBg: split ? getComputedStyle(split).backgroundColor : null,
          mainColor: mainBtn ? getComputedStyle(mainBtn).color : null,
          doneHidden: doneBtn?.hidden,
          choiceOnMain: mainBtn?.dataset.choice || null,
          choiceOnPlus: plusBtn?.dataset.choice || null,
        };
      });
      check(`${at}: closing answer wears split plum styling and hides Task done while empty`,
        before.hasSplit && before.doneHidden === true
        && before.choiceOnMain === "1" && before.choiceOnPlus === null,
        JSON.stringify(before));
      await page.screenshot({ path: path.join(work, "answer-draft-closing-dark.png") });

      // Clicking the main closing button starts closing with Undo, and Undo restores the card cleanly.
      await card.locator(".answers .answer-split.closes .button.answer").click();
      const undoBtn = page.locator("#sidebar .sidebar-group.done > summary button.busy-undo, #toast button").first();
      await undoBtn.waitFor({ timeout: 10e3 });
      const leftCard = await page.locator(`#next [data-step="${stepC.stepId}"]`).count();
      check(`${at}: clicking main closing button removes card and offers Undo`, leftCard === 0, `card count=${leftCard}`);
      const reopened = page.waitForResponse((res) => res.url().endsWith(`/api/items/${stepC.itemId}/reopen`) && res.ok(), { timeout: 15e3 });
      await undoBtn.click();
      await reopened;
      await page.waitForFunction((id) => ui.state && drawn(ui.state).queue.some((one) => one.id === id), stepC.stepId, { timeout: 15e3 });
      await page.evaluate((id) => selectItem(id), stepC.itemId);
      await card.waitFor({ timeout: 15e3 });
      await sleep(300);
      check(`${at}: Undo restores the closing answer card`, await card.locator(".answers .answer-split.closes").count() === 1, "not restored");

      const closes = [];
      page.on("request", (req) => {
        if (req.method() === "POST" && req.url().endsWith(`/api/items/${stepC.itemId}/finish`)) closes.push(req.url());
      });

      // A file staged without words keeps the task open, from the closing answer and from E, as Task done does.
      const strip = page.locator(`[data-staged="msg:step:${stepC.stepId}"]`);
      await card.locator('.composer input[type="file"]').setInputFiles([{ name: "build-logs.zip", mimeType: "application/zip", buffer: Buffer.alloc(64, 7) }]);
      await strip.locator(".thumb").first().waitFor();
      await card.locator(".answers .answer-split.closes .button.answer").click();
      await sleep(400);
      const fileNotice = await page.locator("#toast").textContent();
      await card.locator("h1").first().click();
      await page.keyboard.press("e");
      await sleep(400);
      check(`${at}: with a file staged and no words, the closing answer and E keep the task open`,
        closes.length === 0 && await card.isVisible() && /add words to send the file/.test(fileNotice), JSON.stringify({ closes, fileNotice }));
      await strip.locator(".thumb-remove").first().click();
      await strip.locator(".thumb").first().waitFor({ state: "detached" });

      await card.locator(".answers .answer-split.closes .answer-draft").click();
      await sleep(300);

      const after = await card.evaluate((el, id) => {
        const area = el.querySelector(`textarea[data-key="msg:step:${id}"]`);
        const doneBtn = el.querySelector(".answers > .button.task-done");
        return {
          focused: document.activeElement === area,
          value: area?.value,
          doneHidden: doneBtn?.hidden,
          doneText: doneBtn?.textContent.trim(),
        };
      }, stepC.stepId);
      check(`${at}: clicking + on closing answer does not close and reveals "Task done + send"`,
        closes.length === 0 && after.focused && after.value === "I've tested it; close"
        && after.doneHidden === false && after.doneText === "Task done + send",
        JSON.stringify({ closes, after }));

      await page.keyboard.type(" — all green");
      await card.locator(".answers .answer-split.closes .button.answer").click();
      await sleep(500);
      const kept = await card.evaluate((el, id) => el.isConnected
        && el.querySelector(`textarea[data-key="msg:step:${id}"]`)?.value, stepC.stepId);
      const notice = await page.locator("#toast").textContent();
      check(`${at}: the closing answer keeps the task open while the box holds edited words`,
        closes.length === 0 && kept === "I've tested it; close — all green" && /Task done \+ send/.test(notice),
        JSON.stringify({ closes, kept, notice }));

      const handed = page.waitForRequest((req) => req.method() === "POST" && req.url().endsWith(`/api/steps/${stepC.stepId}/hand-off`));
      await card.locator(".composer .button.send").click();
      const handoffReq = await handed;
      check(`${at}: editing closing answer text and pressing Send delivers edited reply`,
        handoffReq.postDataJSON().text === "I've tested it; close — all green", JSON.stringify(handoffReq.postDataJSON()));
      await page.locator(`#next [data-step="${stepD.stepId}"]`).first().waitFor({ timeout: 20e3 });
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    // 4. Long answers across widths (320, 390, 641, 1001, 1280) and phone tap/insert behavior.
    for (const [width, height, scheme] of [[320, 740, "dark"], [390, 844, "dark"], [641, 900, "light"], [1001, 900, "light"], [1280, 900, "dark"]]) {
      const at = `${width}x${height} ${scheme}`;
      const { context, page, errors, csp } = await openPage(browser, info, { width, height, scheme });
      const card = page.locator(`#next [data-step="${stepD.stepId}"]`).first();
      await card.waitFor({ timeout: 60e3 });
      await sleep(400);

      check(`${at}: every action control stays inside card without overlap`, ...await inside(card));
      const sideways = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      check(`${at}: no horizontal page overflow`, sideways <= 0, `${sideways} px`);

      if (width <= 640) {
        const plusWidths = await card.locator(".answers .answer-draft").evaluateAll((nodes) => nodes.map((n) => n.getBoundingClientRect().width));
        check(`${at}: phone + tap target is at least 40 px wide`, plusWidths.every((w) => w >= 39.5), JSON.stringify(plusWidths));
      }
      if (width === 390) {
        await page.screenshot({ path: path.join(work, "answer-draft-phone-dark.png") });
        await card.locator(".answers .answer-draft").first().click();
        await sleep(250);
        const area = card.locator(`textarea[data-key="msg:step:${stepD.stepId}"]`);
        const phoneDraft = await area.evaluate((el) => ({
          focused: document.activeElement === el,
          value: el.value,
        }));
        check(`${at}: clicking + on phone fills and focuses reply box`,
          phoneDraft.focused && phoneDraft.value.startsWith("The first version"), JSON.stringify(phoneDraft));
      }
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    // 5. Vim editor enabled: clicking + inserts into CodeMirror and focuses it so appending works at the end.
    {
      const at = "vim mode";
      const { context, page, errors, csp } = await openPage(browser, info, { width: 1280, height: 900, scheme: "dark", vim: true });
      const row = page.locator(`#sidebar li[data-step="${stepE.stepId}"] .side-row`).first();
      await row.waitFor({ timeout: 60e3 });
      await row.click();
      const card = page.locator(`#next [data-step="${stepE.stepId}"]`).first();
      await card.waitFor({ timeout: 20e3 });
      await card.locator(".composer .cm-content").waitFor({ timeout: 20e3 });
      await sleep(300);

      await card.locator(".answers .answer-draft").first().click();
      await sleep(300);

      const vimAfter = await card.evaluate((el, id) => {
        const cm = el.querySelector(".composer .cm-content");
        const status = el.querySelector(".composer .cm-vim-panel")?.textContent || "";
        const area = el.querySelector(`textarea[data-key="msg:step:${id}"]`);
        return {
          cmFocused: Boolean(cm && (document.activeElement === cm || cm.contains(document.activeElement))),
          status,
          cmText: cm?.innerText,
          areaValue: area?.value,
        };
      }, stepE.stepId);
      check(`${at}: clicking + inserts option text and focuses CodeMirror`,
        vimAfter.cmFocused && vimAfter.areaValue === "Approve the change" && (vimAfter.cmText || "").trim() === "Approve the change",
        JSON.stringify(vimAfter));

      if (!/INSERT/.test(vimAfter.status)) await page.keyboard.press("a");
      await page.keyboard.type(" after CI passes");
      await sleep(150);
      const typedValue = await card.locator(`textarea[data-key="msg:step:${stepE.stepId}"]`).inputValue();
      check(`${at}: appending after + inserts at end of option text`,
        typedValue === "Approve the change after CI passes", JSON.stringify(typedValue));
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    // 6. Action / move answers (action: "move" / "dismiss") must NOT render a + button.
    {
      const at = "action answers";
      const { context, page, errors, csp } = await openPage(browser, info, {
        width: 1280, height: 900, scheme: "dark",
        patchState: (state) => ({
          ...state,
          queue: state.queue.map((step) => ({
            ...step,
            answers: [
              { text: "Yes, move it", closes: false, action: "move" },
              { text: "No, let it wait", closes: false, action: "dismiss" },
            ],
          })),
        }),
      });
      const card = page.locator("#next > .next-card").first();
      await card.waitFor({ timeout: 60e3 });
      await sleep(300);
      const counts = await card.evaluate((el) => ({
        answers: el.querySelectorAll(".answers .button.answer:not(.task-done)").length,
        splits: el.querySelectorAll(".answers .answer-split").length,
        pluses: el.querySelectorAll(".answers .answer-draft").length,
      }));
      check(`${at}: move/dismiss action answers have no + button`,
        counts.answers === 2 && counts.splits === 0 && counts.pluses === 0, JSON.stringify(counts));
      check(`${at}: no page errors or CSP violations`, errors.length === 0 && csp.length === 0, JSON.stringify({ errors, csp }));
      await context.close();
    }

    console.log(`screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }

  const failed = results.filter((r) => !r.ok).length;
  console.error(`${results.length - failed} passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
}

async function openPage(browser, info, { width, height, scheme, vim = false, patchState = null }) {
  const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme });
  await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
  await context.addInitScript(() => { localStorage.setItem("cockpit.number-keys", "true"); });
  if (vim) {
    await context.addInitScript(() => { localStorage.setItem("cockpit.vim", "true"); });
  }
  if (patchState) {
    await context.route("**/api/state", async (route) => {
      const full = await fullState(route).catch(() => null);
      if (!full) return;
      const state = await full.response.json();
      await route.fulfill({ ...full, json: patchState(state) }).catch(() => {});
    });
  }
  const page = await context.newPage();
  page.setDefaultTimeout(60e3);
  const errors = [];
  const csp = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (msg) => {
    if (/Content Security Policy|violates.*directive/i.test(msg.text())) csp.push(msg.text());
  });
  await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click());
  await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 120e3 });
  return { context, page, errors, csp };
}

// [ok, detail]: every key in the card's action row lies inside the card without overlapping siblings.
async function inside(card) {
  const outside = await card.evaluate((el) => {
    const box = el.getBoundingClientRect();
    const keys = [...el.querySelectorAll(".actions .button, .actions .answer-draft, .actions summary")]
      .filter((key) => key.checkVisibility())
      .map((key) => ({ name: key.getAttribute("aria-label") || key.textContent.trim(), r: key.getBoundingClientRect() }));
    const out = keys
      .filter(({ r }) => r.left < box.left - 0.5 || r.right > box.right + 0.5)
      .map(({ name, r }) => `${name} at ${Math.round(r.left)}–${Math.round(r.right)} in ${Math.round(box.left)}–${Math.round(box.right)}`);
    // Joined keys share a 1 px hairline, so an overlap counts from 2 px.
    const over = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1.5 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1.5;
    for (let i = 0; i < keys.length; i++) {
      for (let j = i + 1; j < keys.length; j++) {
        if (over(keys[i].r, keys[j].r)) out.push(`${keys[i].name} overlaps ${keys[j].name}`);
      }
    }
    return out;
  });
  return [outside.length === 0, outside.join("; ")];
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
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
