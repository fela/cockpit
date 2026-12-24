// The model picker (SPEC SESSION-22). With Claude and Codex both on, checks:
// - the New session box names its model and effort on one button, which opens the picker, also with Ctrl+Shift+M;
// - the first tab shows a hint to star a model and three recommended models, newest first; each agent's tab lists that
//   agent's models, newest first; the search finds a model by any word and Enter picks it;
// - a row's effort button picks the model at that effort, and the box sends both;
// - a star saves to Cockpit and a double click makes the model the default, which a fresh box starts on; a slow save
//   pulses the star, and a refused one puts the star back with a notice;
// - Escape clears the search, then closes the picker and puts focus back on its button;
// - at 390 px the picker is a sheet at the bottom, the first tap on a row shows its efforts and the second picks it;
// - a starred model Cockpit no longer offers shows after the favorites, cannot be picked, and its star comes off, at
//   1440 and 390 px.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database, fake sessions; README.md says what
// it needs) with Codex turned on, and drives a headless Chromium. Prints one line per check and exits 1 when one
// failed. Screenshots go to the folder given as the first argument, when one is given.
//
// Usage, from the checkout: node tests/browser/model_picker.cjs [screenshot folder]

"use strict";

const { execFileSync, spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const PYTHON = path.join(__dirname, "..", "..", ".venv", "bin", "python");
// Adds a star to the database's model picker, as one made before its model left Cockpit's list.
const STAR_DIRECTLY = `
import json, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
stars = json.loads(conn.execute("SELECT value FROM kv WHERE key = 'model_picker'").fetchone()[0])
stars["favorites"].append(sys.argv[2])
stars["at"] += 1
conn.execute("UPDATE kv SET value = ? WHERE key = 'model_picker'", (json.dumps(stars),))
conn.commit()
`;

async function main() {
  const shots = process.argv[2] || null;
  if (shots) fs.mkdirSync(shots, { recursive: true });
  const work = workFolder("cockpit-model-picker-");
  fs.writeFileSync(path.join(work, "providers.json"), JSON.stringify(["claude", "codex"]));
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work],
    { stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    const errors = [];
    const open = async (options) => {
      const context = await browser.newContext(options);
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      page.on("pageerror", (error) => { errors.push(error.message); console.error(`  page error: ${error.stack || error.message}`); });
      const posted = [];
      page.on("response", (response) => {
        const request = response.request();
        if (request.method() === "POST" && new URL(request.url()).pathname === "/api/messages") {
          posted.push({ body: request.postDataJSON(), status: response.status() });
        }
      });
      await page.goto(`${info.origin}/`);
      await page.waitForFunction(() => typeof ui !== "undefined" && ui.state);
      return { context, page, posted };
    };
    const wide = (page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    const trigger = (page) => page.locator('#work .model-trigger[data-key="msg:new-session:model"]');
    const triggerText = async (page) => (await trigger(page).textContent()).trim();
    const rows = (page) => page.locator("dialog.model-picker .model-row .model-name").allTextContents();
    const pickerOpen = (page) => page.evaluate(() => Boolean(document.querySelector("dialog.model-picker[open]")));
    const newBox = async (page, words) => {
      await page.evaluate(() => startKeyboardSession());
      await page.locator('#work textarea[data-key="msg:new-session"]').fill(words);
      await trigger(page).waitFor();
    };

    let { context, page, posted } = await open({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    await newBox(page, "Look into the slow page");
    check("the New session box names its model and effort on one button", (await triggerText(page)) === "Opus 5.6 high",
      await triggerText(page));
    await page.locator('#work textarea[data-key="msg:new-session"]').focus();
    await page.keyboard.press("Control+Shift+M");
    await page.locator("dialog.model-picker[open]").waitFor();
    check("Ctrl+Shift+M opens the picker with the search focused",
      await page.evaluate(() => document.activeElement.matches("dialog.model-picker .model-search input")), "focus elsewhere");
    const first = await rows(page);
    check("with no stars, the first tab hints at starring and recommends the three newest models",
      await page.locator("dialog.model-picker .model-empty.start").isVisible()
        && JSON.stringify(first) === '["Opus 5.6","Sonnet 5.6","GPT-6.3 Astra"]', JSON.stringify(first));
    if (shots) { await sleep(300); await page.screenshot({ path: path.join(shots, "picker-first-1440-light.png") }); }
    await page.locator('dialog.model-picker [data-tab="claude"]').click();
    const claude = await rows(page);
    check("an agent's tab lists its models, newest first",
      JSON.stringify(claude) === '["Opus 5.6","Sonnet 5.6","Fable 5.2","Haiku 5.5","Opus 5.5"]', JSON.stringify(claude));
    check("the box's model is marked", (await page.locator("dialog.model-picker .model-row.picked .model-name").textContent()) === "Opus 5.6",
      "another row marked");
    await page.keyboard.type("sol");
    const found = await rows(page);
    check("the search finds a model by a word of its name", found[0] === "GPT-6.2 Sol", JSON.stringify(found));
    if (shots) await page.screenshot({ path: path.join(shots, "picker-search-1440-light.png") });
    await page.keyboard.press("Escape");
    check("Escape clears the search first", await pickerOpen(page)
      && await page.locator("dialog.model-picker .model-search input").inputValue() === "", "closed or kept the search");
    await page.keyboard.press("Escape");
    check("a second Escape closes the picker and puts focus back on its button", !(await pickerOpen(page))
      && await page.evaluate(() => document.activeElement.dataset.key === "msg:new-session:model"), "still open or focus elsewhere");

    await trigger(page).click();
    await page.keyboard.type("sol");
    await page.keyboard.press("Enter");
    check("Enter picks the first match, with the agent's default effort", !(await pickerOpen(page)) && (await triggerText(page)) === "GPT-6.2 Sol high",
      await triggerText(page));
    check("focus is back on the model button after a pick",
      await page.evaluate(() => document.activeElement.dataset.key === "msg:new-session:model"), "focus elsewhere");

    await trigger(page).click();
    await page.locator('dialog.model-picker [data-tab="codex"]').click();
    const astra = page.locator("dialog.model-picker .model-row", { hasText: "GPT-6.3 Astra" });
    await astra.hover();
    const efforts = await astra.locator(".model-efforts button").allTextContents();
    check("hovering a row shows its efforts, Astra 6.3 with ultra and persistent",
      JSON.stringify(efforts) === '["low","medium","high","xhigh","max","ultra","persistent"]', JSON.stringify(efforts));
    if (shots) await page.screenshot({ path: path.join(shots, "picker-efforts-1440-light.png") });
    await astra.locator('[data-effort="ultra"]').hover();
    const hoverText = page.locator("dialog.model-picker .tip:not([hidden])");
    await hoverText.waitFor({ timeout: 3000 }).catch(() => {});
    check("an effort's hover text shows above the picker", (await hoverText.textContent().catch(() => "")).includes("ultra"),
      "no hover text inside the picker");
    await astra.locator('[data-effort="ultra"]').click();
    check("an effort button picks the model at that effort", (await triggerText(page)) === "GPT-6.3 Astra ultra", await triggerText(page));
    await page.locator("#work .composer:has(textarea[data-key='msg:new-session']) button[aria-label='Send']").click();
    for (let waited = 0; waited < 50 && posted.length === 0; waited += 1) await sleep(100);
    const target = posted[0] && posted[0].body.target;
    check("Send starts the session on the model and effort picked",
      posted[0] && posted[0].status === 200 && target.provider === "codex" && target.model === "gpt-6.3-astra" && target.effort === "ultra",
      JSON.stringify(posted[0]));

    // Stars.
    const picker = async () => (await (await fetch(`${info.origin}/api/state`, { headers: { cookie: `${info.name}=${info.value}` } })).json()).model_picker;
    await newBox(page, "Stars");
    await trigger(page).click();
    const sonnet = page.locator("dialog.model-picker [data-tab='claude']");
    await sonnet.click();
    const sonnetRow = page.locator("dialog.model-picker .model-row", { hasText: "Sonnet 5.6" });
    await sonnetRow.locator(".model-star").click();
    await page.waitForFunction(() => document.querySelector("dialog.model-picker .model-star.on"));
    for (let tries = 0; tries < 30 && !(await picker()).favorites.length; tries += 1) await sleep(100);
    check("a star saves the model as a favorite", JSON.stringify((await picker()).favorites) === '["claude/claude-sonnet-5-6"]',
      JSON.stringify(await picker()));
    const haiku = page.locator("dialog.model-picker .model-row", { hasText: "Haiku 5.5" });
    await haiku.locator(".model-star").dblclick();
    await page.waitForFunction(() => document.querySelector("dialog.model-picker .model-star.default"));
    for (let tries = 0; tries < 30 && !(await picker()).default; tries += 1) await sleep(100);
    const saved = await picker();
    const colours = await page.evaluate(() => ["on", "default"].map((kind) =>
      getComputedStyle(document.querySelector(`dialog.model-picker .model-star.${kind}:not(.${kind === "on" ? "default" : "x"})`)).color));
    check("a double click on a star makes the model the default, in its own colour",
      saved.default === "claude/claude-haiku-5-5" && saved.favorites.includes("claude/claude-haiku-5-5") && colours[0] !== colours[1],
      `${JSON.stringify(saved)} ${colours}`);
    await page.keyboard.press("Escape");
    await trigger(page).click();
    const top = await rows(page);
    check("the first tab shows the favorites, newest first, then the recommended ones under a line",
      top[0] === "Sonnet 5.6" && top[1] === "Haiku 5.5" && await page.locator("dialog.model-picker .model-divider").count() === 1
        && !top.slice(2).some((name) => ["Haiku 5.5", "Sonnet 5.6"].includes(name)), JSON.stringify(top));
    if (shots) { await sleep(300); await page.screenshot({ path: path.join(shots, "picker-stars-1440-light.png") }); }
    await page.keyboard.press("Escape");
    await page.locator('#work textarea[data-key="msg:new-session"]').fill("");
    await page.evaluate(() => { ui.starts.delete("msg:new-session"); saveDrafts(); });
    await newBox(page, "Default model");
    check("a fresh box starts on the default model", (await triggerText(page)).startsWith("Haiku 5.5"), await triggerText(page));

    // A slow save pulses the star, then glows once; a refused one puts it back with a notice.
    await page.route("**/api/model-picker", async (route) => { await sleep(1600); await route.continue(); });
    await trigger(page).click();
    const opus = page.locator("dialog.model-picker .model-row", { hasText: "Opus 5.5" });
    await page.locator("dialog.model-picker [data-tab='claude']").click();
    await opus.locator(".model-star").click();
    await sleep(1300);
    const slow = await opus.locator(".model-star").getAttribute("class");
    await page.waitForFunction(() => !document.querySelector("dialog.model-picker .model-star.saving"), null, { timeout: 5000 }).catch(() => {});
    const done = await opus.locator(".model-star").getAttribute("class");
    check("a save slower than a second pulses the star, then glows once", slow.includes("saving") && slow.includes("on")
      && done.includes("saved") && !done.includes("saving"), `${slow} / ${done}`);
    await page.unroute("**/api/model-picker");
    await page.route("**/api/model-picker", (route) => route.fulfill({ status: 400, contentType: "application/json",
      body: JSON.stringify({ detail: "refused for the check" }) }));
    await opus.locator(".model-star").click();
    const error = page.locator("dialog.model-picker .model-error");
    await error.waitFor({ timeout: 5000 }).catch(() => {});
    check("a refused star change puts the star back and says why in the picker",
      (await opus.locator(".model-star").getAttribute("class")).includes("on")
        && (await error.textContent().catch(() => "")).includes("Stars not saved"), await opus.locator(".model-star").getAttribute("class"));
    await page.unroute("**/api/model-picker");
    await error.locator("button", { hasText: "Try again" }).focus();
    await page.keyboard.press("Enter");
    for (let tries = 0; tries < 30 && (await picker()).favorites.includes("claude/claude-opus-5-5"); tries += 1) await sleep(100);
    check("Enter on Try again saves the change and keeps the picker open", !(await picker()).favorites.includes("claude/claude-opus-5-5")
      && await error.count() === 0 && await pickerOpen(page), JSON.stringify(await picker()));
    // Two stars clicked quickly, one after the other, both count.
    const sonnetStar = page.locator("dialog.model-picker .model-row", { hasText: "Sonnet 5.6" }).locator(".model-star");
    await opus.locator(".model-star").click();
    await sonnetStar.click();
    const bothSaved = (stars) => stars.favorites.includes("claude/claude-opus-5-5") && !stars.favorites.includes("claude/claude-sonnet-5-6");
    for (let tries = 0; tries < 30 && !bothSaved(await picker()); tries += 1) await sleep(100);
    const both = await picker();
    check("two stars clicked quickly both change", bothSaved(both), JSON.stringify(both));
    await page.keyboard.press("Escape");
    check("no sideways scroll at 1440 px", (await wide(page)) <= 0, `${await wide(page)} px`);
    await context.close();

    // Dark desktop, for the screenshot.
    if (shots) {
      ({ context, page } = await open({ viewport: { width: 1440, height: 900 }, colorScheme: "dark" }));
      await newBox(page, "Dark");
      await trigger(page).click();
      await page.locator("dialog.model-picker .model-row").nth(2).hover();
      await page.screenshot({ path: path.join(shots, "picker-1440-dark.png") });
      await context.close();
    }

    // A phone in the dark.
    ({ context, page, posted } = await open({ viewport: { width: 390, height: 844 }, colorScheme: "dark", hasTouch: true, isMobile: true }));
    await newBox(page, "Phone check");
    await trigger(page).click();
    await page.locator("dialog.model-picker[open]").waitFor();
    await sleep(300);
    const sheet = await page.evaluate(() => {
      const box = document.querySelector("dialog.model-picker").getBoundingClientRect();
      return { left: box.left, right: box.right, bottom: box.bottom, width: innerWidth, height: innerHeight };
    });
    check("at 390 px the picker is a sheet along the bottom", sheet.left === 0 && sheet.right === sheet.width
      && Math.abs(sheet.bottom - sheet.height) < 1, JSON.stringify(sheet));
    const small = await page.evaluate(() => [...document.querySelectorAll("dialog.model-picker :is(.model-row, .model-star, .model-rail button)")]
      .filter((each) => each.getBoundingClientRect().height < 44).length);
    check("at 390 px rows, stars and tabs are at least 44 px tall", small === 0, `${small} smaller`);
    if (shots) await page.screenshot({ path: path.join(shots, "picker-390-dark.png") });
    check("at 390 px no row shows its efforts before a tap", await page.locator("dialog.model-picker .model-efforts:visible").count() === 0,
      "a row opened by itself");
    const firstRow = page.locator("dialog.model-picker .model-row").first();
    await firstRow.locator(".model-name").tap();
    check("the first tap on the picked row also only shows its efforts", await pickerOpen(page), "the picker closed");
    await page.locator('dialog.model-picker [data-tab="codex"]').tap();
    const sol = page.locator("dialog.model-picker .model-row", { hasText: "GPT-6.2 Sol" });
    await sol.tap();
    check("the first tap on a row shows its efforts and keeps the picker open",
      await pickerOpen(page) && await sol.locator(".model-efforts").isVisible()
        && (await sol.locator(".model-efforts button").first().boundingBox()).height >= 44, "closed, no efforts or small effort buttons");
    if (shots) await page.screenshot({ path: path.join(shots, "picker-tap-390-dark.png") });
    await sol.locator(".model-name").tap();
    check("the second tap picks it", !(await pickerOpen(page)) && (await triggerText(page)).startsWith("GPT-6.2 Sol"), await triggerText(page));
    // A star during a search leaves the rows where they are, so the open row stays the one tapped.
    await trigger(page).click();
    await page.locator("dialog.model-picker input").fill("gpt");
    await sol.locator(".model-name").tap();
    await sol.locator(".model-star").tap();
    await page.waitForFunction(() => [...document.querySelectorAll("dialog.model-picker .model-row")]
      .some((row) => row.textContent.includes("GPT-6.2 Sol") && row.querySelector(".model-star.on")), null, { timeout: 5000 }).catch(() => {});
    await sol.locator('[data-effort="ultra"]').tap({ timeout: 3000 }).catch(() => {});
    check("after a star during a search, the open row's effort picks that row's model", (await triggerText(page)) === "GPT-6.2 Sol ultra",
      await triggerText(page));
    check("no sideways scroll at 390 px", (await wide(page)) <= 0, `${await wide(page)} px`);
    await context.close();

    // A starred model Cockpit stopped offering. The server stars only offered models, so the star goes in directly.
    const retiredId = "claude/claude-fable-5-1";
    for (const [width, height, scheme, phone] of [[1440, 900, "light", false], [390, 844, "dark", true]]) {
      execFileSync(PYTHON, ["-c", STAR_DIRECTLY, path.join(work, "cockpit.db"), retiredId]);
      ({ context, page } = await open({ viewport: { width, height }, colorScheme: scheme, hasTouch: phone, isMobile: phone }));
      await newBox(page, "Retired star");
      const before = await triggerText(page);
      await trigger(page).click();
      const retired = page.locator("dialog.model-picker .model-row", { hasText: "claude-fable-5-1" });
      check(`at ${width} px a starred model no longer offered shows after the favorites, marked so`,
        await retired.count() === 1 && (await retired.textContent()).includes("No longer offered")
          && await retired.evaluate((row) => row.nextElementSibling.matches(".model-divider")), await retired.count());
      if (shots) { await sleep(300); await page.screenshot({ path: path.join(shots, `picker-retired-${width}-${scheme}.png`) }); }
      if (await retired.count() === 1) {
        await retired.locator(".model-name").click();
        await retired.locator(".model-name").click();
        check(`at ${width} px it cannot be picked`, await pickerOpen(page) && (await triggerText(page)) === before, await triggerText(page));
        await retired.locator(".model-star").click();
        for (let tries = 0; tries < 30 && (await picker()).favorites.includes(retiredId); tries += 1) await sleep(100);
        check(`at ${width} px its star comes off and stays off until the picker closes`, !(await picker()).favorites.includes(retiredId)
          && await retired.count() === 1 && !(await retired.locator(".model-star").isVisible()), JSON.stringify(await picker()));
        if (shots) { await sleep(300); await page.screenshot({ path: path.join(shots, `picker-retired-unstarred-${width}-${scheme}.png`) }); }
      }
      await page.keyboard.press("Escape");
      await trigger(page).click();
      check(`at ${width} px once unstarred it is gone`, await retired.count() === 0, await retired.count());
      await page.keyboard.press("Escape");
      await context.close();
    }

    check("no page errors", errors.length === 0, errors.join(" | "));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok).length;
  console.error(failed ? `${failed} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failed ? 1 : 0;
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
