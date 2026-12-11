// Run with node tests/browser/keyboard.cjs.
// Uses an isolated database and browser profile; never touches live work or real agents.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, fullState } = require("./work.cjs");
const { spawn } = require("node:child_process");
const { chromium } = require("./playwright.cjs");
const root = path.resolve(__dirname, "../..");
const work = workFolder("cockpit-keys-");
const server = spawn(path.join(root, ".venv/bin/python"), [path.join(__dirname, "serve_keyboard.py"), work], {
  cwd: root, stdio: ["ignore", "pipe", "pipe"],
});
let serverLog = "";
server.stdout.on("data", (data) => { serverLog += data; });
server.stderr.on("data", (data) => { serverLog += data; });
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let browser;
let page;

(async () => {
  const runtime = path.join(work, "runtime.json");
  for (let at = 0; !fs.existsSync(runtime); at++) {
    if (at > 600 || server.exitCode !== null) throw new Error(`Fixture failed: ${serverLog}`);
    await delay(100);
  }
  const { origin, cookie } = JSON.parse(fs.readFileSync(runtime, "utf8"));
  for (let at = 0; ; at++) {
    try { if ((await fetch(origin + "/healthz")).ok) break; } catch {}
    if (at > 50) throw new Error(`Fixture did not listen: ${serverLog}`);
    await delay(100);
  }
  const executablePath = process.env.BROWSER_EXECUTABLE;
  browser = await chromium.launch({ headless: true, ...(executablePath ? { executablePath } : {}) });
  const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 } });
  page = await context.newPage();
  page.setDefaultTimeout(30e3);
  page.setDefaultNavigationTimeout(60000);
  const errors = [];
  const writes = [];
  page.on("pageerror", (error) => errors.push(error.message));
  // Opening a step's row holds its place (NEXT-16, `/hold`); every other write to the work counts, once: a write the
  // page sends again after a try that got no answer carries the same action id, which Cockpit does once (CODE-5).
  const actions = new Set();
  page.on("request", (request) => {
    if (request.method() === "GET" || !/\/api\/(steps|messages|items)/.test(request.url()) || /\/hold$/.test(request.url())) return;
    const action = request.headers()["x-cockpit-action"];
    if (action && actions.has(action)) return;
    if (action) actions.add(action);
    // The page starts the timer of the step its card shows (UI-19, TRACK-2); the checks count every other write.
    if (/\/timer\/start$/.test(request.url())) return;
    writes.push(request.url());
  });
  const timerStart = await fetch(origin + "/api/steps/1/timer/start", { method: "POST", headers: { Cookie: cookie, Origin: origin } });
  assert.equal(timerStart.ok, true);
  await page.goto(origin + "/");
  await page.locator("#next [data-step]").waitFor();
  const mod = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform)) ? "Meta" : "Control";
  const press = (key) => page.keyboard.press(key);
  const palette = page.getByRole("dialog", { name: "Command menu", exact: true });
  const search = page.getByRole("combobox", { name: "Search commands, work, and sessions" });

  await press(`${mod}+k`);
  await palette.waitFor();
  await press("Escape");
  await page.evaluate(() => document.activeElement?.blur());
  await press("?");
  await page.getByRole("dialog", { name: "Keyboard shortcuts", exact: true }).waitFor();
  await press("Escape");
  const timed = await (await fetch(origin + "/api/state", { headers: { Cookie: cookie } })).json();
  assert.equal(timed.timer?.step_id, 1);
  assert.equal(writes.length, 0);
  await fetch(origin + "/api/steps/1/timer/pause", { method: "POST", headers: { Cookie: cookie, Origin: origin } });
  await page.reload();
  await page.locator("#next [data-step]").waitFor();
  console.log("PASS Opening commands and help preserves the active work timer");

  await press(`${mod}+k`);
  await palette.waitFor();
  assert.equal(await search.evaluate((node) => node === document.activeElement), true);
  await search.fill("alpha");
  // The one item the words find, the session that works on it right under it, then showing the
  // matches on the page (VIEW-21).
  assert.equal(await palette.getByRole("option").count(), 3);
  assert.match(await palette.getByRole("option").first().innerText(), /Alpha list reminders/);
  assert.match(await palette.getByRole("option").nth(1).innerText(), /session 1111/);
  assert.match(await palette.getByRole("option").nth(2).innerText(), /Show matches on the page/);
  await press("Enter");
  // An item with a step for the user opens as that step on the card (VIEW-18).
  await page.locator("#next .next-card").filter({ hasText: "Alpha list reminders" }).waitFor();
  assert.equal(await palette.isVisible(), false);
  console.log("PASS Cmd+K searches live work and opens its step");

  // A word only in the to-do's summary finds the item, then the session that works on it (SESSION-3); the session stays
  // after the item even when the session's own name matches too.
  const options = async (words) => {
    await press(`${mod}+k`);
    await search.fill(words);
    await palette.getByRole("option").first().waitFor();
    // Each result is one line: its class says what it is, so the text leads with that class.
    const found = await palette.getByRole("option").evaluateAll((nodes) => nodes.map((node) => `${node.className} ${node.innerText}`));
    if (words === "skill" || words === "skill session") {
      const row = palette.getByRole("option").filter({ hasText: /^session 1111$/ });
      assert.equal(await row.count(), 1, `${words}: the work has one session row`);
      const style = await row.evaluate((node) => {
        const computed = getComputedStyle(node);
        return { marginLeft: computed.marginLeft, minHeight: computed.minHeight, height: node.getBoundingClientRect().height };
      });
      assert.equal(style.marginLeft, "18px", `${words}: session indentation ${JSON.stringify(style)}`);
      assert.equal(style.minHeight, "30px", `${words}: session minimum height ${JSON.stringify(style)}`);
      assert.ok(style.height >= 30, `${words}: session row height ${JSON.stringify(style)}`);
    }
    await press("Escape");
    await palette.waitFor({ state: "hidden" });
    return found.map((text) => text.replace(/\s+/g, " "));
  };
  for (const words of ["skill", "skill session"]) {
    const found = await options(words);
    const at = found.findIndex((text) => /^command-work .*Alpha list reminders/.test(text));
    assert.ok(at >= 0, `${words}: ${found.join(" | ")}`);
    // The session sits indented under the work it is on, as the rail lists it.
    assert.match(found[at + 1] || "", /^command-session under session 1111$/, `${words}: ${found.join(" | ")}`);
  }
  const zebra = await options("zebra");
  assert.ok(zebra.some((text) => /Prepare a grocery list/.test(text)), zebra.join(" | "));
  const walrus = await options("walrus");
  assert.ok(walrus.some((text) => /Delta list archive/.test(text)), walrus.join(" | "));
  assert.ok(!walrus.some((text) => /^command-session/.test(text)), walrus.join(" | "));
  console.log("PASS The to-do's words, its agent's summary and its open work find the item and its session");

  // Two found items, one with two sessions: every session lists indented under the best-ranked found item it is
  // on, not after both items, and showing the matches on the page comes right after the Skills page
  // the word names, as two tasks were found. The state gains a session on Beta, one more on Alpha, and words on Beta; with `many`, 60 more on Alpha,
  // which push Beta past the 60 results listed while the matches on the page keep their place.
  let many = false;
  await page.route("**/api/state**", async (route) => {
    const full = await fullState(route);
    const state = await full.response.json();
    const first = state.sessions.find((session) => session.session_id.startsWith("11111111"));
    const copy = (digits) => ({ ...first, session_id: `${digits}${first.session_id.slice(digits.length)}`, name: `session ${digits}` });
    const extra = many ? Array.from({ length: 60 }, (_, at) => copy(String(5000 + at))) : [];
    state.sessions.push(copy("2222"), copy("3333"), ...extra);
    for (const item of state.items) {
      if (item.title === "Alpha list reminders") item.priority = "urgent";
      if (item.title === "Alpha list reminders") item.sessions = [...item.sessions, copy("3333").session_id, ...extra.map((session) => session.session_id)];
      if (item.title === "Beta CSV export") Object.assign(item, { summary: "Check the export skill instructions", sessions: [copy("2222").session_id] });
    }
    await route.fulfill({ ...full, json: state });
  });
  await page.reload();
  await page.locator("#next [data-step]").waitFor();
  const grouped = await options("skill");
  assert.match(grouped[0], /^command-other command-place Skills /, grouped.slice(0, 3).join(" | "));
  assert.match(grouped[1], /^command-other Show matches/, grouped.slice(0, 3).join(" | "));
  assert.deepEqual(grouped.filter((text) => /^command-(work|session)/.test(text)), [
    "command-work Alpha list reminders", "command-session under session 1111", "command-session under session 3333",
    "command-work Beta CSV export", "command-session under session 2222",
  ]);
  // Found work looks as its row in the list at the left does: neither has a coloured dot;
  // other work than Cockpit's leads with a plain grey mark in the menu and nothing in the list, and urgent work
  // (Alpha) has a red title in the list.
  await page.locator("#sidebar .side-item").first().waitFor();
  const rows = await page.locator("#sidebar .side-item").evaluateAll((items) => Object.fromEntries(items.map((row) => [
    row.querySelector(".sidebar-title").textContent,
    { lead: row.querySelector(".sidebar-lead").childElementCount, color: getComputedStyle(row.querySelector(".sidebar-title")).color },
  ])));
  const headingIcons = await page.locator("#sidebar .sidebar-group > summary > svg.icon").count();
  assert.equal(headingIcons, await page.locator("#sidebar .sidebar-group").count(), "every group heading has its icon");
  await press(`${mod}+k`);
  await search.fill("skill");
  await palette.getByRole("option").first().waitFor();
  const menuMarks = await palette.locator(".command-work").evaluateAll((options) => Object.fromEntries(options.map((option) => [
    option.querySelector(".command-title").textContent, option.querySelector(".command-label > :first-child").className,
  ])));
  await press("Escape");
  for (const title of ["Alpha list reminders", "Beta CSV export"]) {
    assert.ok(rows[title], `${title} is in the list`);
    assert.equal(rows[title].lead, 0, `${title} has nothing at its start`);
    assert.equal(menuMarks[title], "command-mark", title);
  }
  assert.notEqual(rows["Alpha list reminders"].color, rows["Beta CSV export"].color, "urgent Alpha has a red title");
  many = true;
  await page.reload();
  await page.locator("#next [data-step]").waitFor();
  const crowded = await options("skill");
  assert.match(crowded[1], /^command-other Show matches on the page/, crowded.slice(0, 3).join(" | "));
  assert.ok(!crowded.some((text) => /Beta CSV export/.test(text)), "Beta is past the first 60");
  await page.unrouteAll({ behavior: "wait" });
  await page.reload();
  await page.locator("#next [data-step]").waitFor();
  console.log("PASS Each found session lists under the found item it is on");

  // Places come first when every word names them, also through a word that means the same or with one letter wrong,
  // each with what it holds and the clicks that reach it (UI-51).
  const config = await options("config");
  assert.match(config[0], /^command-other command-place (Settings|Inbox ranking) /, config.slice(0, 3).join(" | "));
  const costs = await options("cost");
  assert.match(costs[0], /^command-other command-place Usage Tokens, costs and limits of each account Usage tab G U$/, costs.join(" | "));
  const typed = await options("usgae");
  assert.match(typed[0], /^command-other command-place Usage /, typed.join(" | "));
  const emergency = await options("broken");
  assert.match(emergency[0], /^command-other command-place Emergency session A plain page for when this one is broken Logo menu › Emergency session$/, emergency.join(" | "));
  console.log("PASS Places come first for a synonym or a typo, with what they hold and the clicks that reach them");

  await page.goto(origin + "/");
  await page.locator("#next [data-step]").waitFor();
  await page.waitForFunction(() => location.hash === "" && window.scrollY === 0);
  // J and K move through the rows of the list at the left; the card takes no highlight.
  await press("j");
  assert.equal(await page.locator("#sidebar .keyboard-current").count(), 1);
  assert.equal(await page.locator(".keyboard-current").count(), 1);
  const first = await page.locator(".keyboard-current").evaluate((node) => node.dataset.item || node.dataset.warning);
  // The user is active on the page with a step on the card, so its timer starts (TRACK-2, UI-19).
  await page.locator("#next > [data-step].on-clock").waitFor({ timeout: 15e3 });
  await press("j");
  assert.equal(await page.locator("#sidebar li[data-item][data-step].keyboard-current").count(), 1);
  const selected = await page.locator(".keyboard-current").getAttribute("data-step");
  assert.notEqual(await page.locator(".keyboard-current").getAttribute("data-item"), first);
  await press("k");
  assert.equal(await page.locator(".keyboard-current").evaluate((node) => node.dataset.item || node.dataset.warning), first);
  await press("ArrowDown");
  assert.equal(await page.locator(".keyboard-current").getAttribute("data-step"), selected);
  const original = await page.locator(".keyboard-current").elementHandle();
  const changed = await fetch(origin + "/api/items/2", {
    method: "PATCH", headers: { Authorization: `Bearer ${"t".repeat(40)}`, "X-Cockpit-As": "keyboard-test",
      "Content-Type": "application/json" }, body: JSON.stringify({ summary: "Updated while navigating" }),
  });
  assert.equal(changed.ok, true);
  // Polled through the handle: a page-side wait on it compiles its check in the page, which the page's content
  // policy refuses once the first check comes back false.
  for (let at = 0; await original.evaluate((node) => node.isConnected); at++) {
    if (at > 80) throw new Error("The current row was not redrawn after the item changed");
    await delay(100);
  }
  await page.locator(".keyboard-current").waitFor();
  assert.equal(await page.locator(".keyboard-current").getAttribute("data-step"), selected);
  // Enter on the highlighted row puts its step on the card.
  await press("Enter");
  await page.locator(`#next > [data-step="${selected}"]`).waitFor();
  await press("r");
  // Showing another item stops the first step's timer (TRACK-6); opening the reply box writes nothing more. The
  // checks below count what typing and IME input write.
  await delay(500);
  const timerWrites = writes.map((url) => new URL(url).pathname);
  assert.deepEqual(timerWrites.filter((pathname) => !/^\/api\/steps\/\d+\/timer\/pause$/.test(pathname) || pathname.includes(`/${selected}/`)), []);
  assert.ok(timerWrites.length <= 1, JSON.stringify(timerWrites));
  writes.length = 0;
  // Focus can reach the reply box a moment after the key, so the check waits for it.
  const reply = page.locator(`#next > [data-step="${selected}"] .composer textarea[data-key="msg:step:${selected}"]`);
  for (let at = 0; !(await reply.evaluate((node) => node === document.activeElement)); at++) {
    if (at > 20) throw new Error("R did not focus the highlighted row's reply box");
    await delay(100);
  }
  console.log("PASS J/K, arrows, Enter and R navigate, open and reply to a highlighted row");
  console.log("PASS Row identity and focus survive a real polling redraw");

  await page.keyboard.type("ghexyzajk?");
  assert.equal(await page.locator("dialog[open]").count(), 0);
  assert.equal(await page.locator(".go-hint").isVisible(), false);
  assert.equal(writes.length, 0);
  await page.keyboard.press(`${mod}+a`);
  await press("Backspace");
  const field = reply;
  await press(`${mod}+k`);
  await palette.waitFor();
  await press("Escape");
  assert.equal(await field.evaluate((node) => node === document.activeElement), true);
  await page.evaluate(() => document.activeElement?.blur());
  await page.evaluate(() => document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "e", bubbles: true, isComposing: true })));
  assert.equal(writes.length, 0);
  console.log("PASS Typing and IME input trigger no actions; closing the palette restores focus");

  await press("?");
  const help = page.getByRole("dialog", { name: "Keyboard shortcuts", exact: true });
  await help.waitFor();
  await press("e"); await press("x"); await press("z");
  assert.equal(writes.length, 0);
  await press("Escape");
  await page.evaluate(() => document.activeElement?.blur());
  await press("g"); await press("x");
  assert.equal(writes.length, 0);
  assert.equal(await page.locator(".go-hint").isVisible(), false);
  console.log("PASS Help and invalid G chords do not leak destructive shortcuts");

  await press(`${mod}+k`);
  await search.fill("session 1111");
  await press("Enter");
  // A session opens as its conversation, with its message box focused.
  await page.waitForFunction(() => document.activeElement?.matches("#session-composer textarea"));
  await page.evaluate(() => document.activeElement?.blur());
  console.log("PASS The palette opens a session and focuses its composer");

  // G R opens Briefing in the layer over the page, in place of the session it showed, and Back closes the layer.
  const layer = page.locator("section.center-layer");
  await press("g"); await press("r");
  await layer.locator('iframe.center-page[src^="/briefing"]').waitFor();
  assert.equal(new URL(page.url()).pathname, "/");
  await page.goBack();
  await layer.waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).pathname, "/");
  // G U opens Usage the same way.
  await press("g"); await press("u");
  await layer.locator('iframe.center-page[src^="/usage"]').waitFor();
  console.log("PASS G R and G U open Briefing and Usage over the page, and Back closes them");

  await page.goto(origin + "/usage");
  await page.getByRole("button", { name: "Search commands", exact: true }).waitFor();
  await press(`${mod}+k`);
  await search.fill("skill");
  await palette.getByRole("option").filter({ hasText: "session 1111" }).waitFor();
  // Gamma lists no session of its own; its step goes to session 1111, which works on it too.
  await search.fill("gamma");
  await palette.getByRole("option").filter({ hasText: "session 1111" }).waitFor();
  await search.fill("beta");
  await palette.getByRole("option").filter({ hasText: "Beta CSV export" }).waitFor();
  await press("Enter");
  await page.waitForURL(/#home\/item\//);
  await page.locator("#next .next-card").filter({ hasText: "Beta CSV export" }).waitFor();
  console.log("PASS The switcher searches work from another page and follows its destination");

  // A helper page's switcher offers its Feedback key's action, which starts picking a part of the page.
  await page.goto(origin + "/usage");
  await page.getByRole("button", { name: "Search commands", exact: true }).waitFor();
  await press(`${mod}+k`);
  await search.fill("feedback");
  await palette.getByRole("option").filter({ hasText: "Feedback on part of the page" }).waitFor();
  await press("Enter");
  await page.locator("body.picking").waitFor();
  await press("Escape");
  await page.locator("body:not(.picking)").waitFor();
  console.log("PASS The switcher on a helper page offers Feedback, which starts picking");

  for (const route of ["/spec", "/skills", "/briefing", "/usage"]) {
    await page.goto(origin + route);
    await page.getByRole("button", { name: "Search commands", exact: true }).waitFor();
    await press("?");
    await help.waitFor();
    await press("Escape");
    await press("g"); await press("h");
    await page.waitForURL(origin + "/");
  }
  console.log("PASS Shared keyboard navigation and help work on Spec, Skills, Briefing and Usage");

  // An install whose part serves a helper page lists it in its state, so the menu on a helper page lists it too, and
  // choosing it goes there. A part can also give one of Cockpit's own pages more search words.
  await page.route("**/api/state**", async (route) => {
    const full = await fullState(route);
    const state = await full.response.json();
    state.helper_pages = [{ path: "/a-part-page", title: "A part's page", mark: "radar", words: "example helper" }];
    state.page_words = { "/usage": "ledger" };
    await route.fulfill({ ...full, json: state });
  });
  // The part's page, which takes part in the page-to-page transition as Cockpit's own pages do.
  await page.route("**/a-part-page", (route) => route.fulfill({
    contentType: "text/html", body: "<!doctype html><style>@view-transition { navigation: auto; }</style><title>A part's page</title>",
  }));
  await page.goto(origin + "/usage");
  await page.getByRole("button", { name: "Search commands", exact: true }).waitFor();
  await press(`${mod}+k`);
  await search.fill("ledger");
  await palette.getByRole("option").filter({ hasText: "Usage" }).waitFor();
  await search.fill("example helper");
  await palette.getByRole("option").filter({ hasText: "A part's page" }).filter({ hasText: "Logo menu › A part's page" }).waitFor();
  await press("Enter");
  await page.waitForURL(origin + "/a-part-page");
  await page.unrouteAll({ behavior: "wait" });
  await page.goto(origin + "/");
  await page.getByRole("button", { name: "Search commands", exact: true }).waitFor();
  console.log("PASS The menu lists the helper pages of the install's parts, also on another page, and goes to them; a part's search words find Usage");

  await press(`${mod}+k`);
  await search.fill("no-matching-command-zzzzzz");
  await page.getByText("No matching commands, work, or sessions.", { exact: true }).waitFor();
  await press("Enter");
  assert.equal(await palette.isVisible(), true);
  await press("Escape");
  assert.deepEqual(errors, []);
  // Each page load above may start the timer of the step it shows open, and leaving it pauses it (TRACK-2, TRACK-6),
  // as the page's tick happens to fall; nothing else writes.
  assert.deepEqual(writes.filter((url) => !/^\/api\/steps\/\d+\/timer\/(start|pause)$/.test(new URL(url).pathname)), []);
  console.log("PASS Empty search is safe, no browser errors, no work mutations");

  await press(`${mod}+k`);
  await search.fill("");
  await press("ArrowDown");
  assert.equal(await search.getAttribute("aria-activedescendant"), "cockpit-command-1");
  await press("Tab");
  assert.equal(await page.evaluate(() => document.querySelector("dialog[open]").contains(document.activeElement)), true);
  await page.emulateMedia({ colorScheme: "dark" });
  await page.screenshot({ path: path.join(work, "command-menu.png") });
  await press("Escape");
  await page.setViewportSize({ width: 390, height: 844 });
  // On a phone the item and the list are two screens; Search sits in the rail, the list screen, which the item
  // screen's bar opens (UI-56).
  await page.locator(".phone-back").click();
  await page.getByRole("button", { name: "Search commands", exact: true }).click();
  assert.equal(await page.locator(".command-dialog").evaluate((node) => node.getBoundingClientRect().right <= innerWidth), true);
  await page.screenshot({ path: path.join(work, "command-menu-mobile.png") });
  await press("Escape");
  await page.evaluate(() => document.activeElement?.blur());
  await press("?");
  await help.waitFor();
  await page.screenshot({ path: path.join(work, "shortcut-help-mobile.png") });
  console.log(`PASS Palette navigation, native focus trap, and mobile layout; screenshots in ${work}`);
})().catch(async (error) => {
  console.error(error);
  if (page) {
    console.error(await page.evaluate(() => ({ active: document.activeElement?.outerHTML.slice(0, 500),
      selection: window.getSelection()?.toString(), modal: document.querySelector("dialog[open]")?.outerHTML.slice(0, 200),
      highlighted: [...document.querySelectorAll(".keyboard-current")].map((n) => n.getAttribute("data-step")) })));
    await page.screenshot({ path: path.join(work, "failure.png") });
    console.error(`Screenshot: ${path.join(work, "failure.png")}`);
  }
  console.error(serverLog);
  process.exitCode = 1;
})
  .finally(async () => { if (browser) await browser.close(); server.kill("SIGTERM"); });
