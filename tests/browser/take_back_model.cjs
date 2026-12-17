// Take back of a reply that changed only the effort, in a session on a model Cockpit no longer offers: the reply box
// still names the session's model. Synthetic records only; the message endpoint is intercepted, so no agent runs.
// PYTHON=/path/to/python node tests/browser/take_back_model.cjs
"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, fullState } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = process.env.PYTHON || path.join(ROOT, ".venv", "bin", "python");
const SOURCE = "22222222-2222-4222-8222-222222222222";
const SETTINGS = { provider: "claude", model: "claude-opus-4-8", effort: "medium", speed: null };
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "take-back-model-browser", "content-type": "application/json" };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function harnessUp(work, server) {
  for (const end = Date.now() + 60e3; Date.now() < end; await sleep(100)) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    const file = path.join(work, "cookie.json");
    if (!fs.existsSync(file)) continue;
    const info = JSON.parse(fs.readFileSync(file, "utf8"));
    if (await fetch(`${info.origin}/healthz`).then((res) => res.ok, () => false)) return info;
  }
  throw new Error("serve_preview.py did not become ready within 60 s");
}

async function main() {
  const work = workFolder("cockpit-take-back-model-");
  const shots = process.env.SHOTS || work;
  fs.mkdirSync(shots, { recursive: true });
  fs.writeFileSync(path.join(work, "providers.json"), JSON.stringify(["claude", "codex"]));
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], {
    env: { ...process.env, PYTHONPATH: "src" }, stdio: ["ignore", "inherit", "inherit"],
  });
  let browser;
  try {
    const info = await harnessUp(work, server);
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    for (const width of [1280, 390]) {
      const key = `note:take-back-model-${width}`;
      const response = await fetch(`${info.origin}/api/items`, { method: "PUT", headers: AGENT,
        body: JSON.stringify({ key, title: `Plan the garden shed (${width})`, priority: "urgent", sessions: [SOURCE] }) });
      assert(response.ok, `PUT /api/items: ${response.status}`);
      const item = await response.json();
      const context = await browser.newContext({ viewport: { width, height: 900 }, isMobile: width < 600, hasTouch: width < 600, reducedMotion: "reduce" });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      await context.route("**/api/state", async (route) => {
        const full = await fullState(route);
        const state = await full.response.json();
        state.sessions = state.sessions.map((session) => session.session_id === SOURCE
          ? { ...session, ...SETTINGS, settings: SETTINGS, name: "Planning the garden shed", handover: null } : session);
        await route.fulfill({ ...full, json: { ...state, providers: ["claude", "codex"], away: null, team: "" } });
      });
      let sent = null;
      await context.route("**/api/messages", async (route) => {
        if (route.request().method() !== "POST") return route.continue();
        sent = route.request().postDataJSON();
        await route.fulfill({ status: 200, json: { id: 910000 + width, state: "queued", text: sent.text, session_id: SOURCE, created_at: new Date().toISOString() } });
      });
      const page = await context.newPage();
      page.setDefaultTimeout(15e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      try {
        await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 60e3 });
        await page.waitForFunction((id) => ui.state?.items.some((row) => row.id === id), item.id);
        await page.evaluate((id) => selectItem(id), item.id);
        const draftKey = `msg:item:${item.id}`;
        const composer = page.locator(`main .composer:has(textarea[data-key="${draftKey}"])`);
        const trigger = composer.locator('[data-turn-pick="model"]');
        const dialog = page.locator("dialog.model-picker[open]");
        const words = `Use cedar for the shed floor (${width})`;
        await composer.locator("textarea").fill(words);
        assert.equal(await trigger.getAttribute("aria-label"), "Model: claude-opus-4-8, medium effort", "the box names the session's model before the reply");
        // The session's model stays a choice in the picker, so the reply can change only its effort.
        await trigger.click();
        await dialog.locator('[data-tab="claude"]').click();
        const row = dialog.locator(".model-row.picked");
        assert.equal(await row.locator(".model-name").textContent(), "claude-opus-4-8");
        // On a phone the first tap on a row shows its efforts, and the second picks one.
        if (width < 600) await row.locator(".model-name").click();
        else await row.hover();
        await row.locator('[data-effort="high"]').click();
        await dialog.waitFor({ state: "detached" });
        await composer.getByRole("button", { name: "Send", exact: true }).click();
        for (const end = Date.now() + 10e3; !sent && Date.now() < end;) await sleep(25);
        const { item_id, session_id, provider, ...options } = sent.target;
        assert.deepEqual(options, { effort: "high" }, "the reply sends only the effort");
        // What a Take back of that reply does with the server's `unsent_to` (app.js tookBack).
        await page.evaluate(({ key, text, to }) => {
          if (!restoreTarget(key, unsentTarget(to))) throw new Error("Take back did not restore the target");
          restoreDraft(key, text);
          render(false);
        }, { key: draftKey, text: words, to: { session_id, new_cwd: null, provider, options } });
        await page.evaluate((id) => selectItem(id), item.id);
        assert.equal(await composer.locator("textarea").inputValue(), words, "Take back puts the words back");
        assert.equal(await trigger.getAttribute("aria-label"), "Model: claude-opus-4-8, high effort", "after Take back the box still names the session's model, with the effort the reply chose");
        await page.screenshot({ path: path.join(shots, `take-back-model-${width}.png`) });
        assert.deepEqual(errors, [], "page logs no uncaught errors");
        console.log(`PASS ${width}px: Take back of an effort-only reply keeps the session's model in the box`);
      } finally {
        await context.close();
      }
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
    await new Promise((resolve) => server.exitCode !== null || server.signalCode !== null ? resolve() : server.once("exit", resolve));
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
