// A Codex request's card leaves at once when the user answers it (SPEC PERM-30), at 1280 px light and 390 px dark.
// Serves this checkout with serve_preview.py and adds one Codex command request to each /api/state and /api/listed
// answer, so no Codex runs. The answer endpoint is held for two seconds:
// - Run takes the card and its Inbox row off before the server answers, and they stay off once it accepted;
// - a refused Deny brings the card back with the server's reason on it;
// - an answer that meets Cockpit restarting (its proxy's bare 502, to the answer and to state reads) brings the card
//   back saying Cockpit may be restarting, with its buttons held. While the card's words are out of view a toast says
//   it instead, and it goes once they come into view, so the two never show together. At 1280 px the card is
//   Gemini's, answered with Allow once, and the restart ends its request: once Cockpit is back the card is gone. At
//   390 px it is Codex's, answered with Run while the user goes to Inbox, and the card takes answers again once a
//   state read gets through.
// Prints one line per check, saves screenshots as codex-card-<width>-*.png in the work folder (the 1280 px restart one
// as gemini-card-1280-restarting.png), and exits 1 when one failed.  Usage, from the checkout: node tests/browser/codex_request_card.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, fullState } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const HOLD = 2000;

// The request the user runs and the one whose Deny is refused ask different things, so the screenshots tell them apart.
function codexRequest(id) {
  const run = !id.startsWith("deny");
  // As acp_agent.py puts a Gemini shell call on the page.
  if (id === "away1280") return {
    id, request_id: 7, method: "session/request_permission", provider: "gemini",
    params: { threadId: "44444444-4444-4444-8444-444444444444", reason: "May I list the exports to check the weekly reminder file?",
      cwd: "/home/u/dev/tasks", command: "ls /tmp/tasks-export", shell: true, paths: [], diffs: [], outsideSandbox: false,
      availableDecisions: ["accept", "decline", "cancel"] },
  };
  return {
    id, request_id: 7, method: "item/commandExecution/requestApproval",
    params: { threadId: "44444444-4444-4444-8444-444444444444", turnId: "t1", itemId: "i1",
      reason: run ? "May I list the exports to check the weekly reminder file?" : "May I delete last month's exports?",
      command: run ? "/bin/bash -lc 'ls /tmp/tasks-export'" : "/bin/bash -lc 'rm -r /tmp/tasks-export/2026-10'",
      cwd: "/home/u/dev/tasks",
      // A card with the checker's review note too, so the toast follows the answer's notice and not that note.
      ...(id.startsWith("away") && { review: "The checker found nothing risky in this call." }) },
  };
}

let failures = 0;
function check(ok, words) {
  console.log(`${ok ? "ok  " : "FAIL"} ${words}`);
  if (!ok) failures += 1;
}

async function main() {
  const work = workFolder("cockpit-codex-card-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
  let browser;
  try {
    browser = await chromium.launch({ executablePath: CHROMIUM });
    const info = await harnessUp(work, server);
    for (const [width, scheme] of [[1280, "light"], [390, "dark"]]) {
      const phone = width < 600;
      const at = `${width} px ${scheme}`;
      // Each look has its own two requests: one the user runs, one whose Deny the server refuses.
      const accepted = `run${width}`;
      const refused = `deny${width}`;
      const restarting = `away${width}`;
      const open = new Set([accepted, refused, restarting]);
      const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme: scheme });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const requests = () => [...open].map(codexRequest);
      // While Cockpit restarts, its proxy answers every request with a bare 502.
      let down = false;
      await context.route("**/api/state", async (route) => {
        if (down) return route.fulfill({ status: 502, body: "" }).catch(() => {});
        const full = await fullState(route).catch(() => null);
        if (!full) return;
        // A read still under way when the look's context closes has nothing left to answer.
        const state = await full.response.json().catch(() => null);
        if (!state) return;
        await route.fulfill({ ...full, json: { ...state, codex_requests: requests(), away: null } }).catch(() => {});
      });
      await context.route("**/api/listed", async (route) => {
        const response = await route.fetch().catch(() => null);
        if (!response) return;
        const listed = await response.json();
        await route.fulfill({ response, json: { ...listed, codex_requests: [...open] } }).catch(() => {});
      });
      const answers = [];
      const answered = new Map();
      await context.route("**/api/codex/requests/*/answer", async (route) => {
        const id = route.request().url().split("/").at(-2);
        answers.push({ id, body: route.request().postDataJSON(), at: Date.now() });
        await sleep(HOLD);
        answered.set(id, Date.now());
        if (id === restarting) {
          await route.fulfill({ status: 502, body: "" }).catch(() => {});
          return;
        }
        if (id === refused) {
          await route.fulfill({ status: 409, contentType: "application/json", json: { detail: "Codex already ended that turn" } }).catch(() => {});
          return;
        }
        open.delete(id);
        await route.fulfill({ status: 200, contentType: "application/json", json: { ok: true } }).catch(() => {});
      });
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(String(error)));
      await page.goto(`${info.origin}/`, { waitUntil: "load", timeout: 120e3 });
      await page.waitForSelector(`#sidebar li.warn-row[data-codex="${accepted}"]`, { state: "attached", timeout: 60e3 });

      const openCard = async (id) => {
        if (phone) await page.evaluate(() => setPhoneScreen(true, false));
        await page.locator(`#sidebar li.warn-row[data-codex="${id}"] .side-row`).click();
        await page.waitForSelector(`#next [data-codex="${id}"]`, { timeout: 15e3 });
        await sleep(400);
      };
      const shown = (id) => page.evaluate((key) => {
        const stand = (selector) => [...document.querySelectorAll(selector)].find((el) => !el.closest(".motion-ghost, .close-copy"));
        const card = stand(`#next [data-codex="${key}"]`);
        return { card: Boolean(card), row: Boolean(stand(`#sidebar li.warn-row[data-codex="${key}"]`)),
          error: card?.querySelector(".request-error")?.textContent || "" };
      }, id);

      // Logs in the page each time the card and its row go off or come back, so a slow test driver cannot blur the
      // order; a redraw that replaces the card for a moment does not count as taking it off.
      const watch = (id) => page.evaluate((key) => {
        window.cardLog = [];
        let was = false;
        // A card or row leaving plays out on a copy (motion.js); that copy is not the card.
        const stands = (selector) => [...document.querySelectorAll(selector)].some((el) => !el.closest(".motion-ghost, .close-copy"));
        new MutationObserver(() => queueMicrotask(() => {
          const off = !stands(`#next [data-codex="${key}"]`) && !stands(`#sidebar li.warn-row[data-codex="${key}"]`);
          if (off !== was) window.cardLog.push([Date.now(), off]);
          was = off;
        })).observe(document.body, { childList: true, subtree: true });
      }, id);
      // Whether the card was off, and stayed off, from before the server answered until it did.
      const goneBefore = async (id) => {
        const log = await page.evaluate(() => window.cardLog);
        const answeredAt = answered.get(id) ?? Infinity;
        const before = log.filter(([time]) => time < answeredAt);
        return { log, answeredAt, early: before.length > 0 && before.at(-1)[1] === true };
      };

      await openCard(accepted);
      await page.screenshot({ path: path.join(work, `codex-card-${width}-before.png`) });
      const card = page.locator(`#next [data-codex="${accepted}"]`);
      await watch(accepted);
      await card.getByRole("button", { name: "Run", exact: true }).click();
      await sleep(150);
      const right = await shown(accepted);
      const { early } = await goneBefore(accepted);
      check(answers.length === 1 && answers[0].body.decision === "accept", `${at}: Run sent its answer ${JSON.stringify(answers)}`);
      check(early && !right.card && !right.row, `${at}: Run takes the card and its row off before the server answers ${JSON.stringify({ ...right, early })}`);
      await page.screenshot({ path: path.join(work, `codex-card-${width}-after-run.png`) });
      await sleep(HOLD + 1500);
      const later = await shown(accepted);
      check(!later.card && !later.row, `${at}: the card stays off once the server accepted ${JSON.stringify(later)}`);

      await openCard(refused);
      await watch(refused);
      await page.locator(`#next [data-codex="${refused}"]`).getByRole("button", { name: "Deny", exact: true }).click();
      await sleep(150);
      const gone = await shown(refused);
      const denied = await goneBefore(refused);
      check(denied.early, `${at}: Deny takes the card off at once too ${JSON.stringify({ ...gone, ...denied })}`);
      if (phone) await sleep(HOLD + 800);
      else {
        // The refusal arrives while the user holds a press on another request's row: that row is not redrawn until the
        // press ends, so the click lands on what the user pressed.
        const row = `#sidebar li.warn-row[data-codex="${restarting}"] .side-row`;
        await page.locator(row).hover();
        await page.evaluate((sel) => { document.querySelector(sel).dataset.mark = "1"; }, row);
        // The server refuses HOLD ms after the answer reached it; the press starts shortly before.
        await sleep(answers.find((answer) => answer.id === refused).at + HOLD - 500 - Date.now());
        const downAt = Date.now();
        await page.mouse.down();
        while (!answered.has(refused) && Date.now() - downAt < 2000) await sleep(50);
        await sleep(300);
        const kept = await page.evaluate((sel) => document.querySelector(sel)?.dataset.mark === "1", row);
        const upAt = Date.now();
        await page.mouse.up();
        await sleep(400);
        const pressed = await shown(restarting);
        const during = downAt < answered.get(refused) && answered.get(refused) < upAt;
        check(during && kept && pressed.card,
          `${at}: a press held while a refusal arrives keeps its row and opens its request ${JSON.stringify({ ...pressed, during, kept })}`);
      }
      // The refused card comes back in Inbox; open it to read the reason.
      const back = await shown(refused);
      if (!back.card && back.row) await openCard(refused);
      const reason = await shown(refused);
      check(reason.card && reason.error.includes("Codex already ended that turn"),
        `${at}: a refused answer brings the card back with the reason ${JSON.stringify(reason)}`);
      await page.screenshot({ path: path.join(work, `codex-card-${width}-refused.png`) });

      await openCard(restarting);
      const held = () => page.evaluate((key) => {
        const card = [...document.querySelectorAll(`#next [data-codex="${key}"]`)].find((el) => !el.closest(".motion-ghost, .close-copy"));
        const note = card?.querySelector(".answer-notice");
        const box = note?.getBoundingClientRect();
        return { card: Boolean(card), row: Boolean(document.querySelector(`#sidebar li.warn-row[data-codex="${key}"]`)),
          note: note?.textContent || "", noteInView: Boolean(box && box.height > 0 && box.top >= 0 && box.bottom <= window.innerHeight),
          error: card?.querySelector(".request-error")?.textContent || "",
          buttons: [...(card?.querySelectorAll("button.button") || [])].map((button) => button.disabled),
          toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent };
      }, restarting);
      const sentBefore = answers.length;
      down = true;
      await page.locator(`#next [data-codex="${restarting}"]`).getByRole("button", { name: phone ? "Run" : "Allow once", exact: true }).click();
      // On the phone the user goes to Inbox while the answer is on its way, so the card's words are hidden.
      if (phone) await page.evaluate(() => setPhoneScreen(true, false));
      await sleep(HOLD + 800);
      const first = await held();
      check(!(first.toast && first.noteInView) && (first.noteInView || first.toast.includes("Cockpit may be restarting"))
        && (!phone || !first.noteInView), `${at}: the failed answer says so once, on the card or in a toast ${JSON.stringify(first)}`);
      // On a short screen the toast stays while the card's words are only partly in view, and goes once all of them are.
      if (phone) {
        await page.setViewportSize({ width, height: 300 });
        await openCard(restarting);
        // Size the window so its bottom edge cuts through the note, whatever the page's scroll height.
        const noteBox = () => page.evaluate((key) => {
          const card = [...document.querySelectorAll(`#next [data-codex="${key}"]`)].find((el) => !el.closest(".motion-ghost, .close-copy"));
          const box = card.querySelector(".answer-notice").getBoundingClientRect();
          return { top: box.top, bottom: box.bottom };
        }, restarting);
        const box = await noteBox();
        await page.setViewportSize({ width, height: Math.round((box.top + box.bottom) / 2) });
        await sleep(300);
        const cut = await noteBox();
        const partly = cut.top < page.viewportSize().height && cut.bottom > page.viewportSize().height;
        const clipped = await held();
        check(partly && clipped.toast.includes("Cockpit may be restarting"),
          `${at} short: the toast stays while the card's words are partly in view ${JSON.stringify({ partly, ...clipped })}`);
        await page.setViewportSize({ width, height: 900 });
        await sleep(300);
        const whole = await held();
        check(whole.noteInView && !whole.toast, `${at} short: the toast goes once the card's words are in view ${JSON.stringify(whole)}`);
      }
      if (!first.noteInView) await openCard(restarting);
      const away = await held();
      const words = phone ? "Cockpit may be restarting. Answer again once it is back."
        : "Cockpit may be restarting, which would end Gemini's request.";
      check(away.card && away.noteInView && away.note.includes(words) && !away.error && away.buttons.length > 0
        && away.buttons.every(Boolean) && !away.toast && answers.length === sentBefore + 1,
        `${at}: the card comes back saying Cockpit may be restarting, its buttons held, and no toast with it ${JSON.stringify(away)}`);
      await page.screenshot({ path: path.join(work, `${phone ? "codex" : "gemini"}-card-${width}-restarting.png`) });
      // A restart ends a Gemini request (acp_agent.py), so Cockpit comes back without it; a Codex request outlives it.
      if (!phone) open.delete(restarting);
      down = false;
      const settled = (state) => (phone ? state.card && !state.note : !state.card && !state.row);
      let freed = await held();
      for (let waited = 0; !settled(freed) && waited < 20e3; waited += 250) {
        await sleep(250);
        freed = await held();
      }
      check(settled(freed) && freed.buttons.every((disabled) => !disabled), phone
        ? `${at}: once a state read gets through, the card takes answers again ${JSON.stringify(freed)}`
        : `${at}: once Cockpit is back without the request, its card and row are gone ${JSON.stringify(freed)}`);

      const fits = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
      check(fits, `${at}: nothing is wider than the window`);
      check(errors.length === 0, `${at}: no page errors ${JSON.stringify(errors)}`);
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  console.log(failures ? `${failures} failed` : "all passed");
  process.exitCode = failures ? 1 : 0;
}

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  const end = Date.now() + 180e3;
  while (Date.now() < end) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      const up = await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false);
      if (up) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up within 180 s");
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
