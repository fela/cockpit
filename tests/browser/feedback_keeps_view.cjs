// Sending feedback or a to-do about a part of a view open in the center layer or a conversation keeps the view open,
// and a timed conversation its timer (SPEC FEEDBACK-3, CONTROL-8, TRACK-8).
//
// Usage, from the checkout: node tests/browser/feedback_keeps_view.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const { chromium } = require("./playwright.cjs");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// The harness's agent token and second fake session (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "feedback-keeps-view-test", "content-type": "application/json" };

async function main() {
  const work = workFolder("cockpit-feedback-keeps-view-");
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
    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const width of [1434, 390]) {
      const context = await browser.newContext({ viewport: width < 640 ? { width, height: 844 } : { width, height: 911 }, hasTouch: width < 640 });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar .side-row").first().waitFor({ state: "attached", timeout: 30e3 });

      // The Feedback key picks a part, then Add sends a to-do about it (CONTROL-8); the feedback box sends a note.
      // Either way the view under the part stays, as a view open in the center does.
      // A phone's return key starts a new line in Add, so only its Add button sends there.
      for (const how of width < 640 ? ["Add button"] : ["Add button", "Add keys", "feedback box"]) {
        await page.evaluate(() => CockpitCenter.openHelper("/usage"));
        const heading = page.frameLocator("iframe.center-page").locator("#limits-title");
        await heading.waitFor({ timeout: 20e3 });
        await sleep(500);
        if (how === "feedback box") await page.evaluate(() => startPicking("feedback"));
        // A phone's center layer covers the bar, so its head holds the Feedback key.
        else await page.locator(width < 640 ? ".center-head .center-feedback" : "#feedback-mode").click();
        const spot = await heading.boundingBox();
        await page.mouse.move(spot.x + 20, spot.y + spot.height / 2);
        await sleep(200);
        await page.mouse.click(spot.x + 20, spot.y + spot.height / 2);
        await sleep(300);
        const words = `to-do sent with the ${how} ${Date.now()}`;
        if (how === "feedback box") {
          await page.locator("#pick-box textarea").fill(words);
          await page.locator("#pick-box .send").click();
        } else {
          await page.locator('#add-box textarea[data-key="add:new"]').fill(words);
          if (how === "Add button") await page.locator("#add-box .add-foot button.primary").click();
          else await page.keyboard.press("Control+Enter");
        }
        await sleep(1500);
        const after = await page.evaluate(() => ({ layer: !document.querySelector(".center-layer").hidden, adding: ui.adding, picking: ui.picking }));
        check(`${width} px: sending with the ${how} keeps the view open`, after.layer && !after.adding && !after.picking, JSON.stringify(after));
        if (how !== "feedback box") {
          const sent = await page.evaluate((title) => drawn(ui.state).items.some((item) => item.title === title), words);
          check(`${width} px: the ${how} sent the to-do`, sent, "no row with its title");
        }
        await page.screenshot({ path: path.join(work, `after-send-${how.replace(" ", "-")}-${width}.png`) });
        await page.evaluate(() => CockpitCenter.close());
        await sleep(300);
      }
      if (width >= 640) {
        // A conversation on the timed step's item keeps its timer running (TRACK-8); a to-do sent about a part of it
        // leaves the conversation open, so the timer runs on.
        const key = `note:feedback-keeps-view-${Date.now()}`;
        await agent("PUT", "/api/items", { key, title: "Timed conversation test", priority: "urgent" });
        const answer = await agent("POST", "/api/steps", {
          item_key: key, need: "review:feedback-keeps-view", ask: "Timed conversation test", score: 100, session_id: SESSION_B,
          body: "Timed conversation test body.",
        });
        await page.evaluate(([session, id]) => openSessionView(session, id), [SESSION_B, answer.step.item_id]);
        const card = page.locator("#session-view .session-card");
        await card.waitFor({ timeout: 15e3 });
        await user("POST", `/api/steps/${answer.step.id}/timer/start`);
        // The page must know the timer runs before the send, or the send has no timer to stop.
        await page.waitForFunction((id) => ui.state && drawn(ui.state).timer?.step_id === id, answer.step.id, { timeout: 15e3 });
        await page.locator("#feedback-mode").click();
        const spot = await card.boundingBox();
        await page.mouse.move(spot.x + 30, spot.y + 20);
        await sleep(200);
        await page.mouse.click(spot.x + 30, spot.y + 20);
        await sleep(300);
        await page.locator('#add-box textarea[data-key="add:new"]').fill(`to-do from a timed conversation ${Date.now()}`);
        await page.locator("#add-box .add-foot button.primary").click();
        await sleep(1500);
        const state = await user("GET", "/api/state");
        const open = await page.evaluate(() => document.body.classList.contains("viewing-session"));
        check(`${width} px: a to-do sent from a timed conversation keeps it open with its timer running`,
          open && state.timer && state.timer.step_id === answer.step.id, JSON.stringify({ open, timer: state.timer }));
      }
      check(`${width} px: no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length}/${results.length} checks pass; screenshots in ${work}`);
  if (failed.length) process.exitCode = 1;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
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
