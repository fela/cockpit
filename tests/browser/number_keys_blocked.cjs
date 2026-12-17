// Run with node tests/browser/number_keys_blocked.cjs. Uses the keyboard fixture's isolated database; never touches
// live work or real agents. One-press choices (SPEC UI-97) on a blocked call's card: with Number keys on, a digit
// presses nothing while the card's note holds words the user typed, so the digit on Remove the note cannot clear them,
// and presses its key once the note is empty again. A rule typed and then folded away pauses the digits too.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { spawn, spawnSync } = require("node:child_process");
const { chromium } = require("./playwright.cjs");
const root = path.resolve(__dirname, "../..");
const work = workFolder("cockpit-number-blocked-");
const python = path.join(root, ".venv/bin/python");
const server = spawn(python, [path.join(__dirname, "serve_keyboard.py"), work], {
  cwd: root, stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (data) => { serverLog += data; });
server.stderr.on("data", (data) => { serverLog += data; });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// The fixture's session (tests/conftest.py) and agent token.
const SESSION_A = "11111111-1111-4111-8111-111111111111";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "number-keys-test", "content-type": "application/json" };
let browser;

// Ages a refusal past the hold (permissions.HOLD_SECONDS) and stores Claude's explanation, as explain_next would have.
function explained(id) {
  const stamp = new Date(Date.now() - 120_000).toISOString().replace(/\.\d+Z$/, "Z");
  const explanation = JSON.stringify({ plain: "The session wants to print a word.", sentence: "", moved_on: "", count: 1 });
  const script = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
    + "c.execute('UPDATE permission_requests SET created_at = ?, last_at = ?, explanation = ? WHERE id = ?', "
    + "(sys.argv[2], sys.argv[2], sys.argv[3], int(sys.argv[4]))); c.commit()";
  const result = spawnSync(python, ["-c", script, path.join(work, "cockpit.db"), stamp, explanation, String(id)]);
  assert.equal(result.status, 0, String(result.stderr));
}

(async () => {
  const runtime = path.join(work, "runtime.json");
  for (let at = 0; !fs.existsSync(runtime); at++) {
    if (at > 100 || server.exitCode !== null) throw new Error(`Fixture failed: ${serverLog}`);
    await delay(100);
  }
  const { origin, cookie } = JSON.parse(fs.readFileSync(runtime, "utf8"));
  for (let at = 0; ; at++) {
    try { if ((await fetch(origin + "/healthz")).ok) break; } catch {}
    if (at > 50) throw new Error(`Fixture did not listen: ${serverLog}`);
    await delay(100);
  }
  const response = await fetch(origin + "/api/permissions/requests", {
    method: "POST", headers: AGENT,
    body: JSON.stringify({ kind: "denied", session_id: SESSION_A, cwd: work, tool_name: "Bash", tool_input: { command: "echo keys" },
      tool_use_id: "", reason: "number keys test" }),
  });
  assert.equal(response.ok, true, await response.clone().text());
  const { id } = await response.json();
  explained(id);

  const executablePath = process.env.BROWSER_EXECUTABLE;
  browser = await chromium.launch({ headless: true, ...(executablePath ? { executablePath } : {}) });
  const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 } });
  await context.addInitScript(() => localStorage.setItem("cockpit.number-keys", "true"));
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(origin + "/");
  const row = `#sidebar li.warn-row[data-request="${id}"] .side-row`;
  await page.locator(row).waitFor({ state: "attached" });
  await page.evaluate((selector) => document.querySelector(selector).click(), row);
  const card = page.locator(`#next > .blocked-card[data-request="${id}"]`);
  await card.waitFor();
  await card.locator(".note-toggle").click();
  const box = card.getByRole("textbox", { name: "Note for the session" });
  await box.fill("Only in the test folder");
  await card.locator(".blocked-summary, h1, .ask").first().click().catch(() => page.mouse.click(5, 5));
  const digit = await card.locator(".note-toggle").getAttribute("data-choice");
  assert.ok(digit, "Remove the note carries a digit");
  await page.keyboard.press(digit);
  await delay(400);
  assert.equal(await box.inputValue(), "Only in the test folder", "the note keeps its words");
  assert.match(await page.locator("#toast").textContent(), /Keys paused/);
  await page.screenshot({ path: path.join(work, "number-keys-blocked-note.png") });
  console.log(`PASS a digit presses nothing while the note holds words (Remove the note is ${digit})`);

  await box.fill("");
  await card.locator(".blocked-summary, h1, .ask").first().click().catch(() => page.mouse.click(5, 5));
  await page.keyboard.press(digit);
  await card.getByRole("textbox", { name: "Note for the session" }).waitFor({ state: "detached" });
  console.log("PASS with the note empty, the digit presses Remove the note");

  // A rule typed and then folded away is still unsent on the card.
  if (!(await card.locator(".rule-fold").count())) await card.getByRole("button", { name: /Add rule/ }).click();
  if (await card.locator(".write-own").count()) await card.locator(".write-own").click();
  const rule = card.locator('[aria-label="Your sentence"], [aria-label="Tool rule"]').first();
  await rule.fill("Half a rule");
  await card.locator(".rule-fold").click();
  await rule.waitFor({ state: "detached" });
  await page.evaluate(() => { const shown = document.getElementById("toast"); if (shown) shown.textContent = ""; });
  const posts = [];
  page.on("request", (each) => { if (each.method() === "POST" && /\/api\/permissions\//.test(each.url())) posts.push(each.url()); });
  await card.locator(".blocked-summary, h1, .ask").first().click().catch(() => page.mouse.click(5, 5));
  await page.keyboard.press("1");
  await delay(400);
  assert.match(await page.locator("#toast").textContent(), /Keys paused/);
  assert.deepEqual(posts, []);
  assert.equal(await card.locator(".rule-fold").count(), 0, "the folded editor stays folded");
  console.log("PASS a digit presses nothing while a folded rule editor holds a typed rule");
  assert.deepEqual(errors, []);
  console.log(`Screenshots in ${work}`);
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
}).finally(async () => {
  await browser?.close();
  server.kill();
});
