// Flashcards between the steps in Next up (SPEC FLASH). README.md says what this checks.
//
// Starts serve_flashcards.py (the keyboard fixture with the flashcards part and a cards repo of three made-up cards) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/flashcards.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { execFileSync, spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function fixtureUp(work, server, log) {
  const runtime = path.join(work, "runtime.json");
  for (let at = 0; !fs.existsSync(runtime); at++) {
    if (at > 600 || server.exitCode !== null) throw new Error(`Fixture failed: ${log()}`);
    await delay(100);
  }
  const info = JSON.parse(fs.readFileSync(runtime, "utf8"));
  for (let at = 0; ; at++) {
    try { if ((await fetch(info.origin + "/healthz")).ok) return info; } catch {}
    if (at > 50) throw new Error(`Fixture did not listen: ${log()}`);
    await delay(100);
  }
}

// A picture of the page's lower part, where the toast shows.
async function toastShot(page, file) {
  const { width, height } = page.viewportSize();
  await page.screenshot({ path: file, clip: { x: 0, y: height - 220, width, height: 220 } });
}

async function until(test, ms) {
  for (const end = Date.now() + ms; Date.now() < end; await delay(100)) if (await test()) return true;
  return false;
}

// Runs `press` and waits for the notice it brings, so an Undo goes to that notice and not to one still showing from an
// earlier press.
async function newToast(page, press) {
  const before = await page.evaluate(() => ui.toastCount);
  await press();
  await page.waitForFunction((count) => ui.toastCount > count, before, { timeout: 10e3 });
}

// A mouse click as Safari makes it: the focus stays where it was, such as in a box on the card.
function clickKeepingFocus(button) {
  return button.evaluate((el) => {
    const press = { bubbles: true, cancelable: true, composed: true, isPrimary: true, pointerType: "mouse" };
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
      el.dispatchEvent(type.startsWith("pointer") ? new PointerEvent(type, press) : new MouseEvent(type, press));
    }
    el.click();
  });
}

async function main() {
  const work = workFolder("cockpit-flashcards-");
  const server = spawn(path.join(ROOT, ".venv", "bin", "python"), [path.join(__dirname, "serve_flashcards.py"), work], {
    cwd: ROOT, stdio: ["ignore", "pipe", "pipe"],
  });
  let serverLog = "";
  server.stdout.on("data", (data) => { serverLog += data; });
  server.stderr.on("data", (data) => { serverLog += data; });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  const cardFile = (id) => fs.readFileSync(path.join(work, "cards-repo", "cards", "us-history", `${id}.md`), "utf8");
  const field = (id, name) => (cardFile(id).match(new RegExp(`^${name}: ?(.*)$`, "m")) || [])[1];
  let browser = null;
  try {
    const { origin, cookie } = await fixtureUp(work, server, () => serverLog);
    browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const desktop = { extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 },
      timezoneId: "America/Los_Angeles" };
    const context = await browser.newContext(desktop);
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    page.setDefaultNavigationTimeout(60e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const board = () => page.evaluate(async () => (await (await fetch("/api/state")).json()).flashcards);
    const next = page.locator("#next");
    const calendar = next.locator('.fc[data-card="calendar-years"]');
    const watchForStep = (page) => page.evaluate(() => {
      window.stepShown = false;
      new MutationObserver(() => { if (/Review Alpha/.test(document.getElementById("next").innerText)) window.stepShown = true; })
        .observe(document.getElementById("next"), { childList: true, subtree: true, characterData: true });
    });

    // With no rating yet, the most overdue new card shows in Next up in place of the first step.
    await page.goto(origin + "/");
    await calendar.waitFor({ timeout: 15e3 });
    check("the most overdue card shows in Next up, marked new",
      await calendar.locator(".fc-newtag").isVisible() && !await calendar.locator(".fc-back").count(), await next.innerText());
    check("its front is rendered Markdown", await calendar.locator(".fc-front").innerText().then((text) => /Why does the calendar/.test(text)),
      await calendar.locator(".fc-front").innerHTML());
    check("an empty answer box shows under the question, with W beside it", await calendar.locator(".fc-answer textarea").isVisible()
      && await calendar.locator(".fc-answer textarea").inputValue() === ""
      && await calendar.locator(".fc-answer kbd").textContent() === "W", await calendar.innerHTML());
    // A card drawn while Settings hides Next up still shows a full one-line answer box when Next up comes back.
    const boxHeight = () => calendar.locator(".fc-answer textarea").evaluate((box) => box.offsetHeight);
    const shownHeight = await boxHeight();
    await page.evaluate(async () => {
      document.body.classList.add("viewing-settings");
      cockpitPart.putBack();
      render();
      await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
      document.body.classList.remove("viewing-settings");
    });
    check("a card drawn while Next up is hidden keeps its answer box one line tall", await boxHeight() === shownHeight,
      `${await boxHeight()} px, ${shownHeight} px before`);
    const seeded = await until(async () => (await board()).seed.length === 0, 10e3);
    check("the confirmed card gets its confirmation recorded as its first review", seeded, JSON.stringify((await board()).seed));
    await next.screenshot({ path: path.join(work, "flashcard-front.png") });
    // The new card's tag is a label, orange with white text in both themes, with nothing to tick.
    const tagLook = await calendar.locator(".fc-newtag").evaluate((tag) => {
      const style = getComputedStyle(tag);
      return { text: tag.textContent, tag: tag.tagName, focusable: tag.tabIndex >= 0, color: style.color, background: style.backgroundColor };
    });
    check("the new card's tag is an orange label with white text, with nothing to tick",
      tagLook.text === "New card" && tagLook.tag === "SPAN" && !tagLook.focusable && /^(rgb\(255, 255, 255\)|oklch\(1 0 0\))$/.test(tagLook.color)
      && tagLook.background !== "rgba(0, 0, 0, 0)", JSON.stringify(tagLook));
    await page.screenshot({ path: path.join(work, "flashcard-page.png") });

    // The card up next has its own row in Inbox, picked while the card shows, and the next due card a lighter row where
    // it comes up among the steps (SPEC FLASH-17). The rows are placeholders, each named Flashcard. Inbox's heading says
    // how many cards are due.
    const inbox = page.locator("#sidebar details.queue");
    const cardRow = inbox.locator('li[data-card="calendar-years"]');
    const laterRow = inbox.locator('li[data-card="senate-size"]');
    const inboxCount = async () => Number(await inbox.locator("summary .group-count").first().textContent());
    check("Inbox lists the card as a picked row named Flashcard",
      await cardRow.isVisible() && await cardRow.evaluate((row) => row.classList.contains("sel"))
        && (await cardRow.innerText()).trim() === "Flashcard", await inbox.innerText());
    // The heading counts the confirmed card once the page has a board read made after its first review saved, which can
    // come after `board()` above saw it.
    check("Inbox's heading says 2 cards are due",
      await until(async () => (await inbox.locator("summary .group-cards").textContent()) === "· 2 cards", 10e3),
      await inbox.locator("summary").innerText());
    const stepsBefore = (row) => row.evaluate((li) => {
      let count = 0;
      for (let one = li.previousElementSibling; one; one = one.previousElementSibling) if (one.matches("[data-item]")) count += 1;
      return count;
    });
    check("the next due card's row is lighter and comes after the pace's 3 steps",
      await laterRow.evaluate((row) => row.classList.contains("later")) && await stepsBefore(laterRow) === 3, await inbox.innerText());
    // Opening the first step puts it in Next up; the card's row stays and brings the card back ahead of it.
    await inbox.locator("li[data-item]", { hasText: "Alpha list reminders" }).locator(".side-row").click();
    await until(async () => !await calendar.count() && /Review Alpha/.test(await next.innerText()), 5e3);
    check("opening a step keeps the card's row, unpicked", await cardRow.isVisible()
      && !await cardRow.evaluate((row) => row.classList.contains("sel")), await inbox.innerText());
    check("opening the first step leaves every card row in its place",
      await stepsBefore(cardRow) === 0 && await stepsBefore(laterRow) === 3, await inbox.innerText());
    // The opened step's timer runs, so leaving it redraws the page before the card's row is picked.
    check("the opened step's timer runs", await until(() => page.evaluate(() => Boolean(ui.state.timer)), 5e3));
    // A card row is a placeholder: picking the lower one shows the best card, that row stands for it, and no row moves.
    const firstRow = inbox.locator("li[data-card]").nth(0);
    const secondRow = inbox.locator("li[data-card]").nth(1);
    await secondRow.locator(".side-row").click();
    check("picking the lower card row shows the best card and leaves both card rows in place", await until(async () =>
      await calendar.count() > 0 && await secondRow.evaluate((row) => row.classList.contains("sel"))
      && !await firstRow.evaluate((row) => row.classList.contains("sel"))
      && await stepsBefore(firstRow) === 0 && await stepsBefore(secondRow) === 3, 5e3), `${await next.innerText()}\n${await inbox.innerText()}`);
    // The rows share the name Flashcard, so a redraw keeps the focus by the row's key, as J/K does.
    await secondRow.locator(".side-row").focus();
    await page.evaluate(() => render(false));
    check("a redraw keeps the focus on the lower card row",
      await secondRow.evaluate((row) => row.contains(document.activeElement)), await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 120)));
    const picks = async () => [await firstRow.evaluate((row) => row.classList.contains("sel")),
      await secondRow.evaluate((row) => row.classList.contains("sel"))];
    await page.goBack();
    await until(async () => /Review Alpha/.test(await next.innerText()), 5e3);
    await page.goForward();
    check("Forward after Back picks the lower card row again", await until(async () =>
      await calendar.count() > 0 && JSON.stringify(await picks()) === "[false,true]", 5e3), JSON.stringify(await picks()));
    await firstRow.locator(".side-row").click();
    await until(async () => JSON.stringify(await picks()) === "[true,false]", 5e3);
    await page.goBack();
    check("Back from the upper card row picks the lower one again", await until(async () =>
      await calendar.count() > 0 && JSON.stringify(await picks()) === "[false,true]", 5e3), JSON.stringify(await picks()));
    await page.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await page.screenshot({ path: path.join(work, "flashcard-lower-row.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: /^Your items/ }).click();
    await page.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await page.screenshot({ path: path.join(work, "flashcard-lower-row-phone.png") });
    await secondRow.locator(".side-row").click();
    await until(async () => await calendar.isVisible(), 5e3);
    await page.setViewportSize({ width: 1280, height: 900 });
    // Opening a step puts the asked card back, so once the step leaves the card, the card comes when Inbox's top row says
    // and not ahead of the step opened after it. The step's timer runs here, so the step stays in Next up.
    await inbox.locator("li[data-item]", { hasText: "Alpha list reminders" }).locator(".side-row").click();
    await until(async () => /Review Alpha/.test(await next.innerText()), 5e3);
    await page.evaluate(() => { dropSelection(); render(false); });
    await delay(500);
    check("once a step opened over a picked card leaves the card, the picked card stays away", !await calendar.count()
      && /Review Alpha/.test(await next.innerText()) && JSON.stringify(await picks()) === "[false,false]"
      && await page.evaluate(() => window.cockpitPart.pickedRow("calendar-years") === null && ui.cardAsked === null),
      `${JSON.stringify(await picks())}\n${await next.innerText()}`);
    await secondRow.locator(".side-row").click();
    await until(async () => await calendar.count() > 0, 5e3);
    await page.evaluate(() => openWarning("no-such-warning"));
    check("opening a warning over a picked card puts the card back", await page.evaluate(() =>
      window.cockpitPart.pickedRow("calendar-years") === null && ui.cardAsked === null), await next.innerText());
    await firstRow.locator(".side-row").click();
    check("the card's row brings the card back ahead of the step the user opened",
      await until(async () => await calendar.count() > 0, 5e3) && await cardRow.evaluate((row) => row.classList.contains("sel")),
      await next.innerText());
    // A sent Add shows Inbox's top row, which is the card's while the opened step holds its place, so the card stays and
    // the step does not take it back (CONTROL-8).
    await page.locator(".sidebar-add:visible").click();
    await page.locator('#add-box textarea[data-key="add:new"]').fill("Water the plants");
    await page.locator("#add-box button.send").click();
    await until(async () => !await page.locator("#add-box").isVisible(), 5e3);
    await delay(500);
    check("a sent Add keeps the card of Inbox's top row on the card, ahead of the step the user opened",
      await calendar.count() > 0 && await cardRow.evaluate((row) => row.classList.contains("sel"))
      && await page.evaluate(() => ui.cardAsked === "calendar-years"), await next.innerText());
    // Undo takes the to-do back before it goes out, so the steps below see the same Inbox.
    check("the sent Add holds its Undo meanwhile", await page.evaluate(() => ui.addsHeld.size === 1), "");
    await page.evaluate(() => { for (const hold of ui.addsHeld.values()) hold.undo(); });
    await page.locator('#add-box textarea[data-key="add:new"]').fill("");
    await page.keyboard.press("Escape");
    await until(async () => !await page.locator("#add-box").isVisible(), 5e3);
    await firstRow.locator(".side-row").click();
    await until(async () => await calendar.count() > 0, 5e3);
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-inbox.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-inbox-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    const counted = await inboxCount();

    // Space shows the answer and the four ratings, each with the interval it would set.
    await page.keyboard.press("Space");
    await calendar.locator(".fc-back").waitFor({ timeout: 5e3 });
    const intervals = await calendar.locator(".fc-rate small").allTextContents();
    check("Space shows the back and the explanation", await calendar.locator(".fc-why").isVisible(), await calendar.innerText());
    check("each rating shows its interval", intervals.length === 4 && intervals.every((text) => /\d/.test(text)), JSON.stringify(intervals));
    check("Good has the focus", await page.evaluate(() => document.activeElement?.classList.contains("good")), "");
    check("with the answer box left empty, the sheet shows no typed answer", !await calendar.locator(".fc-yours, .fc-answer").count(),
      await calendar.innerHTML());
    await next.screenshot({ path: path.join(work, "flashcard-back.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await next.screenshot({ path: path.join(work, "flashcard-back-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });

    // R opens the box for a change, as a step's reply box; Cancel closes it.
    await page.keyboard.press("r");
    const ask = calendar.locator(".fc-ask textarea");
    check("R opens the box to ask for a change", await ask.isVisible(), await calendar.innerText());
    await next.screenshot({ path: path.join(work, "flashcard-ask.png") });
    await calendar.locator(".fc-ask").getByRole("button", { name: "Cancel" }).click();
    check("Cancel closes it", !await ask.count(), "");

    // Send sends the change on its own, unrated: the card leaves Next up and waits in Waiting, marked Editing, until an
    // edit changes it; pressing its row brings it back as it stands.
    const waiting = page.locator("#sidebar .sidebar-group.waiting");
    const waitingRow = waiting.locator('li[data-card-snoozed="calendar-years"]');
    const sentToast = /Sent: it returns once changed/;
    await page.keyboard.press("r");
    await ask.fill("Say why the year needed fixing");
    await page.emulateMedia({ colorScheme: "dark" });
    await next.screenshot({ path: path.join(work, "flashcard-ask-send-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    await newToast(page, () => calendar.locator(".fc-ask").getByRole("button", { name: "Send" }).click());
    check("Send says it sent the change", sentToast.test(await page.locator("#toast").innerText()),
      await page.locator("#toast").innerText());
    const heldOnBoard = async () => {
      const shown = await board();
      return !shown.cards.some((card) => card.id === "calendar-years") && shown.held.some((card) => card.id === "calendar-years");
    };
    check("Send takes the card out of Next up, unrated, and Cockpit keeps it out",
      !await calendar.count() && await until(heldOnBoard, 5e3), JSON.stringify(await board()));
    await toastShot(page, path.join(work, "flashcard-sent-toast.png"));
    await waiting.locator(":scope > summary").click();
    check("Waiting lists it as being edited", await until(() => waitingRow.isVisible(), 5e3)
      && /Why does the calendar[\s\S]*Editing/.test(await waitingRow.innerText()), await waiting.innerText());
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-editing.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-editing-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    const bringBackFromEditing = async (name) => {
      await waitingRow.locator(".side-row").click();
      check(name, await until(async () => await calendar.count() > 0 && !await waitingRow.count(), 10e3)
        && await until(async () => !await heldOnBoard(), 5e3), `${await next.innerText()}\n${await waiting.innerText()}`);
      await page.evaluate(() => document.activeElement?.blur());
      await page.keyboard.press("Space");
      await calendar.locator(".fc-back").waitFor({ timeout: 5e3 });
    };
    await bringBackFromEditing("pressing its Editing row brings the card back now");
    // Ctrl+Enter in the box sends too, here at phone width; Bring back on its notice brings the card back as well.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.keyboard.press("r");
    await ask.fill("And name the pope");
    await newToast(page, () => ask.press("Control+Enter"));
    check("Ctrl+Enter sends the change as Send does", !await ask.count() && !await calendar.count()
      && sentToast.test(await page.locator("#toast").innerText()), await page.locator("#toast").innerText());
    // On a phone's item screen the toast shows at the top.
    await page.screenshot({ path: path.join(work, "flashcard-sent-toast-phone.png") });
    await page.locator("#toast").getByRole("button", { name: "Bring back" }).click();
    check("Bring back on the notice brings the card back", await until(async () => await calendar.count() > 0, 10e3)
      && await until(async () => !await heldOnBoard(), 5e3), await next.innerText());
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("Space");
    await calendar.locator(".fc-back").waitFor({ timeout: 5e3 });
    await waiting.locator(":scope > summary").click();

    // X drops the new card in the cards repo, as it drops a step; Undo in the toast brings it back to Next up, ahead of a
    // step opened meanwhile.
    await page.keyboard.press("x");
    const undo = page.locator("#toast").getByRole("button", { name: "Undo" });
    await undo.waitFor({ timeout: 10e3 });
    check("X drops the card: it leaves Next up and its file says dropped",
      !await calendar.count() && await until(() => field("calendar-years", "status") === "dropped", 5e3),
      field("calendar-years", "status"));
    await inbox.locator("li[data-item]", { hasText: "Alpha list reminders" }).locator(".side-row").click();
    await until(async () => /Review Alpha/.test(await next.innerText()), 5e3);
    await undo.click();
    check("Undo brings it back ahead of the step opened meanwhile",
      await until(async () => await calendar.count() > 0, 10e3) && await cardRow.evaluate((row) => row.classList.contains("sel")),
      await next.innerText());
    check("Undo makes it active again",
      await until(() => field("calendar-years", "status") === "active", 5e3), field("calendar-years", "status"));
    check("Undo of a drop brings the card back with its answer showing, as it left", await calendar.locator(".fc-back").count() === 1,
      await calendar.innerText());

    // Undo can draw the card from a board read before the drop while a board read after it, without the card, is still on
    // its way. The card stays, ahead of the step opened meanwhile, until a board read after the Undo lists it again.
    let release = null;
    const released = new Promise((resolve) => { release = resolve; });
    let holding = false;
    await page.route("**/api/state*", async (route) => {
      const response = await route.fetch();
      const read = await response.json();
      const cards = (read.changes || read).flashcards?.cards;
      const listed = !cards || cards.some((card) => card.id === "calendar-years");
      if (!listed && !holding) { holding = true; await released; }
      await route.fulfill({ response });
    });
    await page.keyboard.press("d");
    await undo.waitFor({ timeout: 10e3 });
    await until(() => holding, 10e3);
    await inbox.locator("li[data-item]", { hasText: "Alpha list reminders" }).locator(".side-row").click();
    await until(async () => /Review Alpha/.test(await next.innerText()), 5e3);
    await undo.click();
    await until(() => field("calendar-years", "status") === "active", 5e3);
    release();
    const shownAgain = await until(async () => await calendar.count() > 0, 10e3);
    await page.waitForTimeout(1e3);
    check("Undo brings it back while a board read before it is still on its way",
      shownAgain && await calendar.count() > 0 && await cardRow.evaluate((row) => row.classList.contains("sel")), await next.innerText());
    await page.unrouteAll({ behavior: "ignoreErrors" });

    // The pace row: Fewer and More move a notch.
    const pace = calendar.locator(".fc-settings > span").first();
    check("the pace starts at one card every 3 steps", await until(async () => await pace.textContent() === "One card every 3 steps", 3e3), await pace.textContent());
    await calendar.getByRole("button", { name: "More" }).click();
    check("More moves it to every 2 steps", await until(async () => await pace.textContent() === "One card every 2 steps", 3e3), await pace.textContent());
    check("Cockpit keeps the pace", await until(async () => (await board()).pace === 2, 5e3), JSON.stringify(await board()));
    // Safari keeps the focus in the change box when Fewer is clicked; the pace changes at once and typing goes on there.
    // The card came back from Undo with its answer showing, so the change box is the one it offers.
    await calendar.getByRole("button", { name: "Ask for a change" }).click();
    const paceBox = calendar.locator(".fc-ask textarea");
    await paceBox.focus();
    await clickKeepingFocus(calendar.getByRole("button", { name: "Fewer" }));
    check("Fewer changes the pace at once while the change box keeps the focus",
      await until(async () => await pace.textContent() === "One card every 3 steps", 1e3), await pace.textContent());
    await page.keyboard.type("dz");
    check("typing after a pace change goes on in the change box",
      await paceBox.inputValue() === "dz" && await calendar.count() > 0, await next.innerText());
    await paceBox.fill("");
    await page.keyboard.press("Escape");
    await until(async () => (await board()).pace === 3, 5e3);
    // The card's ⋯ ends its meta line as a step's does: Snooze this card, its deck, one of its tags or all cards, and Drop
    // card (SPEC FLASH-16).
    const cardMenu = calendar.locator(".fc-menu");
    const menuKey = cardMenu.locator(":scope > summary");
    const opener = (words) => cardMenu.locator(".menu-opens").filter({ hasText: new RegExp(`^${words}$`) });
    const choice = (words, label) => opener(words).locator("xpath=following-sibling::div[1]").locator("button")
      .filter({ has: page.getByText(label, { exact: true }) });
    await menuKey.click();
    // Rest of today ends at 4:00, so where it falls among the other times depends on when the test runs.
    const groups = await cardMenu.locator(".menu-group").evaluateAll((all) => all.map((group) =>
      [...group.querySelectorAll(":scope > button")].map((one) => {
        const list = one.nextElementSibling?.classList.contains("menu-choices") ? one.nextElementSibling : null;
        const choices = list ? [...list.querySelectorAll(".menu-label")].map((label) => label.textContent).sort() : [];
        return [one.querySelector(".menu-label").textContent, ...choices];
      })));
    // With a new card's answer showing, Drop sits beside Ask for a change, so the ⋯ leaves it out.
    check("the ⋯ offers Snooze with a step's times, No mic, Snooze the card's deck, a tag and all cards",
      JSON.stringify(groups) === JSON.stringify([[["Snooze", "12 hours", "2 hours", "3 days", "5 minutes", "Other time…", "Rest of today"],
        ["No mic", "1 hour", "12 hours", "3 days", "3 hours"],
        ["Snooze US history cards", "1 week", "3 days", "Rest of today"],
        ["Snooze a tag for 3 days", "us", "us › founding", "us › founding › calendar"],
        ["Snooze all cards", "2 hours", "30 minutes", "Rest of today"]]]), JSON.stringify(groups));
    check("its times show once its group opens", !await choice("Snooze", "2 hours").isVisible(), "shown folded");
    const dayEnds = await page.evaluate(() => (ui.state.flashcards.day_ends || []).map((end) => when(new Date(end))));
    const dayChoices = await Promise.all([["Snooze", "Rest of today"], ["Snooze all cards", "Rest of today"],
      ["Snooze US history cards", "Rest of today"], ["Snooze US history cards", "3 days"],
      ["Snooze US history cards", "1 week"]].map(([group, label]) => choice(group, label).locator(".when").textContent()));
    check("the snooze menu uses Cockpit's review-day ends in a browser set to another time zone",
      dayChoices.every((words, index) => words === dayEnds[[0, 0, 0, 2, 6][index]]), JSON.stringify(dayChoices));
    await opener("Snooze").click();
    check("Snooze opens its times, 2 hours with Z", await choice("Snooze", "2 hours").isVisible()
      && await choice("Snooze", "2 hours").locator("kbd").textContent() === "Z", await cardMenu.innerText());
    await next.screenshot({ path: path.join(work, "flashcard-menu.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await next.screenshot({ path: path.join(work, "flashcard-menu-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    await opener("Snooze").click();
    await opener("Snooze a tag for 3 days").click();
    await next.screenshot({ path: path.join(work, "flashcard-menu-tag.png") });
    await menuKey.click();

    // Z snoozes this card for 2 hours: it leaves Next up and Cockpit keeps it out; Undo brings it back.
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("z");
    const snoozedToast = page.locator("#toast", { hasText: "Snoozed until" });
    await snoozedToast.waitFor({ timeout: 10e3 });
    const listedOnBoard = async () => (await board()).cards.some((card) => card.id === "calendar-years");
    check("Z snoozes the card: it leaves Next up and Cockpit keeps it out",
      !await calendar.count() && await until(async () => !await listedOnBoard(), 5e3), JSON.stringify(await board()));
    // Waiting lists it as it lists a snoozed step; pressing its row brings it back now.
    await waiting.locator(":scope > summary").click();
    check("Waiting lists the snoozed card with how long until it comes back", await until(() => waitingRow.isVisible(), 5e3)
      && /Why does the calendar[\s\S]*2h/.test(await waitingRow.innerText()), await waiting.innerText());
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-waiting.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-waiting-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    await waitingRow.locator(".side-row").click();
    check("pressing its row in Waiting brings the card back and takes the row away",
      await until(async () => await calendar.count() > 0 && !await waitingRow.count(), 10e3) && await until(listedOnBoard, 5e3),
      `${await next.innerText()}\n${await waiting.innerText()}`);
    await waiting.locator(":scope > summary").click();
    await menuKey.click();
    check("before the answer shows, the ⋯ ends with Drop card",
      await cardMenu.getByRole("menuitem", { name: "Drop card" }).isVisible(), await cardMenu.innerText());
    await menuKey.click();
    await page.evaluate(() => document.activeElement?.blur());
    await newToast(page, () => page.keyboard.press("z"));
    // Another tab may have snoozed the card again in words since: this Undo still names only its own snooze.
    await page.evaluate(() => {
      ui.state.flashcards.snooze_reads = { ...ui.state.flashcards.snooze_reads,
        "calendar-years": { id: "newer-read", status: "read", words: "after lunch", until: null, reason: "" } };
    });
    const undoSent = page.waitForRequest((request) => request.url().endsWith("/api/flashcards/snooze"), { timeout: 10e3 });
    await snoozedToast.getByRole("button", { name: "Undo" }).click();
    const undoBody = (await undoSent).postDataJSON();
    check("Undo of a snooze at a fixed time names no read, so a newer snooze in words stays",
      undoBody.until === null && !("read_id" in undoBody), JSON.stringify(undoBody));
    check("Undo of a snooze brings the card back", await until(async () => await calendar.count() > 0, 10e3)
      && await until(listedOnBoard, 5e3), await next.innerText());

    // Undo of a snooze from the menu brings the card back at once as it left: its answer showing under the one typed, and the
    // change request still open.
    await calendar.locator(".fc-answer textarea").fill("Founding of the city");
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press(" ");
    await calendar.locator(".fc-back").waitFor({ timeout: 5e3 });
    await page.keyboard.press("c");
    await ask.fill("Name the founder too");
    await menuKey.click();
    await opener("Snooze").click();
    await newToast(page, () => choice("Snooze", "2 hours").click());
    await snoozedToast.getByRole("button", { name: "Undo" }).click();
    const backAsLeft = async () => await calendar.locator(".fc-yours p").count() === 1
      && await calendar.locator(".fc-yours p").innerText() === "Founding of the city"
      && await ask.count() === 1 && await ask.inputValue() === "Name the founder too";
    check("Undo of a snooze brings the card back at once with its answer showing under the one typed",
      await until(backAsLeft, 1e3), await calendar.innerHTML());
    await page.evaluate(() => document.activeElement?.blur());
    await newToast(page, () => page.keyboard.press("z"));
    check("Z snoozes a card that holds a change request", !await calendar.count(), await next.innerText());
    await snoozedToast.getByRole("button", { name: "Undo" }).click();
    check("a change request typed before a snooze is back after Undo", await until(backAsLeft, 1e3)
      && await until(listedOnBoard, 5e3), await next.innerText());
    await next.screenshot({ path: path.join(work, "flashcard-kept-ask.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await next.screenshot({ path: path.join(work, "flashcard-kept-ask-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    await calendar.locator(".fc-ask").getByRole("button", { name: "Cancel" }).click();

    // Snoozing the card's deck keeps every US history card out for days; Undo brings them back.
    await menuKey.click();
    await opener("Snooze US history cards").click();
    await choice("Snooze US history cards", "3 days").click();
    const deckToast = page.locator("#toast", { hasText: "US history cards snoozed until" });
    await deckToast.waitFor({ timeout: 10e3 });
    check("snoozing the deck hides the card and Cockpit keeps the deck's cards out", !await calendar.count()
      && await until(async () => !(await board()).cards.some((card) => card.deck === "us-history"), 5e3), JSON.stringify(await board()));
    await deckToast.getByRole("button", { name: "Undo" }).click();
    check("Undo of snoozing the deck brings its cards back", await until(async () => await calendar.count() > 0, 10e3)
      && await until(listedOnBoard, 5e3), await next.innerText());

    const waitingDeck = waiting.locator('li[data-card-snoozed="deck:us-history"]');
    // While the deck is out, Next up shows the first step for seconds, and opening a step starts its timer (UI-19); the
    // step the user is on then keeps the woken cards behind it. The page treats the step as one the user paused here.
    await page.evaluate(() => { ui.pausedStepId = ui.state.queue[0].id; });
    let releaseDeckSnooze, releaseDeckWake;
    let releaseStale = () => {};
    const deckSnoozeHeld = new Promise((resolve) => { releaseDeckSnooze = resolve; });
    const deckWakeHeld = new Promise((resolve) => { releaseDeckWake = resolve; });
    await page.route("**/api/flashcards/snooze-deck", async (route) => {
      await (route.request().postDataJSON().until === null ? deckWakeHeld : deckSnoozeHeld);
      await route.continue();
    });
    try {
      await menuKey.click();
      await opener("Snooze US history cards").click();
      await choice("Snooze US history cards", "1 week").click();
      await waiting.locator(":scope > summary").click();
      check("Waiting lists the deck before its snooze saves", await until(() => waitingDeck.isVisible(), 3e3)
        && /US history cards/.test(await waitingDeck.innerText()), await waiting.innerText());
      await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-waiting-deck.png") });
      await page.setViewportSize({ width: 390, height: 844 });
      await page.getByRole("button", { name: /Your items/ }).click();
      await waitingDeck.waitFor({ timeout: 5e3 });
      await page.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
      await page.screenshot({ path: path.join(work, "flashcard-waiting-deck-phone.png") });
      await page.setViewportSize({ width: 1280, height: 900 });
      await waitingDeck.locator(".side-row").click();
      check("waking the deck removes its Waiting row before the server answers",
        await until(async () => !await waitingDeck.count(), 2e3), await waiting.innerText());
      releaseDeckSnooze();
      check("the snooze saves before its Waiting wake is sent",
        await until(async () => (await board()).snoozed_decks.some((row) => row.deck === "us-history"), 5e3),
        JSON.stringify(await board()));
      // A board read sent before the wake saves, which still lists the deck snoozed, arrives after it.
      const staleHeld = new Promise((resolve) => { releaseStale = resolve; });
      let stale = 0;
      await page.route("**/api/state*", async (route) => {
        const response = await route.fetch();
        if (!stale++) await staleHeld;
        await route.fulfill({ response });
      });
      await page.evaluate(() => { refresh(); });
      if (!await until(() => stale > 0, 10e3)) throw new Error("No board read went out before the wake");
      const woken = page.waitForResponse((response) => response.url().endsWith("/api/flashcards/snooze-deck")
        && response.request().postDataJSON().until === null);
      releaseDeckWake();
      await woken;
      await page.waitForTimeout(300);
      releaseStale();
      check("waking the deck brings its cards back to Next up, also after a board read sent before the wake",
        await until(async () => await calendar.count() > 0 && !(await board()).snoozed_decks.length, 10e3), await next.innerText());
    } finally {
      releaseDeckSnooze();
      releaseDeckWake();
      releaseStale();
      await page.unrouteAll({ behavior: "wait" });
      await page.evaluate(() => { ui.pausedStepId = null; });
    }
    if (await waiting.evaluate((group) => group.open)) await waiting.locator(":scope > summary").click();

    // Snoozing a tag keeps the cards under it out for 3 days, and the deck's other cards in; Undo brings them back.
    await menuKey.click();
    await opener("Snooze a tag for 3 days").click();
    await choice("Snooze a tag for 3 days", "us › founding").click();
    const tagToast = page.locator("#toast", { hasText: "us › founding cards snoozed until" });
    await tagToast.waitFor({ timeout: 10e3 });
    const listed = (read, id) => read.cards.some((card) => card.id === id);
    check("snoozing a tag hides the card, and Cockpit keeps the cards under the tag out and the others in", !await calendar.count()
      && await until(async () => { const read = await board(); return !listed(read, "calendar-years") && listed(read, "senate-size"); }, 5e3),
      JSON.stringify(await board()));
    await tagToast.getByRole("button", { name: "Undo" }).click();
    check("Undo of snoozing a tag brings its cards back", await until(async () => await calendar.count() > 0, 10e3)
      && await until(listedOnBoard, 5e3), await next.innerText());

    // Other time… asks when the card comes back in the user's words, as a step's does (SPEC VIEW-29). The card sleeps while
    // Cockpit reads them, and a toast then says the time Cockpit read, with Undo.
    const otherTime = async () => {
      await menuKey.click();
      await opener("Snooze").click();
      await cardMenu.getByRole("menuitem", { name: "Other time…" }).click();
    };
    const dialog = page.locator("#time-dialog");
    const wordsBox = dialog.locator(".snooze-words");
    await otherTime();
    await wordsBox.waitFor({ timeout: 5e3 });
    check("Other time… asks for the time in words, under the card's front",
      /^Why does the calendar/.test(await dialog.locator(".time-item").innerText()), await dialog.innerText());
    await wordsBox.fill("in 40 minutes");
    await page.screenshot({ path: path.join(work, "flashcard-other-time.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(work, "flashcard-other-time-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    await dialog.getByRole("button", { name: "Snooze", exact: true }).click();
    check("it snoozes the card while Cockpit reads the words",
      await until(() => page.locator("#toast", { hasText: "Snoozed while Cockpit reads “in 40 minutes”" }).isVisible(), 5e3)
        && !await calendar.count(), await page.locator("#toast").innerText());
    await waiting.locator(":scope > summary").click();
    check("Waiting says Cockpit is reading the card's time", await until(async () => /Reading/.test(await waitingRow.innerText().catch(() => "")), 5e3),
      await waiting.innerText());
    await page.locator("#sidebar").screenshot({ path: path.join(work, "flashcard-reading.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    // The phone's items panel is still open from the deck's picture above.
    await waitingRow.waitFor({ timeout: 5e3 });
    await page.screenshot({ path: path.join(work, "flashcard-reading-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    await waiting.locator(":scope > summary").click();
    const snoozedFor = async () => {
      const entry = (await board()).snoozed.find((card) => card.id === "calendar-years");
      return entry ? Math.round((new Date(entry.until) - Date.now()) / 60000) : null;
    };
    check("once read, a toast says until when, and Cockpit keeps the card snoozed for 40 minutes",
      await until(() => snoozedToast.isVisible(), 10e3) && await until(async () => Math.abs(await snoozedFor() - 40) <= 1, 5e3),
      `${await page.locator("#toast").innerText()} ${await snoozedFor()}`);
    await snoozedToast.getByRole("button", { name: "Undo" }).click();
    check("Undo of a snooze read from words brings the card back", await until(async () => await calendar.count() > 0, 10e3)
      && await until(listedOnBoard, 5e3), await next.innerText());
    // Words Cockpit can't read bring the card back to Next up, and the toast says why; Other time… on that toast opens
    // the words again.
    await otherTime();
    await wordsBox.fill("when the moon is full");
    await dialog.getByRole("button", { name: "Snooze", exact: true }).click();
    const unreadToast = page.locator("#toast", { hasText: "Not snoozed: no such event in the calendar" });
    check("words Cockpit can't read say why", await until(() => unreadToast.isVisible(), 10e3), await page.locator("#toast").innerText());
    await toastShot(page, path.join(work, "flashcard-unread.png"));
    const unreadNote = next.locator(".fc .snooze-unread");
    check("the card back in Next up says why it is not snoozed", await until(async () => await unreadNote.isVisible()
      && /Not snoozed: no such event in the calendar/.test(await unreadNote.innerText()), 5e3), await next.innerText());
    await next.screenshot({ path: path.join(work, "flashcard-unread-card.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await toastShot(page, path.join(work, "flashcard-unread-phone.png"));
    await page.setViewportSize({ width: 1280, height: 900 });
    await unreadToast.getByRole("button", { name: "Other time…" }).click();
    check("Other time… on that toast opens the words again", await until(async () => await wordsBox.isVisible()
      && await wordsBox.inputValue() === "when the moon is full", 5e3), await dialog.innerText());
    await dialog.getByRole("button", { name: "Cancel" }).click();
    check("and the card is back in Next up and out of Waiting", await until(async () => await calendar.count() > 0 && await listedOnBoard(), 5e3)
      && await until(async () => !await waitingRow.count(), 5e3), `${JSON.stringify(await board())}\n${await waiting.innerText()}`);

    await menuKey.click();
    await opener("Snooze all cards").click();
    await choice("Snooze all cards", "30 minutes").click();
    check("snoozing all cards hides the card and Next up shows the first step", await until(async () => !await calendar.count()
      && /Review Alpha/.test(await next.innerText()), 5e3), await next.innerText());
    check("Cockpit keeps all cards snoozed", await until(async () => Boolean((await board()).paused_until), 5e3), JSON.stringify(await board()));
    check("snoozing all cards takes the cards' rows out of Inbox and the cards from its heading",
      !await inbox.locator("li[data-card]").count() && !await inbox.locator("summary .group-cards").count() && await inboxCount() === counted,
      `${await inboxCount()} after ${counted}: ${await inbox.innerText()}`);
    await waiting.locator(":scope > summary").click();
    check("Waiting lists all flashcards snoozed", await until(() => waiting.locator('li[data-card-snoozed="all"]').isVisible(), 5e3),
      await waiting.innerText());
    await waiting.locator(":scope > summary").click();
    const allToast = page.locator("#toast", { hasText: "All cards snoozed until" });
    await allToast.getByRole("button", { name: "Undo" }).click();
    check("Undo of snoozing all cards ends the snooze", await until(async () => !(await board()).paused_until, 5e3),
      JSON.stringify(await board()));
    // Snoozing all cards showed the first step, which started its timer (UI-19); a step being worked on keeps cards away until
    // it is done, so the check stops it as the user would.
    let timer = null;
    await until(async () => (timer = await page.evaluate(async () => (await (await fetch("/api/state")).json()).timer)), 5e3);
    if (timer) await page.evaluate((id) => fetch(`/api/steps/${id}/timer/pause`, { method: "POST" }), timer.step_id);

    // A phone shows the same card full width.
    const phone = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 390, height: 844 },
      isMobile: true, hasTouch: true });
    const phonePage = await phone.newPage();
    phonePage.on("pageerror", (error) => errors.push(error.message));
    await phonePage.goto(origin + "/");
    // The user is still on the step shown above, though its timer stopped, so the phone shows it too (NEXT-16, FLASH-11);
    // the card comes from its row.
    check("a phone opened later shows the step the user is on", await until(async () =>
      /Review Alpha/.test(await phonePage.locator("#next").innerText()), 15e3), await phonePage.locator("#next").innerText());
    await phonePage.getByRole("button", { name: /^Your items/ }).tap();
    await phonePage.locator('#sidebar li[data-card="calendar-years"]').tap();
    const phoneCard = phonePage.locator('#next .fc[data-card="calendar-years"]');
    await phoneCard.waitFor({ timeout: 15e3 });
    await phonePage.locator("#next").screenshot({ path: path.join(work, "flashcard-front-phone.png") });
    const phoneBox = await phoneCard.locator(".fc-answer textarea").evaluate((box) => box.offsetHeight);
    check("on a phone the empty answer box is tall enough to tap", phoneBox >= 44, String(phoneBox));
    // The note saying why the card's snooze words could not be read starts below the new-card tag.
    const noteTop = await phoneCard.evaluate((card) => ({ tagBottom: card.querySelector(".fc-newtag").getBoundingClientRect().bottom,
      noteTop: card.querySelector(".snooze-unread")?.getBoundingClientRect().top }));
    check("on a phone the not-snoozed note starts below the new-card tag", noteTop.noteTop >= noteTop.tagBottom, JSON.stringify(noteTop));
    // On a phone the ⋯ opens as a sheet, as a step's does, with every entry on screen and tall enough to tap.
    const phoneMenu = phoneCard.locator(".fc-menu");
    await phoneMenu.locator(":scope > summary").tap();
    await phoneMenu.locator(".menu-opens").filter({ hasText: /^Snooze$/ }).tap();
    await phonePage.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    const menuBox = await phoneMenu.locator(".menu-list").boundingBox();
    check("on a phone the ⋯ fits the screen", menuBox && menuBox.x >= 0 && menuBox.x + menuBox.width <= 390
      && menuBox.y >= 0 && menuBox.y + menuBox.height <= 844, JSON.stringify(menuBox));
    const shortEntries = await phoneMenu.locator(".menu-list [role^=menuitem]").evaluateAll((entries) =>
      entries.filter((one) => one.getClientRects().length).map((one) => one.getBoundingClientRect().height).filter((height) => height < 44));
    check("on a phone every entry in the ⋯ is at least 44 px tall", shortEntries.length === 0, JSON.stringify(shortEntries));
    await phonePage.screenshot({ path: path.join(work, "flashcard-menu-phone.png") });
    await phoneMenu.locator(".menu-opens").filter({ hasText: /^Snooze$/ }).tap();
    await phoneMenu.locator(".menu-opens").filter({ hasText: /^Snooze a tag for 3 days$/ }).tap();
    await phonePage.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await phonePage.screenshot({ path: path.join(work, "flashcard-menu-tag-phone.png") });
    await phoneMenu.locator(":scope > summary").tap();
    await phoneCard.getByRole("button", { name: /Show answer/ }).tap();
    await phoneCard.locator(".fc-back").waitFor({ timeout: 5e3 });
    await phonePage.locator("#next").screenshot({ path: path.join(work, "flashcard-back-phone.png") });
    const wide = await phonePage.evaluate(() => document.documentElement.scrollWidth);
    check("on a phone the page does not scroll sideways", wide <= 390, `${wide} px wide`);
    const short = await phoneCard.locator(".fc-rate button, .fc-acts button").evaluateAll((buttons) =>
      buttons.map((one) => one.getBoundingClientRect().height).filter((height) => height < 44));
    check("on a phone every card button is at least 44 px tall", short.length === 0, JSON.stringify(short));
    await phonePage.getByRole("button", { name: /^Your items/ }).tap();
    const phoneRow = phonePage.locator('#sidebar li[data-card="calendar-years"]');
    await phoneRow.waitFor({ timeout: 5e3 });
    check("on a phone the list holds the card's row", (await phoneRow.innerText()).trim() === "Flashcard",
      await phoneRow.innerText());
    await phonePage.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await phonePage.screenshot({ path: path.join(work, "flashcard-inbox-phone.png") });
    // A card snoozed on a phone waits in the list's Waiting group, and its row brings it back.
    await phoneRow.tap();
    await phoneCard.waitFor({ timeout: 5e3 });
    await phoneMenu.locator(":scope > summary").tap();
    await phoneMenu.locator(".menu-opens").filter({ hasText: /^Snooze$/ }).tap();
    await phoneMenu.locator(".menu-choices button").filter({ hasText: /^2 hours/ }).first().tap();
    await phonePage.getByRole("button", { name: /^Your items/ }).tap();
    const phoneWaiting = phonePage.locator("#sidebar .sidebar-group.waiting");
    const phoneWaitingRow = phoneWaiting.locator('li[data-card-snoozed="calendar-years"]');
    await phoneWaiting.locator(":scope > summary").tap();
    check("on a phone Waiting lists the snoozed card", await until(() => phoneWaitingRow.isVisible(), 5e3),
      await phoneWaiting.innerText());
    await phonePage.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await phonePage.screenshot({ path: path.join(work, "flashcard-waiting-phone.png") });
    check("on a phone the snooze saves",
      await until(async () => (await board()).snoozed.some((card) => card.id === "calendar-years"), 10e3),
      JSON.stringify(await board()));
    await phoneWaitingRow.locator(".side-row").tap();
    check("on a phone its row in Waiting brings the card back",
      await until(async () => await listedOnBoard() && !(await board()).snoozed.length, 10e3), JSON.stringify(await board()));
    // On a phone the answer box has 16 px type, so the page does not zoom into it.
    await phoneCard.waitFor({ timeout: 10e3 });
    const phoneTyped = phoneCard.locator(".fc-answer textarea");
    await phoneTyped.fill("It counts from the founding of the city, which writers dated to 753 BC");
    check("on a phone the answer box uses 16 px type", await phoneTyped.evaluate((box) => getComputedStyle(box).fontSize) === "16px",
      await phoneTyped.evaluate((box) => getComputedStyle(box).fontSize));
    await phonePage.evaluate(() => document.activeElement?.blur());
    await phonePage.locator("#next").screenshot({ path: path.join(work, "flashcard-answer-phone.png") });
    await phoneCard.getByRole("button", { name: /Show answer/ }).tap();
    await phoneCard.locator(".fc-yours").waitFor({ timeout: 5e3 });
    await phonePage.locator("#next").screenshot({ path: path.join(work, "flashcard-answer-back-phone.png") });
    await phone.close();
    // The phone showed the first step while the card was snoozed, which may have started its timer or held the step in
    // Next up (NEXT-16); stop the timer as above, and ask for the card from its row as the user would.
    timer = await page.evaluate(async () => (await (await fetch("/api/state")).json()).timer);
    if (timer) await page.evaluate((id) => fetch(`/api/steps/${id}/timer/pause`, { method: "POST" }), timer.step_id);

    // Snooze all took the card away with an answer in its box; asked for again from its row, the card still has it.
    await cardRow.locator(".side-row").click();
    await calendar.waitFor({ timeout: 15e3 });
    check("an answer typed before Snooze all is back in the box after Undo",
      await calendar.locator(".fc-answer textarea").inputValue() === "Founding of the city", await calendar.innerHTML());

    // 3 rates it Good, which confirms the new card in the cards repo and records the review.
    await page.reload();
    await cardRow.locator(".side-row").click();
    await calendar.waitFor({ timeout: 15e3 });

    // W puts the cursor in the answer box (SPEC FLASH-18); what is typed there survives a new board and Escape, and Enter
    // shows the card's answer below the typed one, with Good focused.
    const typed = calendar.locator(".fc-answer textarea");
    const typing = () => typed.evaluate((box) => document.activeElement === box && [box.value, box.selectionStart, box.offsetHeight]);
    const oneLine = await typed.evaluate((box) => box.offsetHeight);
    await page.keyboard.press("w");
    check("W puts the cursor in the answer box without typing in it", JSON.stringify(await typing()) === JSON.stringify(["", 0, oneLine]),
      JSON.stringify(await typing()));
    const showKey = () => calendar.locator(".fc-show kbd").textContent();
    check("with the cursor in the box, Show answer names Enter", await showKey() === "Enter", await showKey());
    await page.keyboard.type("It counts from the founding");
    await page.keyboard.press("Shift+Enter");
    await page.keyboard.type("of the city");
    for (let left = 0; left < 5; left++) await page.keyboard.press("ArrowLeft");
    const answerText = "It counts from the founding\nof the city";
    const before = await typing();
    check("Shift+Enter starts a new line and the box grows with it", before && before[0] === answerText && before[2] > oneLine,
      JSON.stringify([before, oneLine]));
    // A new pace on the server gives the next state a new board.
    const paceShown = calendar.locator(".fc-settings > span").first();
    const paceWords = await paceShown.textContent();
    const putShift = (shift) => page.evaluate((shift) => fetch("/api/flashcards/settings", { method: "PUT",
      headers: { "content-type": "application/json" }, body: JSON.stringify({ shift, paused_until: null, back_to_back: false }) }), shift);
    const shift = (await board()).shift;
    const putAt = await page.evaluate(() => Date.now());
    await putShift(shift + 1);
    const arrived = await until(() => page.evaluate((putAt) => ui.stateAskedAt > putAt, putAt), 15e3);
    check("a new board while typing leaves the card, the typed answer, its focus and the caret alone",
      arrived && await paceShown.textContent() === paceWords && JSON.stringify(await typing()) === JSON.stringify(before),
      JSON.stringify([arrived, await typing(), before]));
    await page.keyboard.press("Escape");
    check("Escape leaves the box and keeps the text", !await typing() && await typed.inputValue() === answerText
      && await calendar.count() === 1, await calendar.innerText());
    check("with the box left, Show answer names Space", await showKey() === "Space", await showKey());
    const redrawn = await until(async () => await paceShown.textContent() !== paceWords, 15e3);
    check("once the box is left, the new board redraws the card and keeps the typed answer",
      redrawn && await typed.inputValue() === answerText, JSON.stringify([redrawn, await typed.inputValue()]));
    await putShift(shift);
    await until(async () => await paceShown.textContent() === paceWords, 15e3);
    await page.keyboard.press("w");
    const again = await typing();
    check("W comes back to the box with the caret at the end", again && again[1] === answerText.length, JSON.stringify(again));
    await next.screenshot({ path: path.join(work, "flashcard-answer.png") });
    await page.keyboard.press("Enter");
    await calendar.locator(".fc-back").waitFor({ timeout: 5e3 });
    const yours = calendar.locator(".fc-yours");
    const shownYours = await yours.evaluate((el) => [el.querySelector("span").textContent, el.querySelector("p").innerText,
      el.compareDocumentPosition(el.parentElement.querySelector(".fc-back")) === Node.DOCUMENT_POSITION_FOLLOWING]);
    check("Enter shows the answer below the typed one, with Good focused",
      JSON.stringify(shownYours) === JSON.stringify(["You wrote", answerText, true]) && !await typed.count()
      && await page.evaluate(() => document.activeElement?.classList.contains("good")),
      JSON.stringify([shownYours, await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 80))]));
    await next.screenshot({ path: path.join(work, "flashcard-answer-back.png") });
    await page.emulateMedia({ colorScheme: "dark" });
    await next.screenshot({ path: path.join(work, "flashcard-answer-back-dark.png") });
    await page.emulateMedia({ colorScheme: "light" });
    // An opened view covers Next up; the card's keys wait for it to close.
    await page.evaluate(() => openCenter("time"));
    await page.keyboard.press("d");
    await delay(1000);
    check("with a view open, D leaves the card alone", await calendar.count() === 1 && field("calendar-years", "status") !== "dropped",
      cardFile("calendar-years"));
    await page.evaluate(() => closeCenter(true));
    await page.keyboard.press("Shift+D");
    await page.keyboard.press("Shift+Z");
    await delay(1000);
    check("Shift+D and Shift+Z leave the card alone", await calendar.count() === 1 && field("calendar-years", "status") !== "dropped"
      && !(await board()).snoozed.length, cardFile("calendar-years"));
    await next.screenshot({ path: path.join(work, "flashcard-new-answer.png") });
    await page.keyboard.press("3");
    check("rating it leaves Next up to the first step", await until(async () => !await calendar.count()
      && /Review Alpha/.test(await next.innerText()), 5e3), await next.innerText());
    // The weekly check reads the typed answers through the route behind `cockpit flashcards answers`.
    const since = new Date(Date.now() - 86400e3).toISOString().slice(0, 10);
    const typedAnswers = () => page.evaluate(async (since) => (await fetch(`/api/flashcards/answers?since=${since}`)).json(), since);
    let stored = [];
    check("the rating saves the typed answer with the review", await until(async () => (stored = await typedAnswers()).length > 0, 5e3)
      && stored.length === 1 && stored[0].card_id === "calendar-years" && stored[0].answer === answerText
      && stored[0].rating === 3, JSON.stringify(stored));
    check("rating a new card with no change request confirms it in its file", await until(() => Boolean(field("calendar-years", "confirmed")), 5e3),
      cardFile("calendar-years"));
    // The confirmation and the review are separate saves, so the board can list the card for a moment after its file changes.
    let after = null;
    const rated = await until(async () => {
      after = await board();
      return !after.cards.some((card) => card.id === "calendar-years") && after.ready === false;
    }, 5e3);
    check("the rated card is no longer due, and the next card waits for 3 finished steps", rated, JSON.stringify(after));
    const firstCardRow = inbox.locator("li[data-card]").first();
    check("Inbox lists the next card after 3 steps, as its first card row", await until(async () => await firstCardRow.evaluate((row) => !row.classList.contains("later")) && await stepsBefore(firstCardRow) === 3, 5e3),
      await inbox.innerText());
    // A card row brings the best card up now, ahead of the steps before the row, and the row stays where it was.
    const bestId = await firstCardRow.getAttribute("data-card");
    await firstCardRow.locator(".side-row").click();
    check("a card row brings the board's first card to Next up and keeps its place", await until(async () =>
      await next.locator(`.fc[data-card="${bestId}"]`).count() > 0 && await firstCardRow.evaluate((row) => row.classList.contains("sel"))
      && await stepsBefore(firstCardRow) === 3, 5e3), `${await next.innerText()}\n${await inbox.innerText()}`);
    // Back leaves the picked card, and Forward brings it back.
    const pickedCard = next.locator(`.fc[data-card="${bestId}"]`);
    await page.goBack();
    check("Back from a picked card leaves it", await until(async () => await pickedCard.count() === 0, 5e3), await next.innerText());
    await page.goForward();
    check("Forward returns to the picked card", await until(async () => await pickedCard.count() > 0
      && await firstCardRow.evaluate((row) => row.classList.contains("sel")), 5e3), await next.innerText());

    // Undo in the rating's notice takes the rating back: the card shows again, ready now, unconfirmed and marked new.
    const ratedToast = page.locator("#toast", { hasText: /Rated Good: back in \d/ });
    check("the notice says the rating and when the card is back", await ratedToast.isVisible(), await page.locator("#toast").innerText());
    await page.screenshot({ path: path.join(work, "flashcard-rated.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(work, "flashcard-rated-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    // The card is back before Cockpit answers the Undo, as it was when rated: its answer showing, under what the user typed.
    let answerUndo = null;
    const undoAnswered = new Promise((resolve) => { answerUndo = resolve; });
    await page.route("**/api/flashcards/undo-review", async (route) => {
      await undoAnswered;
      await route.continue();
    });
    await ratedToast.getByRole("button", { name: "Undo" }).click();
    check("Undo of a rating brings the card back before Cockpit answers", await until(async () => await calendar.count() > 0, 1e3),
      await next.innerText());
    check("Undo of a rating brings the card back with its answer showing under the one the user typed",
      await calendar.locator(".fc-back").count() === 1 && await calendar.locator(".fc-yours p").innerText() === answerText,
      await calendar.innerHTML());
    await next.screenshot({ path: path.join(work, "flashcard-undone.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    // The page is still on the phone's list screen from the deck's Waiting check, so its picked row goes back to the card.
    await inbox.locator("li.sel > .side-row").click();
    await page.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await page.screenshot({ path: path.join(work, "flashcard-undone-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    answerUndo();
    check("Undo of a rating takes back its confirmation and makes the card due again",
      await until(async () => !field("calendar-years", "confirmed")
        && (await board()).cards.some((card) => card.id === "calendar-years"), 5e3), cardFile("calendar-years"));
    await page.unroute("**/api/flashcards/undo-review");
    await page.waitForTimeout(1e3);
    check("the card stays once Cockpit lists it again", await calendar.locator(".fc-back").count() === 1, await next.innerText());
    check("it shows marked new again", await calendar.locator(".fc-newtag").isVisible(), await calendar.innerText());
    // E rates Good once the answer shows, as it closes a step.
    await page.keyboard.press("e");
    check("E rates it Good and confirms it again", await until(async () => !await calendar.count()
      && await page.locator("#toast", { hasText: "Rated Good" }).isVisible()
      && Boolean(field("calendar-years", "confirmed")), 5e3), cardFile("calendar-years"));
    await until(async () => !(await board()).cards.some((card) => card.id === "calendar-years"), 5e3);

    // More past "after every step" shows the due cards back to back: a rating brings the next card, not the first step.
    fs.writeFileSync(path.join(work, "cards-repo", "cards", "us-history", "census-counts.md"), [
      "---", "id: census-counts", "deck: us-history", "type: basic", "tags: []", "status: active",
      "created: 2026-11-01T09:00:00Z", "confirmed: ", "related: []", "---", "", "## Front", "",
      "How often does the United States take a **census**?", "", "## Back", "", "Every ten years.", ""].join("\n"));
    // Drop commits the card's file, so the new card is committed as the flashcards session would.
    for (const args of [["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "Card"]]) {
      execFileSync("git", args, { cwd: path.join(work, "cards-repo") });
    }
    // The rating showed the first step, which starts its timer (UI-19); stop it, as after Snooze all above.
    await until(async () => (timer = await page.evaluate(async () => (await (await fetch("/api/state")).json()).timer)), 5e3);
    if (timer) await page.evaluate((id) => fetch(`/api/steps/${id}/timer/pause`, { method: "POST" }), timer.step_id);
    await page.evaluate(() => fetch("/api/flashcards/settings", { method: "PUT", headers: { "content-type": "application/json" },
      body: JSON.stringify({ shift: 0, paused_until: null, back_to_back: true }) }));
    // Opened afresh, as a reload would show the card picked above again; Chrome reloads a page sent to its own address.
    const address = page.url();
    await page.goto("about:blank");
    await page.goto(address);
    // The user is still on the step the rating showed, so the reload shows it (VIEW-36, FLASH-11); the card comes from its row.
    check("a reload shows the step the user is on, not a due card", await until(async () =>
      /Review Alpha/.test(await next.innerText()) && !await next.locator(".fc").count(), 15e3), await next.innerText());
    await inbox.locator("li[data-card] .side-row").first().click();
    const anyCard = next.locator(".fc");
    await anyCard.waitFor({ timeout: 15e3 });
    const paceNow = anyCard.locator(".fc-settings > span").first();
    check("the pace says cards back to back", await until(async () => await paceNow.textContent() === "Cards back to back", 3e3), await paceNow.textContent());
    await anyCard.getByRole("button", { name: "Fewer" }).click();
    check("Fewer goes to one card after every step", await until(async () => await paceNow.textContent() === "One card after every step", 3e3), await paceNow.textContent());
    await anyCard.getByRole("button", { name: "More" }).click();
    check("More from there goes back to back", await until(async () => await paceNow.textContent() === "Cards back to back", 3e3), await paceNow.textContent());
    check("back to back is the last notch", await anyCard.getByRole("button", { name: "More" }).isDisabled(), "");
    check("Cockpit keeps back to back", await until(async () => (await board()).back_to_back === true, 5e3), JSON.stringify(await board()));
    await next.screenshot({ path: path.join(work, "flashcard-back-to-back.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(work, "flashcard-back-to-back-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });
    // Back to back, the card after a dropped one takes its place; Undo gives the place back to the dropped card. D drops
    // a card also before its answer shows, as Drop card in its ⋯ does.
    const shownId = () => anyCard.evaluateAll(([card]) => card?.dataset.card ?? null);
    const droppedId = await shownId();
    await page.keyboard.press("d");
    const undoDrop = page.locator("#toast").getByRole("button", { name: "Undo" });
    await undoDrop.waitFor({ timeout: 10e3 });
    check("D drops a card before its answer shows, and back to back the next card takes its place",
      await until(async () => ![droppedId, null].includes(await shownId()), 5e3),
      await next.innerText());
    const followingId = await shownId();
    await anyCard.getByRole("button", { name: /Show answer/ }).click();
    await anyCard.getByRole("button", { name: /Ask for a change/ }).click();
    const keptAsk = anyCard.locator(".fc-ask textarea");
    await keptAsk.fill("Keep the draft on the following card");
    await undoDrop.click();
    check("Undo back to back brings the dropped card back in place of the one that followed it",
      await until(async () => (await shownId()) === droppedId, 10e3),
      await next.innerText());
    await page.keyboard.press("d");
    await undoDrop.waitFor({ timeout: 10e3 });
    await until(async () => (await shownId()) === followingId, 5e3);
    await anyCard.getByRole("button", { name: /Show answer/ }).click();
    check("Undo back to back keeps the draft typed on the card that followed",
      (await shownId()) === followingId && await keptAsk.count() === 1
      && await keptAsk.inputValue() === "Keep the draft on the following card", await next.innerText());
    if (await keptAsk.count()) await anyCard.getByRole("button", { name: "Cancel" }).click();
    await undoDrop.click();
    await until(async () => (await shownId()) === droppedId, 10e3);

    // A change request typed before a snooze Cockpit refuses, after the next card took its place, is back with its card.
    await anyCard.getByRole("button", { name: /Show answer/ }).click();
    await anyCard.locator(".fc-back").waitFor({ timeout: 5e3 });
    await page.keyboard.press("c");
    await anyCard.locator(".fc-ask textarea").fill("Name the founder too");
    let refuse = null;
    const refused = new Promise((resolve) => { refuse = resolve; });
    await page.route("**/api/flashcards/snooze", async (route) => {
      await refused;
      const response = await route.fetch({ postData: { ...route.request().postDataJSON(),
        until: new Date(Date.now() - 60000).toISOString() } });
      await route.fulfill({ response });
    });
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("z");
    await until(async () => (await shownId()) !== droppedId && await next.locator(".fc").count() === 1, 5e3);
    refuse();
    await page.locator("#toast", { hasText: "Couldn't snooze" }).waitFor({ timeout: 10e3 });
    check("a snooze arriving after its end shows Cockpit's refusal",
      /Couldn't snooze the card: .*ended at .*before it reached Cockpit/.test(await page.locator("#toast").innerText()),
      await page.locator("#toast").innerText());
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("z");
    await until(async () => (await shownId()) === droppedId, 10e3);
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("Space");
    check("a change request typed before a refused snooze is back once the card that took its place moves on",
      await until(async () => await keptAsk.count() > 0, 10e3) && await keptAsk.inputValue() === "Name the founder too",
      await next.innerText());
    await anyCard.locator(".fc-ask").getByRole("button", { name: "Cancel" }).click();
    await page.locator("#toast", { hasText: "Snoozed until" }).getByRole("button", { name: "Undo" }).click();
    await until(async () => (await shownId()) !== droppedId, 10e3);
    const undoneId = await shownId();
    await until(async () => (await board()).cards.some((card) => card.id === undoneId), 5e3);
    const firstId = await anyCard.getAttribute("data-card");
    const firstNew = (await board()).cards.find((card) => card.id === firstId)?.new;
    await watchForStep(page);
    await page.keyboard.press("Space");
    await anyCard.locator(".fc-back").waitFor({ timeout: 5e3 });
    // Safari keeps the focus in the change box when Good is clicked; the card still leaves at once.
    await page.keyboard.press("c");
    await anyCard.locator(".fc-ask textarea").waitFor({ timeout: 5e3 });
    const reviewed = page.waitForResponse((response) => response.url().endsWith("/api/flashcards/review"));
    await clickKeepingFocus(anyCard.locator(".fc-rate .good"));
    check("a click on Good while the change box keeps the focus takes the card away at once",
      await until(async () => !await next.locator(`.fc[data-card="${firstId}"]`).count(), 1e3), await next.innerText());
    const review = await reviewed;
    check("a rating with the answer box and change box left empty saves no answer, and confirms a new card",
      review.ok() && review.request().postDataJSON().answer === null && review.request().postDataJSON().looks_good === firstNew
      && JSON.stringify((await typedAnswers()).map((entry) => entry.card_id)) === '["calendar-years"]',
      review.request().postData());
    const followed = await until(async () => (await next.locator(".fc").getAttribute("data-card").catch(() => null)) !== firstId
      && await next.locator(".fc").count() === 1, 5e3);
    await delay(1000);
    check("rating a card back to back brings the next card at once, without the step between",
      followed && !await page.evaluate(() => window.stepShown), await next.innerText());

    const spanish = path.join(work, "cards-repo", "cards", "spanish");
    fs.mkdirSync(spanish);
    const addSpanish = (id) => fs.writeFileSync(path.join(spanish, `${id}.md`),
      `---\nid: ${id}\ndeck: spanish\ntype: basic\ntags: []\nstatus: active\ncreated: 2026-11-01T09:00:00Z\n`
      + "confirmed: \nrelated: []\n---\n\n## Front\n\nPero?\n\n## Back\n\nBut.\n");
    addSpanish("pero");
    // A fresh device starts with the Spanish card. A saved board from before it was added can show a US history card first.
    const freshContext = await browser.newContext(desktop);
    const freshPage = await freshContext.newPage();
    freshPage.on("pageerror", (error) => errors.push(error.message));
    const freshNext = freshPage.locator("#next");
    const pero = freshNext.locator('.fc[data-card="pero"]');
    await freshPage.goto(origin + "/");
    // The user is still on the step shown before (NEXT-16), so the fresh device shows it; the card comes from its row.
    check("a fresh device shows the step the user is on", await until(async () =>
      /Review Alpha/.test(await freshNext.innerText()), 15e3), await freshNext.innerText());
    await freshPage.locator('#sidebar details.queue li[data-card="pero"] .side-row').click();
    await pero.waitFor({ timeout: 15e3 });
    // Undo can show the card from the board already on the page, before the next board read returns.
    let releaseBoard;
    const boardHeld = new Promise((resolve) => { releaseBoard = resolve; });
    await freshPage.route("**/api/state*", async (route) => {
      await boardHeld;
      await route.continue();
    });
    try {
      await freshPage.keyboard.press("z");
      await freshPage.locator("#toast", { hasText: "Snoozed until" }).getByRole("button", { name: "Undo" }).click();
      await pero.waitFor({ timeout: 5e3 });
      check("the returned card is visible while the board read after Undo waits",
        await freshPage.evaluate(() => window.cockpitPart.cardComing()), await freshNext.innerText());
      await watchForStep(freshPage);
      await pero.locator(".fc-menu > summary").click();
      await pero.getByRole("menuitem", { name: "Snooze Spanish cards" }).click();
      await pero.getByRole("group", { name: "Snooze Spanish cards" }).getByRole("menuitem", { name: /^3 days/ }).click();
      await freshPage.locator("#toast", { hasText: "Spanish cards snoozed until" }).waitFor({ timeout: 5e3 });
      check("snoozing the returned card's deck shows the other deck without flashing a step",
        await freshNext.locator(".fc").count() === 1 && !await pero.count() && !await freshPage.evaluate(() => window.stepShown),
        await freshNext.innerText());
    } finally {
      releaseBoard();
      await freshPage.unrouteAll({ behavior: "wait" });
      await freshContext.close();
    }

    const postFlashcard = (part, body) => page.evaluate(async ([part, body]) => {
      const response = await fetch(`/api/flashcards/${part}`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
      });
      if (!response.ok) throw new Error(await response.text());
    }, [part, body]);
    const deckEnd = (await board()).snoozed_decks.find((row) => row.deck === "spanish").until;
    await postFlashcard("snooze-deck", { deck: "spanish", until: null, ends: deckEnd });
    for (let i = 1; i < 20; i++) addSpanish(`piso-${i}`);
    // Rating a new card confirms it in its file, which needs the file committed, as the flashcards session leaves it.
    for (const args of [["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "Cards"]]) {
      execFileSync("git", args, { cwd: path.join(work, "cards-repo") });
    }
    const full = await board();
    const farId = Array.from({ length: 19 }, (_, i) => `piso-${i + 1}`).find((id) => !full.cards.some((card) => card.id === id));
    check("a due Spanish card is outside the ten cards the board lists", full.cards.length === 10 && Boolean(farId), JSON.stringify(full));
    await postFlashcard("snooze", { card_id: farId, until: new Date(Date.now() + 3600000).toISOString(), ends: null });
    await page.reload();
    if (!await waiting.evaluate((group) => group.open)) await waiting.locator(":scope > summary").click();
    await waiting.locator(`li[data-card-snoozed="${farId}"] .side-row`).click();
    check("waking a card outside the first ten from Waiting shows that card in Next up",
      await until(async () => (await shownId()) === farId, 10e3), await next.innerText());

    // One card after every step: the Done that reaches the pace brings the card at once, before the state that counts the
    // step arrives. Shown meanwhile, the step after it would start its timer (UI-19) and keep Next up until it is done.
    await page.evaluate(() => fetch("/api/flashcards/settings", { method: "PUT", headers: { "content-type": "application/json" },
      body: JSON.stringify({ shift: 2, paused_until: null, back_to_back: false }) }));
    await until(() => page.evaluate(() => ui.state.flashcards.shift === 2 && !ui.state.flashcards.back_to_back), 15e3);
    // Rating the woken card starts the count of finished steps again. Focus left on the Waiting row takes Space.
    await page.evaluate(() => document.activeElement?.blur());
    await page.keyboard.press("Space");
    await next.locator(`.fc[data-card="${farId}"] .fc-back`).waitFor({ timeout: 5e3 });
    const mlReviewed = page.waitForResponse((response) => response.url().endsWith("/api/flashcards/review"));
    await page.keyboard.press("3");
    await mlReviewed;
    // The notice shows once the page has handled Cockpit's answer to the rating.
    await page.locator("#toast", { hasText: /Rated Good/ }).waitFor({ timeout: 5e3 });
    const ratingSeenAt = await page.evaluate(() => Date.now());
    await until(async () => /Review Alpha/.test(await next.innerText()) && !await next.locator(".fc").count(), 15e3);
    const waitingBoard = await board();
    check("one card after every step, a card waits for the next finished step",
      waitingBoard.pace === 1 && !waitingBoard.ready && waitingBoard.cards.length > 0 && !await next.locator(".fc").count(),
      `${JSON.stringify(waitingBoard)}\n${await next.innerText()}`);
    const beta = await page.evaluate(() => ui.state.queue.find((step) => step.ask === "Review Beta CSV export").id);
    await page.evaluate(() => {
      window.betaShown = false;
      new MutationObserver(() => { if (/Review Beta/.test(document.getElementById("next").innerText)) window.betaShown = true; })
        .observe(document.getElementById("next"), { childList: true, subtree: true, characterData: true });
    });
    // Cockpit's answer to the Done takes a while, as on a slow connection, so the page's start of a shown step has its second.
    await page.route("**/api/steps/*/done", async (route) => {
      const response = await route.fetch();
      await delay(2500);
      await route.fulfill({ response });
    });
    // The page counts steps again from its first state asked after the rating, and Cockpit counts only steps finished in a
    // later whole second than the rating.
    if (!await until(() => page.evaluate((at) => ui.stateAskedAt > at && !ui.state.flashcards.ready, ratingSeenAt), 15e3)) {
      throw new Error("no state after the rating arrived");
    }
    await delay(1000);
    await next.locator('button[data-key="E"]').click();
    check("the Done that reaches the pace brings the card at once", await until(async () => await next.locator(".fc").count() > 0, 2e3),
      await next.innerText());
    await delay(4000);
    await page.unrouteAll({ behavior: "ignoreErrors" });
    const timerAfter = await page.evaluate(async () => (await (await fetch("/api/state")).json()).timer);
    check("the card stays, the next step never took Next up and its timer did not start",
      await next.locator(".fc").count() > 0 && !await page.evaluate(() => window.betaShown) && timerAfter?.step_id !== beta,
      `${await next.innerText()}\ntimer ${JSON.stringify(timerAfter)}`);
    await page.screenshot({ path: path.join(work, "flashcard-pace-reached.png") });
    await page.setViewportSize({ width: 390, height: 844 });
    // The Waiting check above left the phone on its list screen.
    await page.evaluate(() => showPhoneItem(false));
    await next.locator(".fc").waitFor({ state: "visible", timeout: 5e3 });
    await page.waitForFunction(() => document.getAnimations().every((one) => one.playState !== "running"));
    await page.screenshot({ path: path.join(work, "flashcard-pace-reached-phone.png") });
    await page.setViewportSize({ width: 1280, height: 900 });

    // A typed answer survives a drop and a rating that Cockpit refuses, and a rating made offline across a reload. The
    // step that took a refused card's place keeps it, so the card's row in Inbox brings the card back.
    const keptId = await next.locator(".fc").getAttribute("data-card");
    const keptCard = next.locator(`.fc[data-card="${keptId}"]`);
    const keptRow = inbox.locator(`li[data-card="${keptId}"] .side-row`);
    const keptAnswer = "Typed before a refusal";
    await keptCard.locator(".fc-answer textarea").fill(keptAnswer);
    await page.evaluate(() => document.activeElement?.blur());
    const refuseWith = (route) => route.fulfill({ status: 409, contentType: "application/json", body: '{"detail": "test refusal"}' });
    // A route can start a moment after `page.route` answers, so the press waits until a request with no body is refused.
    const refuseCalls = async (address) => {
      await page.route(`**${address}`, refuseWith);
      if (!await until(() => page.evaluate(async (url) => (await fetch(url, { method: "POST" })).status === 409, address), 10e3)) {
        throw new Error(`${address} is not refused`);
      }
    };
    await refuseCalls("/api/flashcards/drop");
    await page.keyboard.press("d");
    await page.locator("#toast", { hasText: "Couldn't drop the card" }).waitFor({ timeout: 10e3 });
    await keptRow.click();
    check("a refused drop brings the card back with the typed answer in its box",
      await until(async () => await keptCard.locator(".fc-answer textarea").count() > 0
        && await keptCard.locator(".fc-answer textarea").inputValue() === keptAnswer, 5e3), await next.innerText());
    await page.unroute("**/api/flashcards/drop");
    await keptCard.getByRole("button", { name: /Show answer/ }).click();
    await keptCard.locator(".fc-back").waitFor({ timeout: 5e3 });
    await refuseCalls("/api/flashcards/review");
    await keptCard.locator(".fc-rate .good").click();
    await page.locator("#toast", { hasText: "Couldn't save the rating" }).waitFor({ timeout: 10e3 });
    await keptRow.click();
    check("a refused rating brings the card back with the typed answer under You wrote",
      await until(async () => await keptCard.locator(".fc-yours p").count() > 0
        && await keptCard.locator(".fc-yours p").innerText() === keptAnswer, 5e3), await next.innerText());
    await page.unroute("**/api/flashcards/review");
    // A typed answer kept when another page takes the card out of Next up comes back with the card on its schedule, and
    // not once another page rated it.
    const otherUntil = new Date(Date.now() + 3600000).toISOString();
    await postFlashcard("snooze", { card_id: keptId, until: otherUntil, ends: null });
    await page.evaluate(() => refresh());
    check("a card snoozed on another page leaves Next up", await until(async () => !await keptCard.count(), 10e3),
      await next.innerText());
    await postFlashcard("snooze", { card_id: keptId, until: null, ends: otherUntil });
    await page.evaluate(() => refresh());
    await until(async () => await keptRow.count() > 0, 10e3);
    await keptRow.click();
    check("a card snoozed and woken on another page comes back with its typed answer",
      await until(async () => await keptCard.locator(".fc-answer textarea").count() > 0
        && await keptCard.locator(".fc-answer textarea").inputValue() === keptAnswer, 5e3), await next.innerText());
    await keptCard.locator(".fc-answer textarea").fill(keptAnswer);
    await page.evaluate(() => document.activeElement?.blur());
    const keptState = (await board()).cards.find((card) => card.id === keptId);
    await newToast(page, () => page.keyboard.press("z"));
    await page.locator("#toast", { hasText: "Snoozed until" }).waitFor({ timeout: 10e3 });
    let snoozedRow = null;
    await until(async () => (snoozedRow = (await board()).snoozed.find((row) => row.id === keptId)), 5e3);
    const ratedElsewhere = await page.evaluate(async (state) => {
      const s = await CockpitFsrs.scheduler;
      const now = new Date(Date.now() - 60000);
      const base = state ? { ...state, dueAt: new Date(state.dueAt), lastReviewAt: state.lastReviewAt && new Date(state.lastReviewAt) }
        : s.newCard({ now });
      const after = JSON.parse(JSON.stringify(s.review({ card: base, grade: 1, now }).card));
      return { ...after, dueAt: now.toISOString() };
    }, keptState.state);
    // The other page wakes the card only after its rating, so this page never lists the card with its earlier schedule.
    // The board reads schedules and snoozes in separate queries, so a board read made between the two could still list
    // it woken with that schedule: this page's board reads wait until both saved, after the one on its way.
    let releaseReads;
    const readsHeld = new Promise((resolve) => { releaseReads = resolve; });
    let heldReads = 0;
    await page.route("**/api/state*", async (route) => {
      heldReads += 1;
      await readsHeld;
      await route.continue();
    });
    try {
      if (!await until(() => heldReads > 0 || page.evaluate(() => !ui.refreshing), 10e3)) throw new Error("A board read stayed on its way");
      await postFlashcard("review", { card_id: keptId, rating: 1, reveal_ms: 1000, rate_ms: 1000, state_before: keptState.state,
        state_after: ratedElsewhere, shown_in: "back_to_back", card_version: keptState.version, looks_good: false, comment: null,
        answer: null, reviewed_at: ratedElsewhere.lastReviewAt });
      await postFlashcard("snooze", { card_id: keptId, until: null, ends: snoozedRow.until });
    } finally {
      releaseReads();
      await page.unrouteAll({ behavior: "wait" });
    }
    await page.evaluate(() => refresh());
    check("the page lists the card first with the schedule the other page's rating gave it",
      await until(async () => await keptRow.count() > 0 && await page.evaluate(({ id, dueAt }) =>
        ui.state.flashcards.cards[0]?.id === id && ui.state.flashcards.cards[0].state?.dueAt === dueAt,
      { id: keptId, dueAt: ratedElsewhere.dueAt }), 10e3), await next.innerText());
    await keptRow.click();
    check("after another page rated the card, it shows again without the answer typed for the earlier review",
      await until(async () => await keptCard.locator(".fc-answer textarea").count() > 0
        && await keptCard.locator(".fc-answer textarea").inputValue() === "", 5e3), await next.innerText());
    await keptCard.locator(".fc-answer textarea").fill(keptAnswer);
    await page.evaluate(() => document.activeElement?.blur());
    await keptCard.getByRole("button", { name: /Show answer/ }).click();
    await keptCard.locator(".fc-back").waitFor({ timeout: 5e3 });
    const waitingAnswers = () => page.evaluate(() => Object.keys(localStorage).filter((key) => key.startsWith("cockpit.outbox."))
      .map((key) => JSON.parse(localStorage.getItem(key))).filter((entry) => entry.path === "/api/flashcards/review")
      .map((entry) => JSON.parse(entry.body).answer));
    await page.waitForFunction(() => CockpitOffline.status().shellReady, null, { timeout: 20e3 });
    await context.setOffline(true);
    await keptCard.locator(".fc-rate .good").click();
    check("a rating made offline waits in the outbox with the typed answer",
      await until(async () => JSON.stringify(await waitingAnswers()) === JSON.stringify([keptAnswer]), 5e3),
      JSON.stringify(await waitingAnswers()));
    await page.reload({ waitUntil: "domcontentloaded" });
    check("after a reload offline, the rating still waits with its answer",
      JSON.stringify(await waitingAnswers()) === JSON.stringify([keptAnswer]), JSON.stringify(await waitingAnswers()));
    await context.setOffline(false);
    check("back online, the rating reaches Cockpit with the typed answer",
      await until(async () => (await typedAnswers()).some((entry) => entry.card_id === keptId && entry.answer === keptAnswer), 20e3)
        && await until(async () => (await waitingAnswers()).length === 0, 5e3), JSON.stringify(await typedAnswers()));

    // A card picked early, then passed over by a sent Add whose Inbox top row is a step, waits for its 3 steps again:
    // the step after the one finished next shows, not the card.
    await page.evaluate(() => fetch("/api/flashcards/settings", { method: "PUT", headers: { "content-type": "application/json" },
      body: JSON.stringify({ shift: 0, paused_until: null, back_to_back: false }) }));
    await until(() => page.evaluate(() => ui.state.flashcards.shift === 0 && !ui.state.flashcards.back_to_back), 15e3);
    await until(async () => !await next.locator(".fc").count() && /Review/.test(await next.innerText()), 10e3);
    await inbox.locator("li[data-card] .side-row").first().click();
    await next.locator(".fc").waitFor({ timeout: 5e3 });
    await page.evaluate(() => { showInboxTop(); render(false); });
    await until(async () => !await next.locator(".fc").count(), 5e3);
    const finished = (await next.innerText()).match(/Review \w+/)?.[0];
    await next.locator('button[data-key="E"]').click();
    await until(async () => !(await next.innerText()).includes(finished), 5e3);
    await delay(2000);
    check("a card picked early and passed over by a sent Add waits for its steps", !await next.locator(".fc").count()
      && /Review/.test(await next.innerText()), `finished ${finished}\n${await next.innerText()}`);
    check("no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
    console.error(`  screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill("SIGTERM");
  }
  const failed = results.filter((result) => !result.ok);
  console.error(failed.length ? `${failed.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failed.length ? 1 : 0;
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
