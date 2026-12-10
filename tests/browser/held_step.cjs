// The step the user is on keeps its place, and the one they left gives way (SPEC NEXT-16). On a synthetic database,
// with the seeded steps snoozed, puts four steps, each on a normal item of its own and the second long, presses Next
// up without starting its timer, then opens the second step's row in the list on the left from the keyboard and
// types in its reply box. Then urgent steps scored 95 arrive, each on an urgent item of its own: the second step
// keeps its place on the page and on the server, the pressed first step gives way like the untouched ones, and Next
// up stays on the second step and shows Resorted, whose press takes a waiting urgent step to Next up. Then the second
// step's card, opened from its row, still holds its unsent reply and its place, shows Resorted while an urgent step
// waits in Ready next, and its press takes that step to Next up.
// Saves screenshots of Next up with Resorted (desktop light and dark, phone) to the work folder.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and drives
// a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/held_step.cjs
"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "held-step", "content-type": "application/json" };

async function main() {
  const work = workFolder("cockpit-held-step-");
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
    const user = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    const call = async (who, method, url, body) => {
      const response = await fetch(`${info.origin}${url}`, { method, headers: who, body: body === undefined ? undefined : JSON.stringify(body) });
      if (!response.ok) throw new Error(`${method} ${url}: HTTP ${response.status} ${await response.text()}`);
      return response.json();
    };
    const initial = await call(user, "GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => call(user, "POST", `/api/steps/${step.id}/snooze`, { until: "2099-01-01T08:00:00Z" })));
    const stamp = Date.now();
    // One normal item per step: an item shows one card at a time (SPEC NEXT-55).
    const asks = [["Batch job order", "Change the batch job order?"], ["Export fix", "Merge the export fix?"],
      ["Export result", "Read the export result"], ["Reply to Alex", "Reply to Alex?"]];
    // The second step, the one the user ends up on, is long once its details are open, so the page scrolls past its
    // card's top for the Resorted checks below.
    const paragraph = "The nightly run and the export share one queue, so the order decides which finishes first. ";
    const long = { details: [1, 2, 3].map((n) => ({ title: `Run ${n} of the batch job`, body: paragraph.repeat(20) })) };
    const steps = [];
    for (const [n, [title, ask]] of asks.entries()) {
      const key = `note:held-step-${stamp}-${n}`;
      await call(AGENT, "PUT", "/api/items", { key, title, stage: "building", sessions: [SESSION_B] });
      steps.push((await call(AGENT, "POST", "/api/steps", { item_key: key, need: `n${n}`, ask, ...(n === 1 ? long : {}),
        session_id: SESSION_B, score: 60 - 10 * n })).step);
    }
    const queued = async () => (await call(user, "GET", "/api/state")).queue.map((step) => step.id);

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, colorScheme: "light" });
    await context.setExtraHTTPHeaders({ cookie: user.cookie });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${info.origin}/`);
    await page.locator(`#next [data-step="${steps[0].id}"]`).waitFor();

    // Opening: a press on Next up's ask, with no timer.
    await page.locator("#next .ask").click();
    const timer = await page.evaluate(() => Boolean(ui.state.timer));
    check("pressing Next up starts no timer", !timer, "a timer runs");
    const heldByPress = await page.evaluate((id) => ui.placed.has(id), steps[0].id);
    check("pressing Next up holds its step's place", heldByPress, `placed ${await page.evaluate(() => [...ui.placed.keys()].join(","))}`);
    // Opening the second step's row in the list on the left from the keyboard (J to it, O to open) holds it too;
    // moving the highlight alone does not.
    let highlighted = false;
    for (let n = 0; n < 30 && !highlighted; n++) {
      await page.keyboard.press("j");
      highlighted = await page.evaluate((id) => Boolean(document.querySelector(`#sidebar li.side-item[data-step="${id}"].keyboard-current`)), steps[1].id);
    }
    const heldByMove = await page.evaluate((id) => ui.placed.has(id), steps[1].id);
    await page.keyboard.press("o");
    await sleep(300);
    const heldByOpen = await page.evaluate((id) => ui.placed.has(id), steps[1].id);
    check("J moves the highlight without holding; O opens the row and holds it", highlighted && !heldByMove && heldByOpen,
      `highlighted ${highlighted}, held by the move ${heldByMove}, by the open ${heldByOpen}`);
    // Answering: typing in the reply box of the second step's card, which O showed.
    const box = page.locator(`#next .next-card[data-step="${steps[1].id}"] textarea[data-key="msg:step:${steps[1].id}"]`);
    await box.waitFor();
    await box.fill("Looks right; one question first");
    await sleep(500);

    // Four urgent items, one step each, every title naming the missing reminder dates.
    const urgentTitles = ["Reminder dates missing on lists", "Reminder dates missing in exports", "Reminder dates missing on phone",
      "Reminder dates missing in mail"];
    const urgent = [];
    for (const [n, title] of urgentTitles.entries()) {
      const urgentKey = `note:held-step-urgent-${stamp}-${n}`;
      await call(AGENT, "PUT", "/api/items", { key: urgentKey, title, stage: "building", sessions: [SESSION_B] });
      const urgentItem = (await call(user, "GET", "/api/state")).items.find((item) => item.key === urgentKey);
      await call(user, "PATCH", `/api/items/${urgentItem.id}`, { priority: "urgent" });
      urgent.push((await call(AGENT, "POST", "/api/steps", { item_key: urgentKey, need: `u${n}`, ask: `Restore the reminder date? (${n})`, session_id: SESSION_B, score: 95 })).step);
    }
    const queue = await queued();
    check("the answered step, the one the user is on, keeps its place on the server", queue.includes(steps[1].id), queue.join(","));
    check("the pressed step the user left and the steps they did not touch gave way",
      [steps[0], steps[2], steps[3]].every((step) => !queue.includes(step.id)), queue.join(","));

    // Back on Next up, the page redraws once a poll brought all four urgent steps.
    await page.evaluate(() => selectItem(null));
    await page.waitForFunction((ids) => ids.every((id) => [...ui.state.queue, ...ui.state.ready_next].some((s) => s.id === id)),
      urgent.map((step) => step.id), { timeout: 20e3 });
    const resorted = "#next > .next-card > .resorted-pin > .reorder.resorted";
    const shown = await page.waitForFunction((id) => ui.next && ui.next.id === id && document.querySelector("#next > .next-card > .resorted-pin > .reorder.resorted"),
      steps[1].id, { timeout: 20e3 }).then(() => true, () => false);
    check("Next up stays the answered step and shows Resorted", shown,
      await page.evaluate(() => `order ${ui.order.join(",")}; state ${ui.state.queue.map((s) => s.id).join(",")}; placed ${[...ui.placed].join(";")}; active ${document.activeElement && document.activeElement.dataset.key}`));
    const words = shown ? await page.locator(resorted).evaluate((el) => `${el.getAttribute("aria-label")}|${el.innerText.trim()}`) : "";
    check("the key is the arrows icon, named Resorted", words.startsWith("Resorted:") && words.endsWith("|"), words);
    const tip = shown ? await page.locator(resorted).evaluate((el) => el.getAttribute("title") || el.dataset.tip || "") : "";
    check("its tooltip names the stronger step and its score", tip.includes("Reminder dates missing") && tip.includes("score 95"),
      `${tip} | ${await page.evaluate(() => JSON.stringify({ first: ui.state.queue[0].item, ids: ui.state.queue.map((s) => s.id) }))}`);
    const shownQueue = await page.evaluate(() => ({ order: ui.order, placed: [...ui.placed.keys()] }));
    check("the page shows the server's queue, without the pressed step the user left", !shownQueue.placed.includes(steps[0].id)
      && [...shownQueue.order].sort().join(",") === [...queue].sort().join(","), `${JSON.stringify(shownQueue)} vs ${queue.join(",")}`);
    const look = shown ? await page.locator(resorted).evaluate((el) => [getComputedStyle(el).color,
      getComputedStyle(document.querySelector("#next .info-mark") || document.body).color]) : ["", ""];
    check("Resorted is orange, unlike the grey marks beside it", look[0] !== "" && look[0] !== look[1], look.join(" vs "));

    const stray = await page.evaluate(() => { const walk = document.createTreeWalker(document.querySelector("#next"), NodeFilter.SHOW_TEXT);
      const found = []; while (walk.nextNode()) if (["false", "true", "null", "undefined"].includes(walk.currentNode.data.trim())) found.push(walk.currentNode.parentElement.className);
      return found; });
    check("Next up shows no stray false or null text", stray.length === 0, stray.join(","));

    // Scrolled down a long step, with only part of the card on screen, the key stays in sight below the header.
    if (shown) {
      await page.screenshot({ path: path.join(work, "resorted-top.png") });
      await page.setViewportSize({ width: 1280, height: 420 });
      for (const fold of await page.locator("#next .next-card .details details.detail > summary").all()) await fold.click();
      const kept = await page.evaluate(async (sel) => {
        const card = document.querySelector("#next .next-card");
        const header = document.querySelector(".top").getBoundingClientRect().bottom;
        window.scrollBy(0, card.getBoundingClientRect().top - header + 120);
        await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
        const key = document.querySelector(sel).getBoundingClientRect();
        const box = card.getBoundingClientRect();
        return { cardTop: Math.round(box.top), cardBottom: Math.round(box.bottom), header: Math.round(header),
          keyTop: Math.round(key.top), keyBottom: Math.round(key.bottom), height: innerHeight };
      }, resorted);
      check("scrolled with the card's top out of sight, Resorted stays below the header",
        kept.cardTop < kept.header && kept.cardBottom > kept.keyBottom && kept.keyTop >= kept.header && kept.keyBottom <= kept.height, JSON.stringify(kept));
      await page.screenshot({ path: path.join(work, "resorted-scrolled.png") });
      const end = await page.evaluate(async (sel) => {
        const card = document.querySelector("#next .next-card");
        const header = document.querySelector(".top").getBoundingClientRect().bottom;
        window.scrollBy(0, card.getBoundingClientRect().bottom - header - 30);
        await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
        const key = document.querySelector(sel).getBoundingClientRect();
        return { cardBottom: Math.round(card.getBoundingClientRect().bottom), header: Math.round(header), keyTop: Math.round(key.top), keyBottom: Math.round(key.bottom) };
      }, resorted);
      check("with only 30 px of the card on screen, Resorted still shows", end.keyBottom > end.header && end.keyTop < end.cardBottom, JSON.stringify(end));
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.setViewportSize({ width: 1280, height: 900 });
    }

    if (shown) {
      await page.locator("#next").screenshot({ path: path.join(work, "resorted-light.png") });
      await page.emulateMedia({ colorScheme: "dark" });
      await sleep(300);
      await page.locator("#next").screenshot({ path: path.join(work, "resorted-dark.png") });
      await page.setViewportSize({ width: 390, height: 844 });
      await sleep(300);
      await page.locator("#next").screenshot({ path: path.join(work, "resorted-phone.png") });
      const wide = await page.evaluate(() => {
        const next = document.querySelector("#next");
        const card = next.querySelector(".next-card").getBoundingClientRect();
        const over = [...next.querySelectorAll(":is(.step-context, .destination-heading) *")].filter((el) => el.getBoundingClientRect().right > Math.min(card.right, window.innerWidth) + 1)
          .map((el) => `${el.tagName.toLowerCase()}.${[...el.classList].join(".")} ${Math.round(el.getBoundingClientRect().right)}/${Math.round(card.right)}/${window.innerWidth}`);
        return { page: document.documentElement.scrollWidth - window.innerWidth, over: over.slice(0, 8) };
      });
      const hit = await page.evaluate((sel) => {
        const key = document.querySelector(sel).getBoundingClientRect();
        const top = document.elementFromPoint(key.left + key.width / 2, key.top + key.height / 2);
        return top && top.closest(sel) ? "key" : top ? `${top.tagName.toLowerCase()}.${[...top.classList].join(".")}` : "nothing";
      }, resorted);
      check("at phone width a tap on Resorted's centre reaches it", hit === "key", hit);
      check("at phone width nothing on Next up runs past its edge", wide.page <= 0 && wide.over.length === 0, JSON.stringify(wide));
      await page.setViewportSize({ width: 1280, height: 900 });
      // An urgent step waits in Ready next while the answered step holds its place: the press takes it.
      const urgentIds = urgent.map((step) => step.id);
      const waitingIds = await page.evaluate((ids) => ui.state.ready_next.map((s) => s.id).filter((id) => ids.includes(id)), urgentIds);
      await page.locator(resorted).click({ noWaitAfter: true, timeout: 15e3 });
      const first = await page.waitForFunction((ids) => ids.includes(ui.order[0]) && document.querySelector(`#next [data-step="${ui.order[0]}"]`),
        waitingIds, { timeout: 5000 }).then(() => true, () => false);
      check("a press on Resorted takes a waiting urgent step to Next up", first && waitingIds.length > 0,
        `order ${await page.evaluate(() => ui.order.join(","))}; waiting ${waitingIds}; urgent ${urgentIds}`);
      const after = await queued();
      check("the answered step, holding its unsent reply, stays in the queue after Resorted", after.includes(steps[1].id), after.join(","));

      // The answered step still holds its place by its unsent reply, and the urgent step the take pushed out waits in
      // Ready next. Opening the answered step's row in the list on the left shows its card with Resorted, and its press
      // takes the waiting urgent step to Next up.
      await page.locator(`#sidebar li.side-item[data-step="${steps[1].id}"] .side-row`).click();
      await page.locator(`#next .next-card[data-step="${steps[1].id}"]`).waitFor();
      const rowKey = resorted;
      const rowShown = await page.waitForSelector(rowKey, { timeout: 15e3 }).then(() => true, () => false);
      check("with urgent work waiting in Ready next, the answered step's card shows Resorted", rowShown,
        await page.evaluate(() => `order ${ui.order.join(",")}; ready ${ui.state.ready_next.map((s) => s.id).join(",")}; placed ${[...ui.placed].join(";")}`));
      if (rowShown) {
        const waiting = await page.evaluate((ids) => drawn(ui.state).ready_next.map((s) => s.id).filter((id) => ids.includes(id)), urgentIds);
        await page.locator(rowKey).click({ noWaitAfter: true, timeout: 15e3 });
        const took = await page.waitForFunction((ids) => ids.includes(ui.order[0]), waiting, { timeout: 5000 }).then(() => true, () => false);
        check("its press takes the waiting urgent step to Next up", took && waiting.length > 0,
          `order ${await page.evaluate(() => ui.order.join(","))}; waiting ${waiting}`);
      }
    }
    check("no page errors", errors.length === 0, errors.join("; "));
    console.error(`  screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  if (results.some((r) => !r.ok)) process.exitCode = 1;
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
