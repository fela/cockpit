// The settings a new session starts with (SPEC SESSION-22). With Claude and Codex both on, checks:
// - the New session box shows a button per choice, the model with its effort and the account, each with its icon,
//   starting on Claude Opus 5.6 at high effort with the account picked automatically;
// - the model button opens the model picker (model_picker.cjs checks it in full); the account list marks the default
//   and shows each account's initial;
// - picking a Codex model takes Codex's default effort and drops the account;
// - the message Send makes names the agent, model and effort picked, and the picks go with the draft;
// - a message to a running session shows no such line;
// - the Add dialog offers the same settings, and the item Add makes carries them;
// - the buttons and an open list fit at 1440 px in light mode and 390 px in dark mode, with no sideways scroll or page
//   errors.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database, fake sessions; README.md says what
// it needs) with Codex turned on, and drives a headless Chromium. Prints one line per check and exits 1 when one
// failed. Screenshots go to the folder given as the first argument, when one is given.
//
// Usage, from the checkout: node tests/browser/start_options.cjs [screenshot folder]

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const shots = process.argv[2] || null;
  if (shots) fs.mkdirSync(shots, { recursive: true });
  const work = workFolder("cockpit-start-options-");
  fs.writeFileSync(path.join(work, "providers.json"), JSON.stringify(["claude", "codex"]));
  const server = spawn(path.join(__dirname, "..", "..", ".venv", "bin", "python"), [path.join(__dirname, "serve_preview.py"), work],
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
        if (request.method() === "POST" && /\/api\/(messages|items\/add)$/.test(new URL(request.url()).pathname)) {
          posted.push({ path: new URL(request.url()).pathname, body: request.postDataJSON(), status: response.status() });
        }
      });
      await page.goto(`${info.origin}/`);
      await page.waitForFunction(() => typeof ui !== "undefined" && ui.state);
      return { context, page, posted };
    };
    const wide = (page) => page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    // The start buttons under `scope` as they read, such as "Opus 5.6 high | Auto", and their icons; the Also pick (SPEC SESSION-31) is not one of them.
    const line = (page, scope) => page.evaluate((scope) => [...document.querySelectorAll(`${scope} .start-options:not(.add-also) .start-button`)]
      .map((button) => button.textContent.trim()).join(" | "), scope);
    const buttonIcons = (page, scope) => page.evaluate((scope) => [...document.querySelectorAll(`${scope} .start-options:not(.add-also) .start-button`)]
      .map((button) => [...button.querySelectorAll(".icon:not(.icon-chevron)")].map((each) => each.classList[1].slice("icon-".length))), scope);
    // Opens the list of the button `key` under `scope` and picks `value` ("" for Automatic).
    const choose = async (page, scope, key, value) => {
      await page.locator(`${scope} .start-button[data-key="${key}"]`).click();
      await page.locator(`${scope} .start-pick:has(> .start-button[data-key="${key}"]) .menu-list button[data-value="${value}"]`).click();
    };
    // Opens the model picker of the button `key` under `scope`, finds the model named `label` and picks it, at `effort`
    // when one is given.
    const chooseModel = async (page, scope, key, label, effort) => {
      await page.locator(`${scope} .model-trigger[data-key="${key}"]`).click();
      await page.locator("dialog.model-picker input").fill(label);
      const row = page.locator("dialog.model-picker .model-row")
        .filter({ has: page.locator(".model-name", { hasText: new RegExp(`^${label.replace(/[.]/g, "\\.")}$`) }) });
      if (effort) {
        await row.hover();
        await row.locator(`[data-effort="${effort}"]`).click();
      } else await row.locator(".model-name").click();
      // On a phone the first tap on a row shows its efforts, and the second picks it.
      if (await page.locator("dialog.model-picker[open]").count()) await row.locator(".model-name").click();
    };

    let { context, page, posted } = await open({ viewport: { width: 1440, height: 900 }, colorScheme: "light" });
    // SESSION-24: a project's own checkout, also one deeper in the folder, wins while the state lists it.
    const picked = await page.evaluate(() => {
      const state = { projects: [{ name: "Shop", checkout: "/dev/shop/site" }, { name: "app", checkout: null }],
        checkouts: ["/dev", "/dev/app", "/dev/shop/site"] };
      return [defaultCheckout("Shop", state), defaultCheckout("app", state), defaultCheckout(null, state),
        defaultCheckout("Shop", { ...state, checkouts: ["/dev", "/dev/app"] })];
    });
    check("a new session starts in the project's own checkout, else the one named after it, else the first",
      JSON.stringify(picked) === '["/dev/shop/site","/dev/app","/dev","/dev"]', JSON.stringify(picked));
    await page.evaluate(() => startKeyboardSession());
    const area = page.locator('#work textarea[data-key="msg:new-session"]');
    await area.fill("Look into the slow page");
    const box = page.locator("#work .composer:has(textarea[data-key='msg:new-session'])");
    await box.locator(".start-button").first().waitFor();
    check("the New session box shows a button per choice, each with its icon",
      (await line(page, "#work")) === "Opus 5.6 high | Auto"
        && JSON.stringify(await buttonIcons(page, "#work")) === '[["claude"],["meter"]]',
      `${await line(page, "#work")} ${JSON.stringify(await buttonIcons(page, "#work"))}`);
    const keys = await box.locator(".start-button").evaluateAll((buttons) => buttons.map((button) => button.dataset.key.split(":").pop()));
    check("the buttons are Model and Account", JSON.stringify(keys) === '["model","account"]', JSON.stringify(keys));
    const marked = await box.locator(".start-pick").evaluateAll((menus) =>
      menus.map((menu) => menu.querySelector(".menu-list button.picked")?.dataset.value));
    check("the account list marks the default as picked", JSON.stringify(marked) === '[""]', JSON.stringify(marked));
    await box.locator('.start-button[data-key="msg:new-session:account"]').click();
    const letters = await box.locator('.start-pick:has(> [data-key="msg:new-session:account"]) .menu-list button').evaluateAll((buttons) =>
      buttons.map((button) => button.querySelector(".menu-label").textContent.trim()));
    check("the account list offers Automatic, then W and P for the work and personal accounts",
      JSON.stringify(letters) === '["Automatic","Ppersonal","Wwork"]', JSON.stringify(letters));
    if (shots) await page.screenshot({ path: path.join(shots, "new-session-account-1440-light.png") });
    await box.locator('.start-pick:has(> [data-key="msg:new-session:account"]) .menu-list button[data-value="work"]').click();
    check("a picked account shows its letter", (await line(page, "#work")) === "Opus 5.6 high | W", await line(page, "#work"));
    check("the list closes on a pick", await page.evaluate(() => !document.querySelector("#work .start-pick[open]")), "still open");
    await chooseModel(page, "#work", "msg:new-session:model", "Opus 5.6", null);
    check("picking the model already picked keeps the other picks and focus on its button",
      (await line(page, "#work")) === "Opus 5.6 high | W"
        && await page.evaluate(() => document.activeElement.dataset.key === "msg:new-session:model"),
      await line(page, "#work"));
    await choose(page, "#work", "msg:new-session:account", "");

    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.3 Astra", null);
    const codex = await box.locator(".start-button").evaluateAll((buttons) => buttons.map((button) => button.dataset.key.split(":").pop()));
    check("picking a Codex model takes Codex's default effort and drops the account",
      (await line(page, "#work")) === "GPT-6.3 Astra high | Standard" && JSON.stringify(codex) === '["model","speed"]',
      `${await line(page, "#work")} ${JSON.stringify(codex)}`);
    check("a button left out leaves no stray text", await page.evaluate(() =>
      [...document.querySelector("#work .start-options").childNodes].every((node) => node.nodeType === Node.ELEMENT_NODE)), "text beside the buttons");
    check("focus stays on the model button", await page.evaluate(() => document.activeElement.dataset.key === "msg:new-session:model"),
      "focus moved");
    if (shots) await page.screenshot({ path: path.join(shots, "codex-default-1440-light.png") });
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.2 Sol", null);
    await choose(page, "#work", "msg:new-session:speed", "ultrafast");
    check("Sol offers Ultrafast with its included usage cost", (await line(page, "#work")) === "GPT-6.2 Sol high | Ultrafast"
      && await box.locator('.start-button[data-key="msg:new-session:speed"]').getAttribute("aria-label").then((title) => title.includes("6×")), await line(page, "#work"));
    if (shots) {
      await page.screenshot({ path: path.join(shots, "sol-ultrafast-1440-light.png") });
      await box.locator('.start-button[data-key="msg:new-session:speed"]').click();
      await page.screenshot({ path: path.join(shots, "sol-speed-menu-1440-light.png") });
      await page.keyboard.press("Escape");
    }
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.3 Astra", null);
    check("a model without Ultrafast goes back to Standard", (await line(page, "#work")).endsWith("Standard"), await line(page, "#work"));
    await box.locator('.start-button[data-key="msg:new-session:speed"]').click();
    const speeds = box.locator('.start-pick[open] button');
    check("Astra 6.3 offers Standard and Fast and shows the Fast usage rate",
      await speeds.evaluateAll((buttons) => buttons.map((button) => button.dataset.value).join(",")) === "standard,fast"
      && (await speeds.filter({ hasText: "Fast" }).innerText()).includes("2× included usage"), "unexpected speeds or usage rate");
    await page.keyboard.press("Escape");
    await choose(page, "#work", "msg:new-session:speed", "fast");
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.3 Astra", "xhigh");
    check("the buttons follow the picks", (await line(page, "#work")) === "GPT-6.3 Astra extra high | Fast", await line(page, "#work"));
    check("no sideways scroll at 1440 px", (await wide(page)) <= 0, `${await wide(page)} px`);
    if (shots) await page.screenshot({ path: path.join(shots, "new-session-codex-1440-light.png") });

    await box.locator("button[aria-label='Send']").click();
    await page.waitForFunction(() => !document.querySelector('#work textarea[data-key="msg:new-session"]')?.value, null, { timeout: 5000 })
      .catch(() => {});
    for (let waited = 0; waited < 50 && !posted.some((entry) => entry.path === "/api/messages"); waited += 1) await sleep(100);
    const sent = posted.find((entry) => entry.path === "/api/messages");
    check("Cockpit takes the message", sent && sent.status === 200, JSON.stringify(sent && sent.status));
    const target = sent && sent.body.target;
    check("Send names the agent, model and effort picked",
      target && target.new_cwd && target.provider === "codex" && target.model === "gpt-6.3-astra" && target.effort === "xhigh"
        && target.account === null && target.speed === "fast", JSON.stringify(sent && sent.body));
    check("the picks are cleared once sent", await page.evaluate(() => !ui.starts.has("msg:new-session")),
      "still set");

    // A running session's box has no start line.
    await page.evaluate(() => {
      const running = (ui.state.sessions || []).find((session) => session.alive);
      if (running) { ui.expanded.add(`msg:session:${running.session_id}`); render(false); }
    });
    const hidden = await page.evaluate(() => [...document.querySelectorAll(".composer .start-options")]
      .filter((holder) => !holder.closest(".composer").querySelector('textarea[data-key="msg:new-session"]'))
      .every((holder) => holder.hidden || !holder.offsetParent));
    check("a box that writes to a running session shows no start line", hidden, "a start line shows");

    // Picks set back to the defaults name the agent, so Cockpit starts at the defaults rather than the item's picks from Add.
    await page.evaluate(() => startKeyboardSession());
    await area.fill("Back to the defaults");
    await choose(page, "#work", "msg:new-session:account", "work");
    await choose(page, "#work", "msg:new-session:account", "");
    posted.length = 0;
    await box.locator("button[aria-label='Send']").click();
    for (let waited = 0; waited < 50 && !posted.some((entry) => entry.path === "/api/messages"); waited += 1) await sleep(100);
    const reset = posted.find((entry) => entry.path === "/api/messages");
    const resetTarget = reset && reset.body.target;
    check("picks set back to the defaults send the agent, so the item's picks from Add stay out",
      resetTarget && resetTarget.provider === "claude" && resetTarget.account === null && resetTarget.model === null,
      JSON.stringify(reset && reset.body));

    // The Add dialog.
    await page.locator(".sidebar-add").click();
    const addArea = page.locator('#add-box textarea[data-key="add:new"]');
    await addArea.waitFor();
    check("Add offers the start buttons too", (await line(page, "#add-box")) === "Opus 5.6 high | Auto", await line(page, "#add-box"));
    await chooseModel(page, "#add-box", "add:new:model", "Sonnet 5.6", "low");
    await choose(page, "#add-box", "add:new:account", "work");
    const account = "work";
    await page.locator('#add-box .start-button[data-key="add:new:account"]').click();
    await page.keyboard.press("Escape");
    check("Escape closes an open list in Add and leaves Add open",
      await page.evaluate(() => !document.querySelector("#add-box .start-pick[open]") && ui.adding
        && document.activeElement.dataset.key === "add:new:account"), "Add closed or the list stayed open");
    await page.locator('#add-box .model-trigger[data-key="add:new:model"]').click();
    await page.keyboard.press("Escape");
    check("Escape closes the model picker in Add and leaves Add open",
      await page.evaluate(() => !document.querySelector("dialog.model-picker") && ui.adding
        && document.activeElement.dataset.key === "add:new:model"), "Add closed or the picker stayed open");
    await page.locator('#add-box .start-button[data-key="add:new:account"]').click();
    await addArea.focus();
    await page.keyboard.press("Escape");
    check("Escape in Add's text box closes an open list first, and Add stays open",
      await page.evaluate(() => !document.querySelector("#add-box .start-pick[open]") && ui.adding), "Add closed or the list stayed open");
    if (shots) await page.screenshot({ path: path.join(shots, "add-1440-light.png") });
    await addArea.fill("Start options browser check");
    await addArea.press("Enter");
    await page.locator("#add-box").waitFor({ state: "hidden" });
    // The Add goes out once its Undo is no longer on offer, 6 s after Enter (UNDO_ADD_MS in app.js).
    for (let waited = 0; waited < 120 && !posted.some((entry) => entry.path === "/api/items/add"); waited += 1) await sleep(100);
    const added = posted.find((entry) => entry.path === "/api/items/add");
    check("the item Add makes carries the picks",
      added && added.status === 200 && added.body.model === "claude-sonnet-5-6" && added.body.effort === "low" && added.body.account === account
        && added.body.provider === "claude", JSON.stringify(added && added.body));

    // A refused Add keeps its picks with its words, also after a reload.
    await page.route("**/api/items/add", (route) => route.fulfill({ status: 400, contentType: "application/json",
      body: JSON.stringify({ detail: "refused for the check" }) }));
    await page.locator(".sidebar-add").click();
    await chooseModel(page, "#add-box", "add:new:model", "Sonnet 5.6", "low");
    await addArea.fill("Refused add");
    await addArea.press("Enter");
    await page.waitForFunction(() => ui.drafts.get("add:new") === "Refused add", null, { timeout: 15000 });
    await page.unroute("**/api/items/add");
    await page.reload();
    await page.waitForFunction(() => typeof ui !== "undefined" && ui.state);
    // The reload's notice of the refusal may cover the button.
    await page.evaluate(() => { if (!ui.adding) openAddBox(); });
    await addArea.waitFor();
    check("a refused Add keeps its picks after a reload", (await line(page, "#add-box")) === "Sonnet 5.6 low | Auto",
      await line(page, "#add-box"));
    await page.keyboard.press("Escape");

    // Another tab that saves its drafts keeps this tab's picks.
    await page.evaluate(() => startKeyboardSession());
    await area.fill("Two tabs");
    await chooseModel(page, "#work", "msg:new-session:model", "Haiku 5.5", null);
    const other = await context.newPage();
    await other.goto(`${info.origin}/`);
    await other.waitForFunction(() => typeof ui !== "undefined" && ui.state);
    await other.evaluate(() => { ui.drafts.set("msg:new-session", "Two tabs, more"); saveDrafts(); });
    await page.waitForFunction(() => ui.drafts.get("msg:new-session") === "Two tabs, more");
    await other.evaluate(() => { ui.drafts.set("check:other", "words"); saveDrafts(); });
    await other.close();
    await page.reload();
    await page.waitForFunction(() => typeof ui !== "undefined" && ui.state);
    const kept = await page.evaluate(() => ui.starts.get("msg:new-session"));
    check("another tab's save keeps the picks", kept && kept.model === "claude-haiku-5-5", JSON.stringify(kept));

    // A send in another tab drops the picks in an idle tab, and in a tab where the user is in that box its line shows so.
    await page.evaluate(() => startKeyboardSession());
    await area.focus();
    const tab = async () => {
      const opened = await context.newPage();
      opened.on("pageerror", (error) => errors.push(error.message));
      await opened.goto(`${info.origin}/`);
      await opened.waitForFunction(() => typeof ui !== "undefined" && ui.state);
      return opened;
    };
    const idle = await tab();
    await idle.waitForFunction(() => ui.starts.get("msg:new-session")?.model === "claude-haiku-5-5");
    const sender = await tab();
    await sender.evaluate(() => takeDraft("msg:new-session"));
    await idle.waitForFunction(() => !ui.starts.has("msg:new-session")).catch(() => {});
    check("another tab's send drops the picks in an idle tab", await idle.evaluate(() => !ui.starts.has("msg:new-session")),
      "still there");
    await page.waitForFunction(() => !ui.starts.has("msg:new-session")).catch(() => {});
    const typed = await page.evaluate(() => ({
      line: [...document.querySelectorAll("#work .start-options .start-button")].map((button) => button.textContent.trim()).join(" | "), sends: startPicks("msg:new-session", null).model,
      focused: document.activeElement.dataset.key }));
    check("in the tab where the user types in that box, the line shows what Send would start, and focus stays",
      typed.line === "Opus 5.6 high | Auto" && typed.sends === null && typed.focused === "msg:new-session", JSON.stringify(typed));

    // Another tab's switch to Codex takes the Account button away from under the user's focus; focus stays on the line.
    await box.locator('.start-button[data-key="msg:new-session:account"]').focus();
    await sender.evaluate(() => {
      ui.starts.set("msg:new-session", { provider: "codex", model: null, effort: null, account: null });
      saveDrafts();
    });
    await page.waitForFunction(() => !document.querySelector('#work .start-button[data-key="msg:new-session:account"]')).catch(() => {});
    const landed = await page.evaluate(() => ({ inLine: !!document.activeElement.closest("#work .start-options"),
      key: document.activeElement.dataset.key || document.activeElement.className }));
    check("when another tab's picks take away the focused button, focus moves to the line's first button", landed.inLine,
      JSON.stringify(landed));
    await sender.evaluate(() => { ui.starts.delete("msg:new-session"); saveDrafts(); });
    await page.waitForFunction(() => !ui.starts.has("msg:new-session"));

    // An open Add box shows the picks another tab made for it, and Add sends those, also with a start button focused;
    // a copy of a start line (a preview's) does not stop the redraw.
    await idle.evaluate(() => {
      openAddBox();
      document.querySelector("#add-box .start-button").focus();
      document.body.append(document.querySelector("#add-box .start-options").cloneNode(true));
    });
    await sender.evaluate(() => {
      ui.starts.set("add:new", { provider: null, model: "claude-sonnet-5-6", effort: "low", account: null });
      saveDrafts();
    });
    await idle.waitForFunction(() => document.querySelector("#add-box .start-options")?.textContent.includes("Sonnet")).catch(() => {});
    const sends = await idle.evaluate(() => ({ model: startPicks("add:new", null).model,
      focused: document.activeElement.classList.contains("start-button") }));
    check("an open Add box shows another tab's picks, the ones Add sends, with focus kept",
      (await line(idle, "#add-box")) === "Sonnet 5.6 low | Auto" && sends.model === "claude-sonnet-5-6" && sends.focused,
      `${await line(idle, "#add-box")} / ${JSON.stringify(sends)}`);
    await sender.evaluate(() => { ui.starts.delete("add:new"); saveDrafts(); });
    await idle.waitForFunction(() => !ui.starts.has("add:new"));

    // A refusal this page receives while Add is open puts the refused picks back, and the open Add box shows them.
    const restored = await idle.evaluate(() => {
      putBack("add:new", "Refused words", null, { provider: "codex", model: "gpt-6.1-terra", effort: "xhigh", account: null });
      return [...document.querySelectorAll("#add-box .start-options:not(.add-also) .start-button")].map((button) => button.textContent.trim()).join(" | ");
    });
    check("a refusal received while Add is open shows the picks put back", restored === "GPT-6.1 Terra extra high | Standard", restored);
    // Its words show in the open box too, and typing there keeps them.
    const addField = idle.locator('#add-box textarea[data-key="add:new"]');
    const shownWords = await addField.inputValue();
    await idle.evaluate(() => window.CockpitEditor ? window.CockpitEditor.end(document.querySelector('#add-box textarea[data-key="add:new"]'))
      : document.querySelector('#add-box textarea[data-key="add:new"]').focus());
    await idle.keyboard.type(" more");
    const typedDraft = await idle.evaluate(() => ui.drafts.get("add:new"));
    check("a refusal received while Add is open shows its words there, and typing keeps them",
      shownWords.includes("Refused words") && typedDraft.includes("Refused words"), JSON.stringify({ shownWords, typedDraft }));
    await addField.fill("");
    await idle.evaluate(() => { ui.starts.delete("add:new"); ui.drafts.delete("add:new"); saveDrafts(); });

    // An open Add box follows a change in what the setup offers: with Codex turned off, its Codex picks show as the
    // defaults Send now uses, and focus stays on the line.
    const followed = await idle.evaluate(() => {
      ui.starts.set("add:new", { provider: "codex", model: "gpt-6.1-terra", effort: "xhigh", account: null });
      drawStartLines();
      const before = [...document.querySelectorAll("#add-box .start-options:not(.add-also) .start-button")].map((button) => button.textContent.trim()).join(" | ");
      document.querySelector("#add-box .start-button").focus();
      const codex = ui.state.session_options.codex;
      delete ui.state.session_options.codex;
      render(false);
      const after = [...document.querySelectorAll("#add-box .start-options:not(.add-also) .start-button")].map((button) => button.textContent.trim()).join(" | ");
      const focused = document.activeElement.classList.contains("start-button");
      ui.state.session_options.codex = codex;
      render(false);
      ui.starts.delete("add:new");
      return { before, after, focused };
    });
    check("an open Add box redraws when the setup stops offering its picks, with focus kept",
      followed.before === "GPT-6.1 Terra extra high | Standard" && followed.after === "Opus 5.6 high | Auto" && followed.focused,
      JSON.stringify(followed));

    // Picks put back for an agent no longer enabled count as the defaults: the line shows them, Add sends them, and
    // the refused words still come back.
    const disabled = await idle.evaluate(() => {
      delete ui.state.session_options.codex;
      document.querySelector("#add-box .start-button").focus();
      let thrown = null;
      try {
        putBack("add:new", "Words for a disabled agent", null, { provider: "codex", model: "gpt-6.1-terra", effort: "xhigh", account: null });
      } catch (error) { thrown = error.message; }
      return { thrown, words: ui.drafts.get("add:new"), sends: startPicks("add:new", null),
        line: [...document.querySelectorAll("#add-box .start-options:not(.add-also) .start-button")].map((button) => button.textContent.trim()).join(" | ") };
    });
    check("picks for an agent no longer enabled count as the defaults, and the refused words still come back",
      disabled.thrown === null && (disabled.words || "").includes("Words for a disabled agent")
        && Object.values(disabled.sends).every((value) => value === null) && disabled.line === "Opus 5.6 high | Auto",
      JSON.stringify(disabled));
    await idle.evaluate(() => { ui.starts.delete("add:new"); ui.drafts.delete("add:new"); saveDrafts(); });
    // The tab sends its drafts to Cockpit a moment after the last change; closed before then, it would leave the Codex
    // picks put back above on Cockpit, and the phone's Add box below would open with them.
    for (let tries = 0; ; tries += 1) {
      const state = await (await fetch(`${info.origin}/api/state`, { headers: { cookie: `${info.name}=${info.value}` } })).json();
      if (!state.drafts.entries["starts/add:new"]) break;
      if (tries === 50) throw new Error(`Add's picks stayed on Cockpit: ${state.drafts.entries["starts/add:new"][0]}`);
      await sleep(100);
    }
    await idle.close();
    await sender.close();

    // A send a closed page left, refused on another page, puts its picks back with its words.
    await page.evaluate(() => {
      const key = "msg:new-session";
      localStorage.setItem("cockpit.drafts", "[]");
      localStorage.setItem("cockpit.draft-starts", "[]");
      // The outbox replays only entries of the signed-in user and sign-in the page names.
      const user = document.documentElement.dataset.offlineUser, until = Number(document.documentElement.dataset.offlineUntil);
      localStorage.setItem(`cockpit.outbox.${user}.${until}.start-test`, JSON.stringify({ user, until,
        path: "/api/messages", method: "POST", headers: {}, body: "{}", tryMs: 30000,
        words: { store: "cockpit.drafts", targets: "cockpit.draft-targets", starts: "cockpit.draft-starts", key, text: "Left words",
                 choice: null, picks: { provider: "codex", model: "gpt-6.1-terra", effort: "xhigh", account: null } },
        // Older than a day: the page that takes it reports it as not sent without sending it.
        at: Date.now() - 2 * 24 * 3600e3, n: 0, page: "closed-page",
      }));
    });
    await page.goto(`${info.origin}/spec`);
    await page.waitForFunction(() => (localStorage.getItem("cockpit.drafts") || "").includes("Left words"));
    const leftPicks = await page.evaluate(() => new Map(JSON.parse(localStorage.getItem("cockpit.draft-starts") || "[]")).get("msg:new-session"));
    check("a send refused on another page puts its picks back", leftPicks && leftPicks.model === "gpt-6.1-terra"
      && leftPicks.effort === "xhigh", JSON.stringify(leftPicks));
    await context.close();

    // A phone in the dark. No timer runs there: one that went a minute without input through the tabs above would veil
    // the new tab (TRACK-5), over the buttons pressed next.
    const user = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    const timed = await (await fetch(`${info.origin}/api/state`, { headers: user })).json();
    if (timed.timer) {
      const paused = await fetch(`${info.origin}/api/steps/${timed.timer.step_id}/timer/pause`, { method: "POST", headers: user });
      if (!paused.ok) throw new Error(`pausing the timer: ${paused.status} ${await paused.text()}`);
    }
    ({ context, page, posted } = await open({ viewport: { width: 390, height: 844 }, colorScheme: "dark" }));
    await page.evaluate(() => startKeyboardSession());
    await page.locator('#work textarea[data-key="msg:new-session"]').fill("Phone check");
    await page.locator('#work .start-button[data-key="msg:new-session:account"]').click();
    await sleep(200);
    const fits = await page.evaluate(() => [...document.querySelectorAll("#work .start-button, #work .start-pick[open] > .menu-list")]
      .every((each) => each.getBoundingClientRect().left >= 0 && each.getBoundingClientRect().right <= window.innerWidth));
    check("at 390 px the buttons and the last button's open list fit", fits && (await wide(page)) <= 0, `${await wide(page)} px`);
    // Scroll synchronously: a redraw can replace the menu during Playwright's stability wait.
    await page.locator("#work .start-pick[open] > .menu-list").evaluate((el) =>
      el.scrollIntoView({ behavior: "instant", block: "center", inline: "nearest" }));
    if (shots) await page.screenshot({ path: path.join(shots, "new-session-390-dark.png"), fullPage: false });
    await page.keyboard.press("Escape");
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.3 Astra", null);
    if (shots) await page.screenshot({ path: path.join(shots, "codex-default-390-dark.png") });
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.2 Sol", null);
    await page.locator('#work .start-button[data-key="msg:new-session:speed"]').click();
    const speedFits = await page.evaluate(() => {
      const bounds = document.querySelector('#work .start-pick[open] > .menu-list').getBoundingClientRect();
      return bounds.left >= 0 && bounds.right <= innerWidth && bounds.top >= 0 && bounds.bottom <= innerHeight;
    });
    check("at 390 px the Sol speed menu and usage costs fit", speedFits && (await wide(page)) <= 0, `${await wide(page)} px`);
    if (shots) await page.screenshot({ path: path.join(shots, "sol-speed-menu-390-dark.png") });
    await page.keyboard.press("Escape");
    await chooseModel(page, "#work", "msg:new-session:model", "GPT-6.3 Astra", null);
    await page.locator('#work .start-button[data-key="msg:new-session:speed"]').click();
    if (shots) await page.screenshot({ path: path.join(shots, "astra-speed-menu-390-dark.png"), animations: "disabled" });
    await page.locator('#work textarea[data-key="msg:new-session"]').fill("");
    await sleep(200);
    check("a list whose buttons hide closes, so the page's shortcuts work again",
      await page.evaluate(() => !document.querySelector("details.menu[open]") && ![...ui.open].some((each) => each.startsWith("start:"))),
      "a list stayed open");
    await page.evaluate(() => { ui.open.add("start:msg:new-session:speed"); render(); });
    check("an empty box drawn again, as after Send, opens no list left open before",
      await page.evaluate(() => !document.querySelector("details.menu[open]") && !ui.open.has("start:msg:new-session:speed")), "a list opened");
    await page.evaluate(() => openAddBox());
    await page.locator('#add-box .start-button[data-key="add:new:account"]').click();
    await sleep(200);
    const addFits = await page.evaluate(() => [...document.querySelectorAll("#add-box .start-button, #add-box .start-pick[open] > .menu-list")]
      .every((each) => each.getBoundingClientRect().left >= 0 && each.getBoundingClientRect().right <= window.innerWidth));
    check("at 390 px Add's buttons and its open Account list fit", addFits && (await wide(page)) <= 0, `${await wide(page)} px`);
    if (shots) await page.screenshot({ path: path.join(shots, "add-390-dark.png"), fullPage: false });
    await page.setViewportSize({ width: 660, height: 844 });
    await sleep(200);
    const addFitsWider = await page.evaluate(() => {
      const list = document.querySelector("#add-box .start-pick[open] > .menu-list");
      const panel = document.querySelector("#add-box .add-foot").getBoundingClientRect();
      return list && list.getBoundingClientRect().left >= panel.left && list.getBoundingClientRect().right <= panel.right;
    });
    check("at 660 px Add's open Account list stays inside the dialog", addFitsWider && (await wide(page)) <= 0, `${await wide(page)} px`);
    if (shots) await page.screenshot({ path: path.join(shots, "add-660-dark.png"), fullPage: false });
    await context.close();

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
