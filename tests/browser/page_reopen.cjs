// A page opened from a step card, closed and opened again shows at once, as the user left it, with no connection at
// all (SPEC NEXT-47). At desktop width in light and phone width in dark, it checks:
// - offline, the page opened again is drawn at once, with no loading sheet and no error, scrolled where the user left
//   it, with a choice made on it; Cockpit's offline band shows over it;
// - with every request stalled, it opens at once too, also when opened again while it still slides away;
// - its sound stops as it closes;
// - on a phone, a comment being written when it closed is in its box again, once, and stays through a second time;
// - back online, a page changed while it was closed shows its new version;
// - a comment deleted while the page was closed is gone from it (phone);
// - an answer written further on another page of the step is in the box of the page opened again (phone);
// - a choice made while the page was closed, on another device or in the card that shows the page, is the one it shows;
// - answers a visitor saved while the page was closed reach it, also when an older read of the pages answers late, and
//   a comment being written keeps its place (phone);
// - a choice made right after the user took the step back goes with the step, before Cockpit's new state comes, and a
//   comment being written stays as it was until then (phone);
// - a page waiting hidden also takes the word that it shows from a Cockpit tab opened before pages were kept;
// - of many pages opened one after another, the last three stay ready, and an older one still opens;
// - no page errors.
//
// Starts serve_preview.py and drives headless Chromium, like page_overlay.cjs. Prints one line per check, saves
// screenshots in SHOTS_DIR (default: a temporary directory) and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/page_reopen.cjs

"use strict";

const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const SESSION = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "reopen-test", "content-type": "application/json" };
const SHOTS = process.env.SHOTS_DIR || fs.mkdtempSync(path.join(os.tmpdir(), "cockpit-reopen-shots-"));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// A page longer than the window, with a choice and a sound that plays on once started.
const REPORT = (title, paragraphs = 30) => `<!doctype html><html><head><style>body{font:16px/1.5 system-ui;margin:24px}p{margin:0 0 60px}</style></head><body>
<h1>${title}</h1>
<label><input type="radio" name="plan" value="a"> Ship now</label>
<label><input type="radio" name="plan" value="b"> Ship in April</label>
${Array.from({ length: paragraphs }, (_, n) => `<p>Paragraph ${n + 1} of the exports report.</p>`).join("")}
<audio loop muted></audio>
<script>
const bytes = new Uint8Array(44 + 8000);
const view = new DataView(bytes.buffer);
const text = (at, value) => [...value].forEach((letter, n) => view.setUint8(at + n, letter.charCodeAt(0)));
text(0, "RIFF"); view.setUint32(4, 36 + 8000, true); text(8, "WAVEfmt "); view.setUint32(16, 16, true);
view.setUint16(20, 1, true); view.setUint16(22, 1, true); view.setUint32(24, 8000, true); view.setUint32(28, 8000, true);
view.setUint16(32, 1, true); view.setUint16(34, 8, true); text(36, "data"); view.setUint32(40, 8000, true);
let binary = ""; for (const byte of bytes) binary += String.fromCharCode(byte);
document.querySelector("audio").src = "data:audio/wav;base64," + btoa(binary);
</script></body></html>`;

async function main() {
  const work = workFolder("cockpit-reopen-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push(ok);
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const cookie = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    const agent = (method, url, body) => call(info.origin, AGENT, method, url, body);
    const user = (method, url, body) => call(info.origin, cookie, method, url, body);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    // Each width has its own task and tab, so the two run side by side.
    await Promise.all([["desktop", 1280, 900, "light"], ["phone", 390, 844, "dark"]]
      .map((size) => reopen({ size, work, info, agent, user, browser, check })));
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((ok) => !ok).length;
  console.error(`${results.length - failed}/${results.length} checks passed; screenshots in ${SHOTS}`);
  if (failed) process.exitCode = 1;
}

async function reopen({ size: [label, width, height, scheme], work, info, agent, user, browser, check }) {
  const phone = width <= 900;
  const at = `${label} (${scheme})`;
  const key = `note:reopen-${Date.now()}-${label}`;
  const item = await agent("PUT", "/api/items", { key, title: `Reopen test ${label}`, priority: "urgent", sessions: [SESSION] });
  const pages = [];
  for (const name of ["Exports", "Imports", "Refunds", "Invoices", "Payouts"]) {
    pages.push(await agent("POST", `/api/items/${item.id}/pages`, { title: `${name} report`, html: REPORT(`${name} report`) }));
  }
  const [report] = pages;
  // Short enough to show in the card itself.
  const plan = await agent("POST", `/api/items/${item.id}/pages`, { title: "Launch plan", html: REPORT("Launch plan", 1) });
  const { step } = await agent("POST", "/api/steps", {
    item_key: key, need: `reopen-${label}`, ask: "Read the reports?", score: 100, session_id: SESSION,
    body: `${pages.map((each) => `[${each.title}](${each.url})`).join(", ")}\n\n![Launch plan](page:${plan.id})`,
  });

  const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme, hasTouch: phone, isMobile: phone });
  await context.addCookies([{ name: info.name, value: info.value, domain: new URL(info.origin).hostname, path: "/", secure: true, httpOnly: true, sameSite: "Lax" }]);
  const page = await context.newPage();
  await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click()
    .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
  page.setDefaultTimeout(20000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const shot = (name) => page.screenshot({ path: path.join(SHOTS, `${label}-${scheme}-${name}.png`) });

  await page.goto(`${info.origin}/#home/item/${item.id}`);
  const card = page.locator(`#next [data-step="${step.id}"]`).first();
  await card.waitFor();
  const linkTo = (id) => card.locator(`a[href*="/pages?id=${id}&step=${step.id}"]:visible`).first();
  const drawn = page.locator("dialog.page-overlay[open]:not(.page-overlay-loading-page)");
  const close = async (settle) => {
    await page.locator("dialog.page-overlay[open] .page-overlay-close").click();
    if (settle) await waitFor(() => page.locator("dialog.page-overlay[open]").count(), (count) => count === 0);
  };
  // Clicks the link and says what shows right then: a layer still loading has its sheet.
  const again = async (id) => {
    await linkTo(id).click();
    return page.evaluate(() => {
      const layer = document.querySelector("dialog.page-overlay[open]");
      return { open: Boolean(layer), loading: Boolean(layer?.classList.contains("page-overlay-loading-page")), hidden: Boolean(layer?.inert || layer?.classList.contains("page-overlay-preload")) };
    });
  };
  const ready = (shows) => shows.open && !shows.loading && !shows.hidden;

  await linkTo(report.id).click();
  await drawn.waitFor();
  let layer = await openLayer(page);
  let figure = await figureIn(layer, report.id);
  await figure.locator("input[value=b]").check();
  await waitFor(() => user("GET", `/api/item-pages/${report.id}/choices`), (saved) => saved.choices.length === 1);
  await figure.evaluate(async () => { scrollTo(0, 900); await document.querySelector("audio").play(); });
  await sleep(300);

  // No connection, from before the page closes, so nothing can load ahead for the next opening.
  await context.setOffline(true);
  await close(true);
  const quiet = await waitFor(() => figure.evaluate(() => document.querySelector("audio").paused).catch(() => "gone"), (paused) => paused === true);
  check(`${at}: the page's sound stops as it closes`, quiet === true, quiet);
  const offline = await again(report.id);
  check(`${at}: offline, the page opens again at once, drawn`, ready(offline), JSON.stringify(offline));
  if (!ready(offline)) throw new Error(`${at}: the page did not open again offline`);
  await sleep(1500);
  layer = await openLayer(page);
  figure = await figureIn(layer, report.id);
  const left = await figure.evaluate(() => ({ top: scrollY, chosen: document.querySelector("input[value=b]").checked }));
  check(`${at}: it is where the user left it, with the choice made on it`, left.top === 900 && left.chosen, JSON.stringify(left));
  const says = await layer.evaluate(() => document.querySelector("#banner").textContent.trim());
  check(`${at}: it shows no error over the page`, says === "", says);
  // Its band comes once it has been offline for two seconds.
  const band = await waitFor(() => page.locator("dialog.page-overlay[open] .page-overlay-offline").innerText(), (text) => text.trim() !== "");
  check(`${at}: Cockpit says it is offline over the page`, band.trim() !== "", JSON.stringify(band));
  await shot("1-offline");
  await close(true);
  await context.setOffline(false);

  // Every request hangs, as on a connection that is there and carries nothing.
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  const stall = async (route) => { await held; await route.continue().catch(() => {}); };
  await page.route("**/*", stall);
  const stalled = await again(report.id);
  check(`${at}: with every request stalled, the page opens again at once`, ready(stalled), JSON.stringify(stalled));
  await sleep(500);
  await close(false);
  const midway = await again(report.id);
  await sleep(600);
  const after = await page.evaluate(() => {
    const open = [...document.querySelectorAll("dialog.page-overlay[open]")];
    return { open: open.length, usable: open.every((each) => !each.inert && getComputedStyle(each).visibility === "visible" && each.getAnimations().length === 0), marked: document.documentElement.classList.contains("page-overlay-open") };
  });
  check(`${at}: opened again while it slides away, it stays open`, midway.open && after.open === 1 && after.usable && after.marked, JSON.stringify({ midway, after }));

  if (phone) {
    layer = await openLayer(page);
    figure = await figureIn(layer, report.id);
    await layer.locator(".pages-overlay-head button", { hasText: "Comment" }).click();
    await writeOnHeading(layer, figure, "Say when April starts");
    for (const time of ["", " a second time"]) {
      await close(true);
      await again(report.id);
      await sleep(400);
      const boxes = await layer.locator(".pc-draft textarea").evaluateAll((all) => all.map((each) => each.value));
      check(`${at}: the comment being written is in its box again${time}`, boxes.length === 1 && boxes[0] === "Say when April starts", JSON.stringify(boxes));
    }
    await shot("2-comment");
  }
  release();
  await page.unroute("**/*", stall);

  if (phone) {
    // Saved from its box, then deleted while the page is closed.
    await layer.locator(".pc-draft textarea").press("Control+Enter");
    const comments = async () => (await user("GET", "/api/state")).page_comments.filter((each) => each.page_id === report.id);
    const [comment] = await waitFor(comments, (all) => all.length === 1);
    check(`${at}: the comment then saves`, comment?.text === "Say when April starts", JSON.stringify(comment));
    await close(true);
    await user("DELETE", `/api/page-comments/${comment.id}`);
    await again(report.id);
    const listed = await waitFor(() => layer.locator(".pc-column", { hasText: "Say when April starts" }).count(), (count) => count === 0);
    check(`${at}: a comment deleted while the page was closed is gone from it`, listed === 0, `${listed} left`);

    const answer = (view) => view.locator("#pages-reply-text");
    await answer(layer).fill("Ship");
    await close(true);
    await linkTo(pages[1].id).click();
    await drawn.waitFor();
    const other = await openLayer(page);
    await other.locator(".pages-overlay-head button", { hasText: "Comment" }).click();
    const carried = await answer(other).inputValue();
    await answer(other).fill("Ship in April");
    await close(true);
    await again(report.id);
    const written = await answer(layer).inputValue();
    check(`${at}: an answer written further on another page of the step is in the box`, carried === "Ship" && written === "Ship in April", JSON.stringify({ carried, written }));
  }

  await close(true);
  await user("PUT", `/api/item-pages/${report.id}/choices`, { name: "plan", chosen: "a", label: "Ship now", step_id: step.id });
  await again(report.id);
  const chosenIn = (frame) => frame.evaluate(() => document.querySelector("input:checked")?.value || "").catch(() => "");
  const elsewhere = await waitFor(async () => chosenIn(await figureIn(layer, report.id)), (value) => value === "a");
  check(`${at}: a choice made on another device while the page was closed shows on it`, elsewhere === "a", elsewhere);
  await close(true);

  // A read of the pages from before the page closed answers late, once the page is open again and has asked anew.
  await again(report.id);
  layer = await openLayer(page);
  if (phone) await writeOnHeading(layer, await figureIn(layer, report.id), "Ask Kim too");
  const reads = [];
  let late = true;
  const answerLate = async (route) => {
    if (!late || route.request().frame() !== layer) return route.continue();
    const response = await route.fetch();
    await new Promise((resolve) => reads.push(resolve));
    return route.fulfill({ response });
  };
  await page.route("**/api/pages", answerLate);
  await layer.evaluate(() => { refresh(); });
  await waitFor(() => reads.length, (count) => count === 1);
  await close(true);
  visitorSaves(work, report.id);
  await again(report.id);
  await waitFor(() => reads.length, (count) => count >= 2);
  late = false;
  reads[0]();
  await sleep(300);
  for (const answer of reads.slice(1)) answer();
  const visitors = await waitFor(async () => {
    const frame = await figureIn(await openLayer(page), report.id);
    return frame.evaluate(() => (window.cockpit?.answers || []).map((each) => each.email).join()).catch(() => "");
  }, (emails) => emails !== "");
  check(`${at}: answers a visitor saved while the page was closed reach it`, visitors === "kim@example.org", visitors);
  await page.unroute("**/api/pages", answerLate);
  if (phone) {
    const draft = await waitFor(() => layer.evaluate(() => {
      const writing = column?.writing();
      return { text: writing?.text, placed: Boolean(writing?.anchor), says: document.querySelector(".pc-column")?.innerText || "" };
    }), (shows) => shows.text === "Ask Kim too");
    check(`${at}: a comment being written then keeps its place on the page`, draft.text === "Ask Kim too" && draft.placed && !/version/i.test(draft.says), JSON.stringify(draft));
  }

  // The open page hears that the step went to its session; the user takes the step back with the page closed.
  await user("POST", `/api/steps/${step.id}/hand-off`, { text: "Look at the exports again" });
  layer = await openLayer(page);
  const withSession = await waitFor(() => layer.evaluate(() => { readState(); return takesNow(theStep()); }), (takes) => takes === null);
  await close(true);
  await user("POST", `/api/steps/${step.id}/return`, {});
  await linkTo(report.id).waitFor();
  let answerState;
  const stateHeld = new Promise((resolve) => { answerState = resolve; });
  const holdState = async (route) => { await stateHeld; await route.continue().catch(() => {}); };
  await page.route("**/api/state*", holdState);
  await again(report.id);
  await (await figureIn(await openLayer(page), report.id)).locator("input[value=b]").check();
  const [taken] = (await waitFor(() => user("GET", `/api/item-pages/${report.id}/choices`), (saved) => saved.choices[0]?.chosen === "b")).choices;
  check(`${at}: a choice made right after Take back goes with the step`, withSession === null && taken.chosen === "b" && taken.step_id === step.id, JSON.stringify({ withSession, taken }));
  if (phone) {
    const goes = await layer.evaluate(() => ({ to: column.stepId, text: column.writing()?.text, placed: Boolean(column.writing()?.anchor) }));
    check(`${at}: until the new state comes, the comment being written stays as it was`, goes.to === null && goes.text === "Ask Kim too", JSON.stringify(goes));
  }
  answerState();
  await page.unroute("**/api/state*", holdState);
  await close(true);

  const woken = await page.evaluate(async (id) => {
    const view = [...document.querySelectorAll("dialog.page-overlay:not([open]) iframe")].find((frame) => new URL(frame.src).searchParams.get("id") === String(id)).contentWindow;
    const waited = Array.isArray(view.cockpitHold);
    view.postMessage({ cockpitOverlay: "shown" }, location.origin);
    for (let tries = 0; tries < 50 && view.cockpitHold; tries++) await new Promise((resolve) => setTimeout(resolve, 20));
    const shown = view.cockpitHold === null;
    return { waited, shown, rests: view.cockpitPagesRest() };
  }, report.id);
  check(`${at}: a hidden page takes the word that it shows from an older Cockpit tab`, woken.waited && woken.shown && woken.rests, JSON.stringify(woken));

  await linkTo(plan.id).click();
  await drawn.waitFor();
  await (await figureIn(await openLayer(page), plan.id)).locator("input[value=b]").check();
  const savedPlan = (value) => waitFor(() => user("GET", `/api/item-pages/${plan.id}/choices`), (saved) => saved.choices[0]?.chosen === value);
  await savedPlan("b");
  await close(true);
  const inCard = card.locator(`iframe.figure-frame[src^="/pages/${plan.id}/figure?"]`);
  await inCard.scrollIntoViewIfNeeded();
  await inCard.contentFrame().locator("input[value=a]").check();
  await savedPlan("a");
  await linkTo(plan.id).click();
  await drawn.waitFor();
  const planLayer = await openLayer(page);
  const inPage = await waitFor(async () => chosenIn(await figureIn(planLayer, plan.id)), (value) => value === "a");
  check(`${at}: a choice made in the card while the page was closed shows on it`, inPage === "a", inPage);
  await close(true);
  await again(report.id);

  await close(true);
  await agent("PUT", `/api/item-pages/${report.id}`, { title: "Exports report", html: REPORT("Exports report, second version") });
  await again(report.id);
  const heading = await waitFor(async () => {
    const frame = await figureIn(layer, report.id);
    return frame.locator("h1").textContent().catch(() => "");
  }, (text) => text === "Exports report, second version");
  check(`${at}: a page changed while it was closed shows its new version`, heading === "Exports report, second version", heading);
  await close(true);

  for (const each of pages.slice(1)) {
    await linkTo(each.id).click();
    await drawn.waitFor();
    await figureIn(await openLayer(page), each.id).then((frame) => frame.locator("h1").waitFor());
    await sleep(300);
    await close(true);
  }
  // Two more may load ahead for the card: its first two pages.
  await sleep(2500);
  const waiting = await page.evaluate(() => [...document.querySelectorAll("dialog.page-overlay iframe")].map((frame) => Number(new URL(frame.src).searchParams.get("id"))));
  const last = pages.slice(-3).map((each) => each.id);
  check(`${at}: the last three pages stay ready, beside those loading ahead`, last.every((id) => waiting.includes(id)) && waiting.length <= 5 && new Set(waiting).size === waiting.length, JSON.stringify({ waiting, last }));
  await again(pages[0].id);
  await drawn.waitFor();
  const oldest = await figureIn(await openLayer(page), pages[0].id).then((frame) => frame.locator("h1").textContent());
  check(`${at}: the page closed longest ago opens too`, oldest === "Exports report, second version", oldest);
  check(`${at}: no page errors`, errors.length === 0, errors.join("; "));
  await context.close();
}

// Starts a comment on the page's heading and writes `text` in its box.
async function writeOnHeading(layer, figure, text) {
  await layer.locator(".pc-column").waitFor();
  await layer.evaluate(() => scrollTo(0, 0));
  await figure.evaluate(() => {
    scrollTo(0, 0);
    const range = document.createRange();
    range.selectNodeContents(document.querySelector("h1").firstChild);
    getSelection().removeAllRanges();
    getSelection().addRange(range);
  });
  await layer.locator(".pc-float:not([hidden])").click();
  await layer.locator(".pc-draft textarea").fill(text);
}

// The frame of the open layer (a closed one stays hidden a few seconds), and the shared page's frame inside it.
async function openLayer(page) {
  const handle = await page.locator("dialog.page-overlay[open]:not(.page-overlay-loading-page) iframe.page-overlay-frame").elementHandle();
  const frame = await handle.contentFrame();
  await frame.waitForLoadState("load");
  return frame;
}

async function figureIn(layer, pageId) {
  const end = Date.now() + 30000;
  while (Date.now() < end) {
    const frame = layer.childFrames().find((each) => each.url().includes(`/pages/${pageId}/figure`));
    if (frame) {
      try {
        await frame.waitForLoadState("load");
        return frame;
      } catch {
        // Replaced meanwhile; look again.
      }
    }
    await sleep(100);
  }
  throw new Error(`no frame of page ${pageId} in the layer`);
}

// Saves a visitor's answers on the page, as the public host does, straight in the fixture database.
function visitorSaves(work, pageId) {
  const script = "import sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
    + "c.execute(\"INSERT INTO page_answers (page_id, email, data, saved_at) VALUES (?, 'kim@example.org', '{}', '2026-12-23T08:00:00Z')\", (sys.argv[2],)); c.commit()";
  const result = spawnSync(PYTHON, ["-c", script, path.join(work, "cockpit.db"), String(pageId)]);
  if (result.status !== 0) throw new Error(`visitorSaves: ${result.stderr}`);
}

async function waitFor(read, done) {
  let value;
  for (let tries = 0; tries < 60; tries++) {
    value = await read();
    if (done(value)) return value;
    await sleep(100);
  }
  return value;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
}

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  const end = Date.now() + 120e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      const up = await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false);
      if (up) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up within 120 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
