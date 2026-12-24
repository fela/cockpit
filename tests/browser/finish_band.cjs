// A card that only confirms finished work (SPEC CONTROL-37) carries a plum band that says Finished, and its row in the
// list a plum done mark. A finish step with no answers, or only answers that close the task, gets both; a finish step
// with an answer that keeps the task open or a command to Run, and a decision, get neither. The band runs edge to edge across the card's
// top, under the task's picture when it has one, and above the notice of a step that expires. With a page open beside the
// card it fills the card's column. A withdrawn card left on screen drops it.
// On a synthetic database, each case on a new item, at 1280, 800 and 390 px, light and dark. Saves a screenshot of
// each card, and of the page at desktop width, in the work dir.
//
// Usage, from the checkout: node tests/browser/finish_band.cjs   (it starts serve_preview.py)

"use strict";

const path = require("node:path");
const zlib = require("node:zlib");
const { startPreview } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const { chromium } = require("./playwright.cjs");

// The harness's agent token (tests/conftest.py TOKEN) and its fake session (SESSION_A).
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "finish-band-test", "content-type": "application/json" };
const SESSION = "11111111-1111-4111-8111-111111111111";

const CLOSES = { text: "All good, close it", closes: true };
const STAYS = { text: "Also add a CSV export", closes: false };
const CASES = [
  { name: "plain", need: "complete", answers: [], band: true },
  { name: "closing", need: "complete:2", answers: [CLOSES], band: true },
  { name: "picture", need: "complete", answers: [], band: true, picture: true },
  { name: "expiring", need: "complete", answers: [], band: true, expires: true },
  { name: "open-answer", need: "complete", answers: [CLOSES, STAYS], band: false },
  { name: "command", need: "complete:3", answers: [], command: { run: "ls exports", cwd: "/tmp", explain: "Lists the exports." }, band: false },
  { name: "decision", need: "decide:format", answers: [CLOSES, STAYS], band: false },
];

let failures = 0;
function check(ok, words, detail) {
  console.log(`${ok ? "ok  " : "FAIL"} ${words}${ok ? "" : `: ${detail}`}`);
  if (!ok) failures += 1;
}

const wait = (ms) => new Promise((done) => setTimeout(done, ms));

async function call(origin, headers, method, url, body) {
  const raw = Buffer.isBuffer(body);
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined || raw ? body : JSON.stringify(body) });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

// A one-colour RGB picture.
function png(width, height) {
  const chunk = (type, data) => {
    const body = Buffer.concat([Buffer.from(type), data]);
    const size = Buffer.alloc(4);
    size.writeUInt32BE(data.length);
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(zlib.crc32(body));
    return Buffer.concat([size, body, crc]);
  };
  const head = Buffer.alloc(13);
  head.writeUInt32BE(width, 0);
  head.writeUInt32BE(height, 4);
  head.set([8, 2, 0, 0, 0], 8);
  const row = Buffer.concat([Buffer.from([0]), Buffer.alloc(width * 3, Buffer.from([70, 130, 150]))]);
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk("IHDR", head),
    chunk("IDAT", zlib.deflateSync(Buffer.concat(Array(height).fill(row)))), chunk("IEND", Buffer.alloc(0))]);
}

(async () => {
  const { work, info } = await startPreview("cockpit-finish-band-");
  const user = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
  const agent = (method, url, body) => call(info.origin, AGENT, method, url, body);
  const snooze = (id) => call(info.origin, user, "POST", `/api/steps/${id}/snooze`, { until: "2099-01-01T08:00:00Z" });
  // The synthetic steps wait for later, so each case's step leads the queue.
  const state = await call(info.origin, user, "GET", "/api/state");
  await Promise.all([...state.queue, ...state.ready_next].map((step) => snooze(step.id)));

  const browser = await chromium.launch({ executablePath: CHROMIUM });
  const SIZES = [[1280, 900, "light"], [1280, 900, "dark"], [800, 900, "light"], [390, 844, "light"], [390, 844, "dark"]];
  for (const one of CASES) {
    const key = `note:finish-band-${one.name}-${Date.now()}`;
    const item = await agent("PUT", "/api/items", { key, title: `Column names ${one.name}`, stage: "review", sessions: [SESSION] });
    if (one.picture) {
      const image = await call(info.origin, { ...AGENT, "content-type": "image/png" }, "POST", `/api/items/${item.id}/images`, png(1200, 400));
      await agent("POST", `/api/item-images/${image.id}/cover`);
    }
    const report = await agent("POST", `/api/items/${item.id}/pages`, { title: "Export sample", html: "<!doctype html><title>Export sample</title><p>Date, amount, name.</p>" });
    const { step } = await agent("POST", "/api/steps", {
      item_key: key, need: one.need, ask: "The export names each column", session_id: SESSION, score: 100,
      body: `You asked for column names in the export. They are live: [a sample](${report.url}).`, answers: one.answers,
      ...(one.command && { command: one.command }),
      ...(one.expires && { expires_at: new Date(Date.now() + 3600e3).toISOString() }),
    });
    let withdrawn = false;
    for (const [width, height, scheme] of SIZES) {
      const at = `${one.name}, ${width} px, ${scheme}`;
      const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      page.setDefaultTimeout(60e3);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`, { timeout: 120e3 });
      const card = page.locator(`article.card[data-step="${step.id}"]:visible`).first();
      await card.waitFor();
      if (one.picture) await card.locator(".card-cover").waitFor();
      await wait(400);
      const look = () => card.evaluate((el, id) => {
        const box = (node) => { const { left, right, top, bottom } = node.getBoundingClientRect(); return { left, right, top, bottom }; };
        const band = el.querySelector(".finish-band");
        const cover = el.querySelector(".card-cover");
        const expiry = el.querySelector(".expiry-banner");
        const row = document.querySelector(`.sidebar-list li[data-step="${id}"]`);
        return {
          card: box(el), band: band && box(band), words: band && band.textContent, cover: cover && box(cover), expiry: expiry && box(expiry),
          row: Boolean(row), mark: Boolean(row && row.querySelector(".sidebar-finished")),
        };
      }, step.id);
      const near = (a, b) => Math.abs(a - b) <= 1;
      const seen = await look();
      const detail = JSON.stringify(seen);
      check(seen.row && Boolean(seen.band) === one.band && seen.mark === one.band,
        `${at}: ${one.band ? "the band and the list's mark show" : "no band and no mark"}`, detail);
      if (one.band) {
        check(seen.words === "Finished", `${at}: the band says Finished`, detail);
        check(near(seen.band.left, seen.card.left) && near(seen.band.right, seen.card.right), `${at}: the band runs edge to edge`, detail);
        check(near(seen.band.top, one.picture ? seen.cover.bottom : seen.card.top), `${at}: it starts at the ${one.picture ? "picture's foot" : "card's top"}`, detail);
        if (one.expires) check(seen.expiry.top >= seen.band.bottom, `${at}: the expiry notice stands under it`, detail);
      }
      const { left: x, top: y, right, bottom } = seen.card;
      await page.screenshot({ path: path.join(work, `finish-band-${one.name}-${width}-${scheme}.png`), clip: { x, y, width: right - x, height: bottom - y } });
      if (width === 1280) await page.screenshot({ path: path.join(work, `finish-band-${one.name}-page-${scheme}.png`) });
      if (one.band && width === 1280) {
        await card.locator('a[href*="/pages?id="]').first().click();
        await page.waitForFunction(() => document.documentElement.classList.contains("page-beside"));
        await wait(1200);
        const beside = await look();
        const column = await page.evaluate(() => { const { left, top, width } = document.querySelector("main.layout").getBoundingClientRect(); return { left, top, right: left + width }; });
        const top = one.picture ? beside.cover.bottom : column.top;
        check(near(beside.band.left, column.left) && near(beside.band.right, column.right) && near(beside.band.top, top),
          `${at}: beside a page the band fills the column from the ${one.picture ? "picture's foot" : "top"}`, JSON.stringify({ column, ...beside }));
        await page.screenshot({ path: path.join(work, `finish-band-${one.name}-beside-${scheme}.png`) });
      }
      // An agent withdraws a finish step when work remains, so the card it leaves on screen no longer says Finished.
      if (one.name === "closing" && width === 390 && scheme === "dark") {
        // A draft keeps the card there; the timer that typing starts would make the withdrawal wait.
        const box = card.locator(`textarea[data-key="msg:step:${step.id}"]`);
        await box.fill("Thanks");
        await box.blur();
        await page.waitForFunction((id) => ui.held.has(id), step.id);
        const { timer } = await call(info.origin, user, "GET", "/api/state");
        if (timer) await call(info.origin, user, "POST", `/api/steps/${timer.step_id}/timer/pause`);
        await agent("POST", `/api/steps/${step.id}/withdraw`, {});
        const left = page.locator(`article.card.left[data-step="${step.id}"]:visible`).first();
        await left.waitFor();
        check(await left.locator(".finish-band").count() === 0, `${at}: a withdrawn card drops the band`, "the band stayed");
        withdrawn = true;
      }
      check(errors.length === 0, `${at}: no page errors`, errors.join("; "));
      await context.close();
    }
    if (!withdrawn) await snooze(step.id);
  }
  await browser.close();
  console.log(`screenshots in ${work}`);
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
