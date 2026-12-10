// Run with node tests/browser/call_refusal_press.cjs. Uses the keyboard fixture's isolated database. Cockpit refuses a
// Dismiss on a blocked call while the user holds a press on another call's row: the page waits for the press to end
// before it redraws, so the row the user pressed stays and its click opens its card; the refused card then shows why.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { spawn, spawnSync } = require("node:child_process");
const { chromium } = require("./playwright.cjs");
const root = path.resolve(__dirname, "../..");
const work = workFolder("cockpit-refuse-");
const python = path.join(root, ".venv/bin/python");
const server = spawn(python, [path.join(__dirname, "serve_keyboard.py"), work], {
  cwd: root, stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (data) => { serverLog += data; });
server.stderr.on("data", (data) => { serverLog += data; });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const SESSION_A = "11111111-1111-4111-8111-111111111111";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "refusal-test", "content-type": "application/json" };
let browser;
let failed = 0;
const check = (ok, words) => { console.log(`${ok ? "ok  " : "FAIL"} ${words}`); if (!ok) failed++; };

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
  const block = async (command) => {
    const response = await fetch(origin + "/api/permissions/requests", {
      method: "POST", headers: AGENT,
      body: JSON.stringify({ kind: "denied", session_id: SESSION_A, cwd: work, tool_name: "Bash", tool_input: { command },
        tool_use_id: "", reason: "refusal test" }),
    });
    assert.equal(response.ok, true, await response.clone().text());
    const { id } = await response.json();
    explained(id);
    return id;
  };
  const refused = await block("echo refused");
  const other = await block("echo other");
  const executablePath = process.env.BROWSER_EXECUTABLE;
  browser = await chromium.launch({ headless: true, ...(executablePath ? { executablePath } : {}) });
  const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 } });
  const REFUSE_MS = 1500;
  let askedAt = null;
  let refusedAt = null;
  await context.route(`**/api/permissions/requests/${refused}/dismiss`, async (route) => {
    askedAt = Date.now();
    await delay(REFUSE_MS);
    refusedAt = Date.now();
    await route.fulfill({ status: 409, contentType: "application/json", json: { detail: "refused here" } });
  });
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.goto(origin + "/");
  const rowOf = (id) => `#sidebar li.warn-row[data-request="${id}"] .side-row`;
  const open = async (id) => {
    await page.locator(rowOf(id)).waitFor({ state: "attached" });
    await page.evaluate((selector) => document.querySelector(selector).click(), rowOf(id));
    const card = page.locator(`#next > .blocked-card[data-request="${id}"]`);
    await card.waitFor();
    return card;
  };
  const dismiss = async () => {
    const card = await open(refused);
    await card.getByRole("button", { name: "Dismiss: nothing changes and the session is not told." }).click();
  };
  const state = (id) => page.evaluate((id) => {
    const card = document.querySelector(`#next > .blocked-card[data-request="${id}"]`);
    return { card: Boolean(card), error: card?.querySelector(".request-error")?.textContent || "",
      toast: [...document.querySelectorAll(".toast")].map((el) => el.textContent).join(" | ") };
  }, id);

  await dismiss();
  await page.locator(rowOf(other)).hover();
  await page.evaluate((sel) => { document.querySelector(sel).dataset.mark = "1"; }, rowOf(other));
  for (let at = 0; askedAt === null; at++) {
    if (at > 250) throw new Error("the Dismiss never reached the server");
    await delay(20);
  }
  await delay(askedAt + REFUSE_MS - 500 - Date.now());
  const downAt = Date.now();
  await page.mouse.down();
  while (refusedAt === null && Date.now() - downAt < 2000) await delay(50);
  await delay(300);
  const during = refusedAt !== null && downAt < refusedAt;
  const kept = await page.evaluate((sel) => document.querySelector(sel)?.dataset.mark === "1", rowOf(other));
  await page.mouse.up();
  await delay(500);
  const after = await state(other);
  check(during && kept && after.card,
    `a press held while the refusal arrives keeps its row and opens its card ${JSON.stringify({ during, kept, ...after })}`);
  await open(refused);
  const back = await state(refused);
  check(back.error.includes("refused here"), `the refused card says why once opened ${JSON.stringify(back)}`);
  check(errors.length === 0, `no page errors ${JSON.stringify(errors)}`);
  console.log(failed ? `${failed} failed` : "all passed");
  process.exitCode = failed ? 1 : 0;
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
}).finally(async () => {
  await browser?.close();
  server.kill();
});
