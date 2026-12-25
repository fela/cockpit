// The Cards page (SPEC FLASH-22 to FLASH-25). README.md says what this checks.
//
// Starts serve_flashcards.py (the keyboard fixture with the flashcards part), adds made-up Spanish and Italian cards to
// its cards repo and drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/cards.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { execFileSync, spawn } = require("node:child_process");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const EXTRA = [
  ["spanish", "es-accent", "language::spanish::spelling", "How do you write **está** without the accent?", "esta"],
  ["spanish", "es-mood", "language::spanish::grammar", "Which mood follows **ojalá**?", "The subjunctive"],
  ["italian", "it-article", "language::italian::usage", "**Lo** or **il**: which goes before *studente*?", "Lo"],
  ["us-history", "house-speaker", "us::congress::house::speaker", "Who presides over the **House**?", "The Speaker"],
];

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

async function until(test, ms) {
  for (const end = Date.now() + ms; Date.now() < end; await delay(100)) if (await test()) return true;
  return false;
}

async function main() {
  const work = workFolder("cockpit-cards-");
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
  const repo = path.join(work, "cards-repo");
  const field = (deck, id, name) => (fs.readFileSync(path.join(repo, "cards", deck, `${id}.md`), "utf8")
    .match(new RegExp(`^${name}: ?(.*)$`, "m")) || [])[1];
  let browser = null;
  try {
    const { origin, cookie } = await fixtureUp(work, server, () => serverLog);
    for (const [deck, id, tag, front, back] of EXTRA) {
      fs.mkdirSync(path.join(repo, "cards", deck), { recursive: true });
      fs.writeFileSync(path.join(repo, "cards", deck, `${id}.md`), `---\nid: ${id}\ndeck: ${deck}\ntype: basic\n`
        + `tags: [${tag}]\nstatus: active\ncreated: 2026-11-20T09:00:00Z\nconfirmed: \nrelated: []\n---\n\n`
        + `## Front\n\n${front}\n\n## Back\n\n${back}\n`);
    }
    for (const args of [["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "More cards"]]) {
      execFileSync("git", args, { cwd: repo });
    }
    browser = await chromium.launch({ headless: true, executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const context = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 1280, height: 900 },
      timezoneId: "Europe/Amsterdam" });
    const page = await context.newPage();
    page.setDefaultTimeout(30e3);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    const listed = () => page.evaluate(async () => (await fetch("/api/flashcards/cards")).json());
    const less = async () => JSON.stringify((await listed()).less);
    const deck = (name) => page.locator(`.deck[data-deck="${name}"]`);
    const places = () => page.locator(".deck").evaluateAll((all) => all.map((el) => el.dataset.deck));
    const pick = (label) => page.locator("#pop button", { hasText: label }).click();

    // The decks by name, with the first one open.
    await page.goto(origin + "/cards");
    await deck("italian").waitFor();
    check("the decks show by name", JSON.stringify(await places()) === '["italian","spanish","us-history"]',
      JSON.stringify(await places()));
    check("only the first deck is open", await deck("italian").locator(".cards li").count() > 0
      && await deck("spanish").locator(".cards li").count() === 0 && await deck("us-history").locator(".cards li").count() === 0,
      await page.locator("#decks").innerText());
    await deck("spanish").locator(".deck-name").click();
    await page.screenshot({ path: path.join(work, "cards-desktop.png"), fullPage: true });

    // Less often on a deck: on at once, kept by Cockpit, with Undo beside it.
    const deckLess = deck("spanish").locator('[data-act="less"][data-kind="deck"]');
    await deckLess.click();
    check("Less often shows on at once", await deckLess.getAttribute("aria-pressed") === "true", await deck("spanish").innerHTML());
    check("Cockpit keeps Spanish as less often", await until(async () => await less() === '{"decks":["spanish"],"tags":[]}', 5e3),
      await less());
    check("the change says what it did beside the deck, with Undo",
      /Comes less often/.test(await deck("spanish").locator(".done-note").innerText()), await deck("spanish").innerHTML());
    await deck("spanish").locator('.chip[data-group="language::spanish::grammar"]').click();
    const tagLess = deck("spanish").locator('.group-line [data-act="less"]');
    check("a tag in a less often deck says it comes less often with the deck, in place of its button",
      await deck("spanish").locator(".group-line .less-line").innerText() === "Less often with Spanish"
        && await tagLess.count() === 0, await deck("spanish").innerHTML());
    await page.screenshot({ path: path.join(work, "cards-less.png"), fullPage: true });
    await deck("spanish").locator('[data-act="undo"]').click();
    check("Undo sets Spanish back to normal", await until(async () => await less() === '{"decks":[],"tags":[]}', 5e3),
      await less());

    // Less often on a tag, and back.
    await tagLess.click();
    check("Cockpit keeps the tag as less often",
      await until(async () => await less() === '{"decks":[],"tags":["language::spanish::grammar"]}', 5e3), await less());
    check("the tag's chip shows it", await deck("spanish").locator('.chip[data-group="language::spanish::grammar"] .icon').count() === 1,
      await deck("spanish").innerHTML());
    await deck("spanish").locator('.group-line [data-act="undo"]').click();
    check("Undo sets the tag back to normal", await until(async () => await less() === '{"decks":[],"tags":[]}', 5e3),
      await less());
    await deck("spanish").locator('.chip[data-group=""]').click();

    // Two quick presses whose reloads arrive in the wrong order: the page keeps the newer press.
    await page.waitForTimeout(500);
    let hold = true;
    await page.route("**/api/flashcards/cards", async (route) => {
      if (!hold) return route.continue();
      hold = false;
      const response = await route.fetch();
      await new Promise((done) => setTimeout(done, 1500));
      await route.fulfill({ response });
    });
    const slowRead = page.waitForRequest("**/api/flashcards/cards");
    await deckLess.click();
    await slowRead;
    await deckLess.click();
    await page.waitForTimeout(2500);
    check("an older press's late reload leaves the newer press shown",
      await deckLess.getAttribute("aria-pressed") === "false" && await less() === '{"decks":[],"tags":[]}',
      `${await deckLess.getAttribute("aria-pressed")} ${await less()}`);
    await page.unroute("**/api/flashcards/cards");

    // A deck snooze and its Unsnooze.
    await deck("spanish").locator('[data-act="deck-menu"]').click();
    await pick("Rest of today");
    check("Snooze holds every Spanish card", await until(async () => Boolean((await listed()).deck_snoozes.spanish), 5e3)
      && /Snoozed until tomorrow/.test(await deck("spanish").locator(".done-note").innerText()), await deck("spanish").innerText());
    await deck("spanish").locator('[data-act="undo"]').click();
    check("Undo ends the deck's snooze", await until(async () => !(await listed()).deck_snoozes.spanish, 5e3)
      && await deck("spanish").locator('[data-act="deck-menu"]').count() === 1, JSON.stringify((await listed()).deck_snoozes));

    // A tag picked in the deck, and its snooze.
    await deck("spanish").locator('.chip[data-group="language::spanish::grammar"]').click();
    check("picking a tag shows its cards alone", await deck("spanish").locator(".cards li").count() === 1,
      await deck("spanish").innerText());
    await deck("spanish").locator('[data-act="tag-menu"]').click();
    await pick("3 days");
    check("Snooze on the tag holds its cards", await until(async () => Boolean((await listed()).tag_snoozes["language::spanish::grammar"]), 5e3),
      JSON.stringify((await listed()).tag_snoozes));
    await deck("spanish").locator('[data-act="undo"]').click();
    check("Undo ends the tag's snooze", await until(async () => !(await listed()).tag_snoozes["language::spanish::grammar"], 5e3),
      JSON.stringify((await listed()).tag_snoozes));

    // No mic rests the cards tagged needs::audio-in, a tag this page keeps to itself.
    const mood = path.join(repo, "cards", "spanish", "es-mood.md");
    const unmarked = fs.readFileSync(mood, "utf8");
    fs.writeFileSync(mood, unmarked.replace("tags: [", "tags: [needs::audio-in, "));
    const noMic = (until) => page.evaluate(async (time) => (await fetch("/api/no-mic", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ until: time }),
    })).status, until);
    const started = await noMic(new Date(Date.now() + 3600e3).toISOString().replace(/\.\d+Z$/, "Z"));
    const other = await context.newPage();
    await other.goto(origin + "/cards");
    await other.locator('.deck[data-deck="spanish"] .deck-name').click();
    const resting = other.locator('.deck[data-deck="spanish"] li[data-card="es-mood"]');
    check("a card that needs the microphone shows as snoozed while No mic runs, without its tag",
      started === 200 && /Snoozed/.test(await resting.innerText())
        && !/needs|audio/i.test(await other.locator('.deck[data-deck="spanish"]').innerText()),
      `${started} ${await other.locator('.deck[data-deck="spanish"]').innerText()}`);
    await other.close();
    await noMic(null);
    fs.writeFileSync(mood, unmarked);

    await deck("us-history").locator(".deck-name").click();

    // A tag two levels below a picked one gets its own row of chips, and its own Less often.
    const history = deck("us-history");
    await history.locator('.chip[data-group="us::congress"]').click();
    await history.locator('.chip[data-group="us::congress::house"]').click();
    await history.locator('.chip[data-group="us::congress::house::speaker"]').click();
    check("a deeper tag has its own chip and Less often",
      await history.locator(".groups.sub").count() === 2
        && await history.locator('.group-line [data-act="less"][data-name="us::congress::house::speaker"]').count() === 1,
      await history.innerHTML());
    await page.screenshot({ path: path.join(work, "cards-deep.png"), fullPage: true });
    await history.locator('.chip[data-group=""]').click();

    // A card's menu: Pause, Drop and their way back, written to the card's file.
    const seats = deck("us-history").locator('li[data-card="seats-in-house"]');
    await seats.locator(".row-menu").click();
    await pick("Pause");
    check("Pause writes the card paused", await until(() => field("us-history", "seats-in-house", "status") === "suspended", 5e3)
      && /Paused/.test(await seats.innerText()), await seats.innerText());
    await seats.locator('[data-act="undo"]').click();
    check("Undo resumes it", await until(() => field("us-history", "seats-in-house", "status") === "active", 5e3),
      field("us-history", "seats-in-house", "status"));
    await seats.locator(".row-menu").click();
    await pick("Drop");
    check("the dropped card stays with its Undo while the Undo shows", await seats.locator('[data-act="undo"]').count() === 1,
      await deck("us-history").innerText());
    check("Drop takes the card out of the list once its Undo ends", await until(() => field("us-history", "seats-in-house", "status") === "dropped", 5e3)
      && await until(async () => await seats.count() === 0, 12e3), await deck("us-history").innerText());
    await deck("us-history").locator('[data-act="dropped"]').click();
    check("Show 1 dropped brings it into view", await seats.count() === 1 && /Dropped/.test(await seats.innerText()),
      await deck("us-history").innerText());
    await seats.locator(".row-menu").click();
    const reread = page.waitForRequest((request) => request.method() === "GET" && request.url().endsWith("/api/flashcards/cards"),
      { timeout: 5e3 }).then(() => true, () => false);
    await pick("Bring back");
    check("Bring back makes it active again", await until(() => field("us-history", "seats-in-house", "status") === "active", 5e3),
      field("us-history", "seats-in-house", "status"));
    check("once saved, the page reads the new cards' days from Cockpit again", await reread, "no reload");

    // A refused change says so where it was made, with Try again, and the page shows what Cockpit has.
    await page.route("**/api/flashcards/status", (route) => route.fulfill({ status: 409, contentType: "application/json",
      body: JSON.stringify({ detail: "The card changed on another page" }) }));
    const calendar = deck("us-history").locator('li[data-card="calendar-years"]');
    await calendar.locator(".row-menu").click();
    await pick("Pause");
    check("a refused change says what failed beside the card, with Try again",
      await until(async () => /Couldn't save: The card changed on another page/.test(await calendar.innerText()), 10e3)
        && await calendar.locator('[data-act="retry"]').count() === 1, await calendar.innerText());
    check("the card shows as Cockpit has it", await until(async () => !/Paused/.test(await calendar.locator(".st").innerText().catch(() => "")), 5e3)
      || !/Paused/.test(await calendar.innerText()), await calendar.innerText());
    await page.unroute("**/api/flashcards/status");
    await calendar.locator('[data-act="retry"]').click();
    check("Try again saves it", await until(() => field("us-history", "calendar-years", "status") === "suspended", 5e3),
      field("us-history", "calendar-years", "status"));

    // In a deck longer than the rows first shown, a paused card keeps its row while its Undo shows.
    for (let n = 1; n <= 9; n++) {
      const id = `it-spare-${n}`;
      fs.writeFileSync(path.join(repo, "cards", "italian", `${id}.md`), `---\nid: ${id}\ndeck: italian\ntype: basic\n`
        + `tags: [language::italian::usage]\nstatus: active\ncreated: 2026-11-21T09:0${n}:00Z\nconfirmed: \nrelated: []\n---\n\n`
        + `## Front\n\nSpare question ${n}\n\n## Back\n\nSpare answer ${n}\n`);
    }
    for (const args of [["add", "."], ["-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-q", "-m", "Spare cards"]]) {
      execFileSync("git", args, { cwd: repo });
    }
    await page.reload();
    const rowIds = () => deck("italian").locator(".cards li").evaluateAll((all) => all.map((el) => el.dataset.card));
    await until(async () => (await rowIds()).length >= 8, 5e3);
    const before = await rowIds();
    const first = deck("italian").locator(`li[data-card="${before[0]}"]`);
    await first.locator(".row-menu").click();
    await pick("Pause");
    check("a paused card keeps its row in a long deck while its Undo shows",
      JSON.stringify(await rowIds()) === JSON.stringify(before) && await first.locator('[data-act="undo"]').count() === 1,
      `${before.join(",")} then ${(await rowIds()).join(",")}`);
    await until(() => field("italian", before[0], "status") === "suspended", 5e3);
    await first.locator('[data-act="undo"]').click();
    check("Undo there resumes it", await until(() => field("italian", before[0], "status") === "active", 5e3),
      field("italian", before[0], "status"));

    // Search across decks.
    await page.locator("#q").fill("follows");
    check("search opens the deck with the match and marks the words",
      (await page.locator("#find-note").innerText()).startsWith("1 card")
        && await deck("spanish").locator(".cards li mark").count() === 1, await page.locator("#decks").innerText());
    await page.locator("#q").fill("");
    check("no page errors", errors.length === 0, errors.join(" | "));
    await context.close();

    const phone = await browser.newContext({ extraHTTPHeaders: { Cookie: cookie }, viewport: { width: 390, height: 844 },
      colorScheme: "dark", isMobile: true, hasTouch: true, timezoneId: "Europe/Amsterdam" });
    const small = await phone.newPage();
    await small.goto(origin + "/cards");
    await small.locator('.deck[data-deck="spanish"]').waitFor();
    check("the phone page has no sideways scroll",
      await small.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth),
      await small.evaluate(() => document.documentElement.scrollWidth));
    await small.screenshot({ path: path.join(work, "cards-phone.png"), fullPage: true });
    // A deck's notice takes its own line on a phone, below the deck's buttons.
    const spanish = small.locator('.deck[data-deck="spanish"]');
    await spanish.locator('[data-act="deck-menu"]').click();
    // Once a press is saved, the page reads the cards again and draws the deck anew, so what follows waits for that.
    const pressed = async (button) => {
      const redrawn = small.waitForResponse((response) => response.request().method() === "GET"
        && response.url().endsWith("/api/flashcards/cards"));
      await button.click();
      await redrawn;
      await small.waitForTimeout(300);
    };
    await pressed(small.locator("#pop button", { hasText: "Rest of today" }));
    await spanish.locator(".done-note").waitFor();
    check("a deck's notice on a phone keeps the page from scrolling sideways",
      await small.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth),
      await small.evaluate(() => document.documentElement.scrollWidth));
    await spanish.screenshot({ path: path.join(work, "cards-phone-notice.png") });
    await pressed(spanish.locator('[data-act="undo"]'));
    await spanish.locator(".done-note").waitFor({ state: "detached" });
    await pressed(spanish.locator('[data-act="less"][data-kind="deck"]'));
    await spanish.locator('[data-act="toggle"]').click();
    await spanish.locator('.chip[data-group="language::spanish::grammar"]').click();
    await spanish.locator(".group-line .less-line").waitFor();
    check("a less often deck's tag line on a phone keeps the page from scrolling sideways",
      await small.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth),
      await small.evaluate(() => document.documentElement.scrollWidth));
    await spanish.screenshot({ path: path.join(work, "cards-phone-less.png") });
    await spanish.locator('[data-act="undo"]').click();
    await small.waitForTimeout(500);
    const phoneHistory = small.locator('.deck[data-deck="us-history"]');
    await phoneHistory.locator('[data-act="toggle"]').click();
    for (const tag of ["us::congress", "us::congress::house", "us::congress::house::speaker"]) {
      await phoneHistory.locator(`.chip[data-group="${tag}"]`).click();
    }
    check("a deeper tag's row on a phone keeps the page from scrolling sideways",
      await small.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth),
      await small.evaluate(() => document.documentElement.scrollWidth));
    await phoneHistory.screenshot({ path: path.join(work, "cards-phone-deep.png") });
    await phone.close();
    if (process.env.SHOTS) for (const name of ["cards-desktop.png", "cards-less.png", "cards-deep.png", "cards-phone.png", "cards-phone-notice.png", "cards-phone-less.png", "cards-phone-deep.png"]) fs.copyFileSync(path.join(work, name), path.join(process.env.SHOTS, name));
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
