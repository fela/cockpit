// Feedback on the page at /: the crosshair key before + at the rail's top does what + does, with a part
// of the page picked first. Checks, at phone and desktop width:
// - the rail's top line holds Feedback, then +, as two keys of the same size, Feedback drawn as the crosshair;
// - pressing Feedback starts picking and keeps the Add dialog closed, Feedback lit;
// - a click on a part opens the Add dialog with that part attached;
// - Add makes the item, and its summary carries the part;
// - Escape before a pick leaves no Add dialog open, and the F key does the same as the key;
// - + clicked and closed leaves no focus ring on it; opened with the A key, focus returns to +;
// - on a phone's item screen, each bar key takes its own taps, and "Your items" shows its name whole or hides it,
//   never a stub ending in "…", with Reload and the warning key in the bar or an Undo on the link;
// - from 320 to 430 px wide, with Reload, the warning key, both or neither, with or without a note of presses
//   waiting to send, and with a one- or three-digit count, the link's icon, count and Undo each show whole and the
//   note whole or not at all; at 430 px Reload stays beside the Undo, and once the Undo ends both keys show again;
// - no page errors.
// Saves a screenshot of the two keys and of the dialog per width in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what
// it needs) and drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/feedback_add.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-feedback-add-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const cookie = { cookie: `${info.name}=${info.value}`, origin: info.origin };
    const user = (method, url) => call(info.origin, cookie, method, url);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const [width, height] of [[360, 800], [390, 844], [1280, 900]]) {
      const context = await browser.newContext({ viewport: { width, height } });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      page.setDefaultTimeout(5000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator(".rail-actions #feedback-mode").waitFor({ state: "attached", timeout: 30e3 });
      // On a phone the rail is the list screen, apart from the item's.
      if (width < 640) await page.evaluate(() => setPhoneScreen(true, false));
      await page.locator("#sidebar .side-row").first().waitFor({ timeout: 30e3 });

      // Reload leads these keys only while a newer Cockpit runs (UI-13); the offline note's key takes no room until a
      // lasting state lights it (UI-91).
      const keys = await page.evaluate(() => [...document.querySelector(".rail-actions").children].filter((el) => el.getBoundingClientRect().width > 0 && getComputedStyle(el).visibility === "visible").map((el) => {
        const box = el.getBoundingClientRect();
        return { id: el.id || el.className, w: Math.round(box.width), h: Math.round(box.height), icon: el.querySelector("svg")?.getAttribute("class") };
      }));
      check(`${width} px: Feedback comes first, then +`, keys[0]?.id === "feedback-mode" && keys[1]?.id.includes("sidebar-add"), JSON.stringify(keys));
      check(`${width} px: Feedback is drawn as the crosshair`, keys[0]?.icon === "icon icon-pick", JSON.stringify(keys[0]));
      check(`${width} px: Feedback and + are the same size`, keys[0]?.w === keys[1]?.w && keys[0]?.h === keys[1]?.h && keys[0]?.w > 0, JSON.stringify(keys));
      await page.locator(".rail-actions").screenshot({ path: path.join(work, `rail-keys-${width}.png`) });

      // Escape before a pick leaves nothing open.
      await page.locator("#feedback-mode").click();
      const picking = await page.evaluate(() => ({
        picking: ui.picking, bar: !document.getElementById("pick-bar").hidden, add: !document.getElementById("add-box").hidden,
        lit: document.getElementById("feedback-mode").classList.contains("on"), words: document.getElementById("pick-bar").innerText,
      }));
      check(`${width} px: Feedback starts picking with the Add dialog closed`,
        picking.picking === "add" && picking.bar && !picking.add && picking.lit && picking.words.includes("your to-do is about"), JSON.stringify(picking));
      await page.keyboard.press("Escape");
      await sleep(200);
      const after = await page.evaluate(() => ({ picking: ui.picking, adding: ui.adding, add: !document.getElementById("add-box").hidden }));
      check(`${width} px: Escape before a pick leaves no dialog open`, !after.picking && !after.adding && !after.add, JSON.stringify(after));

      // The F key does the same; a pick opens Add with the part attached.
      await page.evaluate(() => document.activeElement && document.activeElement.blur());
      await page.keyboard.press("f");
      check(`${width} px: the F key starts the same pick`, await page.evaluate(() => ui.picking === "add" && ui.adding), "not picking");
      const row = page.locator("#sidebar .side-row").first();
      const rowText = (await row.innerText()).split("\n")[0].trim();
      await row.click();
      const area = page.locator('#add-box textarea[data-key="add:new"]');
      await area.waitFor();
      const attached = await page.evaluate(() => ({ part: document.querySelector("#add-box .add-part")?.innerText || "", picking: ui.picking }));
      check(`${width} px: picking a part opens Add with the part attached`, attached.part.includes("Attached") && !attached.picking, JSON.stringify(attached));
      await sleep(250);
      await page.locator("#add-box .add-panel").screenshot({ path: path.join(work, `add-with-part-${width}.png`), timeout: 30e3 });

      const title = `Feedback key test ${width} ${Date.now()}`;
      await area.fill(title);
      await page.locator("#add-box .add-foot button.primary").click();
      const summary = await waitFor(async () => {
        const state = await user("GET", "/api/state");
        const item = state.items.find((one) => one.title === title);
        return item ? item.summary : null;
      }, (value) => value !== null, 20e3);
      check(`${width} px: Add makes the item with the part in its summary`, Boolean(summary) && summary.includes("Attached part of the page"),
        `${summary} (row ${rowText})`);

      // + opened with a click and closed with Escape leaves no ring on +; opened with the A key, the
      // focus goes back to it.
      if (width < 640) await page.evaluate(() => setPhoneScreen(true, false));
      await page.locator(".rail-actions .sidebar-add").click();
      await page.locator('#add-box textarea[data-key="add:new"]').waitFor();
      await page.keyboard.press("Escape");
      await sleep(200);
      const ring = await page.evaluate(() => ({
        open: !document.getElementById("add-box").hidden,
        ringed: [...document.querySelectorAll(".rail-actions > *")].filter((el) => el.matches(":focus-visible")).map((el) => el.id || el.className),
      }));
      check(`${width} px: + clicked, then Escape, leaves no ring on the rail's keys`, !ring.open && ring.ringed.length === 0, JSON.stringify(ring));
      await page.keyboard.press("a");
      await page.locator('#add-box textarea[data-key="add:new"]').waitFor();
      await page.keyboard.press("Escape");
      await sleep(200);
      check(`${width} px: opened with A, Escape gives + the focus back`,
        await page.evaluate(() => document.activeElement?.classList.contains("sidebar-add")), await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 80)));

      // The phone's item screen bar holds Feedback right before +, and Feedback starts the pick.
      if (width < 640) {
        await page.evaluate(() => setPhoneScreen(false, false));
        await page.locator(".phone-bar .phone-feedback").waitFor();
        const bar = await page.evaluate(() => [...document.querySelector(".phone-bar").children].filter((el) => el.getBoundingClientRect().width > 0 && getComputedStyle(el).visibility === "visible").map((el) => {
          const box = el.getBoundingClientRect();
          return { key: el.className, w: Math.round(box.width), h: Math.round(box.height), icon: el.querySelector("svg")?.getAttribute("class") };
        }));
        const at = bar.findIndex((key) => key.key.includes("phone-feedback"));
        check(`${width} px item screen: the bar ends with Feedback, then +, the same size`,
          at >= 0 && at === bar.length - 2 && bar[at + 1].key.includes("phone-add") && bar[at].icon === "icon icon-pick"
          && bar[at].w === bar[at + 1].w && bar[at].h === bar[at + 1].h, JSON.stringify(bar));
        // Each small key answers a tap 44 px across, wider than the key: a tap 20 px either side of a key's middle lands
        // on that key, never its neighbour, with Reload and the warning key crowding the bar as well.
        const taps = () => page.evaluate(() => [...document.querySelectorAll(".phone-bar .button")].filter((key) => key.checkVisibility()).map((key) => {
          const box = key.getBoundingClientRect();
          const missed = [-20, 0, 20].filter((dx) => !key.contains(document.elementFromPoint(box.left + box.width / 2 + dx, box.top + box.height / 2)));
          return { key: key.getAttribute("aria-label") || key.className, left: Math.round(box.left), right: Math.round(box.right), missed };
        }));
        // The list's name shows whole or not at all: a clipped name, down to a stray "…", reads as broken.
        const name = () => page.evaluate(() => {
          const label = document.querySelector(".phone-back > .label");
          return { shown: label.checkVisibility(), width: label.clientWidth, needs: label.scrollWidth };
        });
        const named = await name();
        check(`${width} px item screen: Your items shows its whole name beside Back, Forward, Feedback and +`, named.shown && named.needs <= named.width, JSON.stringify(named));
        const spread = await taps();
        check(`${width} px item screen: Back, Forward, Feedback and + each take their own taps`,
          ["Back", "Forward", "Feedback", "Add to your work"].every((name) => spread.some((key) => key.key === name)) && spread.every((key) => !key.missed.length), JSON.stringify(spread));
        const crowd = () => page.evaluate(() => { document.querySelector(".phone-reload").hidden = false; document.querySelector(".phone-bar .offline-note-key").classList.add("available"); });
        await crowd();
        const crowded = await taps();
        check(`${width} px item screen: with Reload and the warning key in the bar, every key takes its own taps and none overlaps the next`,
          crowded.length === spread.length + 2 && crowded.every((key, index) => !key.missed.length && (!index || crowded[index - 1].right <= key.left)), JSON.stringify(crowded));
        // A redraw in between may take the two keys away again.
        await crowd();
        const crowdedName = await name();
        check(`${width} px item screen: with Reload and the warning key in the bar, Your items shows its name whole or hides it`,
          !crowdedName.shown || crowdedName.needs <= crowdedName.width, JSON.stringify(crowdedName));
        // At every phone width, with Reload, the warning key, both or neither in the bar, with no note of presses waiting
        // to send, a one- or a two-digit one, and with a one- or a three-digit count, Your items' icon, count and Undo
        // each show whole: inside the link, the icon at its padding and each clear of the next. The name and the note
        // show whole or not at all, and the bar's parts stand clear of each other on the screen. Returns what was cut,
        // and whether Reload stood beside the link at 430 px.
        const crowdings = { neither: [false, false], Reload: [true, false], "the warning key": [false, true], both: [true, true] };
        const sweep = async (held) => {
          const cut = [];
          let roomy = null;
          for (const across of [320, 360, 390, 412, 430]) {
            await page.setViewportSize({ width: across, height });
            const cases = await page.evaluate(({ crowdings, held }) => {
              const count = document.querySelector(".phone-count");
              const was = { count: count.textContent, wide: count.classList.contains("wide") };
              const note = document.getElementById("unsent");
              const found = [];
              for (const [crowd, [reload, warning]] of Object.entries(crowdings)) for (const waiting of [0, 1, 12]) for (const steps of ["4", "123"]) {
                document.querySelector(".phone-reload").hidden = !reload;
                document.querySelector(".phone-bar .offline-note-key").classList.toggle("available", warning);
                // As errors.js showUnsent writes it.
                note.hidden = !waiting;
                note.replaceChildren(`${waiting} waiting`, Object.assign(document.createElement("span"), { className: "unsent-rest", textContent: " to send" }));
                count.textContent = steps;
                count.classList.toggle("wide", steps.length >= 3);
                const link = document.querySelector(".phone-items").getBoundingClientRect();
                const back = document.querySelector(".phone-back");
                const shown = [".phone-back > .icon", ".phone-count", ".phone-items > .busy-undo"].map((part) => document.querySelector(part))
                  .filter((part) => part?.checkVisibility()).map((part) => part.getBoundingClientRect());
                const label = document.querySelector(".phone-back > .label");
                const start = back.getBoundingClientRect().left + parseFloat(getComputedStyle(back).paddingLeft);
                const bar = [...document.querySelectorAll(".phone-bar > :not(.phone-lead), .phone-lead > *")]
                  .filter((part) => part.checkVisibility()).map((part) => part.getBoundingClientRect());
                found.push({
                  crowd, waiting, steps,
                  whole: shown.every((box, at) => box.left >= (at ? shown[at - 1].right : start) - 0.5 && box.right <= link.right + 0.5),
                  named: !label.checkVisibility() || label.scrollWidth <= label.clientWidth,
                  noted: !note.checkVisibility() || note.scrollWidth <= note.clientWidth,
                  apart: bar.every((box, at) => (!at || box.left >= bar[at - 1].right - 0.5) && box.left >= -0.5 && box.right <= innerWidth + 0.5),
                  undo: !held || Boolean(document.querySelector(".phone-items.holding > .busy-undo")),
                  reload: document.querySelector(".phone-reload").checkVisibility(),
                  parts: shown.map((box) => `${Math.round(box.left)}-${Math.round(box.right)}`).join(" "), link: `${Math.round(link.left)}-${Math.round(link.right)}`,
                  note: note.checkVisibility() ? `${note.textContent} ${Math.round(note.getBoundingClientRect().left)}-${Math.round(note.getBoundingClientRect().right)}` : "",
                });
              }
              note.hidden = true;
              count.textContent = was.count;
              count.classList.toggle("wide", was.wide);
              return found;
            }, { crowdings, held });
            for (const parts of cases) {
              if (!parts.whole || !parts.named || !parts.noted || !parts.apart || !parts.undo) {
                cut.push(`${across} px with ${parts.crowd}, ${parts.waiting} waiting to send, a count of ${parts.steps}: ${JSON.stringify(parts)}`);
              }
              if (across === 430 && parts.crowd === "Reload" && !parts.waiting && parts.steps === "4") roomy = parts.reload;
            }
          }
          await page.setViewportSize({ width, height });
          return { cut, roomy };
        };
        const plainSweep = await sweep(false);
        check(`${width} px item screen: at 320 to 430 px, with Reload, the warning key, both or neither, with or without a note of presses waiting to send, Your items' icon and count and the note show whole`,
          !plainSweep.cut.length, plainSweep.cut.join(" | "));
        await page.evaluate(() => { document.querySelector(".phone-reload").hidden = true; document.querySelector(".phone-bar .offline-note-key").classList.remove("available"); });
        await page.locator(".phone-bar .phone-feedback").click();
        const lit = await page.evaluate(() => ({ picking: ui.picking, lit: document.querySelector(".phone-bar .phone-feedback").classList.contains("on") }));
        check(`${width} px item screen: Feedback starts picking and lights up`, lit.picking === "add" && lit.lit, JSON.stringify(lit));
        await page.locator(".phone-bar").screenshot({ path: path.join(work, `phone-bar-picking-${width}.png`) });
        await page.keyboard.press("Escape");
        await sleep(200);
        const unlit = await page.evaluate(() => ({ picking: ui.picking, lit: document.querySelector(".phone-bar .phone-feedback").classList.contains("on") }));
        check(`${width} px item screen: Escape ends the pick and the light`, !unlit.picking && !unlit.lit, JSON.stringify(unlit));
        // An Add's Undo on Your items (UI-24) shows whole, and the name beside it whole or not at all.
        await page.locator(".phone-bar .phone-add").click();
        await page.locator('#add-box textarea[data-key="add:new"]').fill(`Held Add ${width} ${Date.now()}`);
        await page.keyboard.press("Enter");
        const undo = page.locator(".phone-items.holding > .busy-undo");
        await undo.waitFor();
        const held = { name: await name(), undo: await page.evaluate(() => {
          const items = document.querySelector(".phone-items").getBoundingClientRect();
          const box = document.querySelector(".phone-items > .busy-undo").getBoundingClientRect();
          return { left: Math.round(box.left), right: Math.round(box.right), itemsLeft: Math.round(items.left), itemsRight: Math.round(items.right) };
        }) };
        await page.locator(".phone-bar").screenshot({ path: path.join(work, `phone-bar-undo-${width}.png`) });
        check(`${width} px item screen: with an Undo on Your items, the Undo shows whole and the name whole or not at all`,
          held.undo.left >= held.undo.itemsLeft && held.undo.right <= held.undo.itemsRight && (!held.name.shown || held.name.needs <= held.name.width), JSON.stringify(held));
        // A crowded bar gives the Undo the room: Reload and the warning key step aside while it lasts where the bar
        // would cut it, stay where there is room, and come back once it ends.
        const heldSweep = await sweep(true);
        check(`${width} px item screen: at 320 to 430 px, with Reload, the warning key, both or neither, with or without a note of presses waiting to send, an Undo on Your items shows whole beside its icon`,
          !heldSweep.cut.length, heldSweep.cut.join(" | "));
        check(`${width} px item screen: at 430 px Reload stays beside the Undo`, heldSweep.roomy === true, String(heldSweep.roomy));
        await undo.click();
        await page.locator(".phone-items:not(.holding)").waitFor();
        // The redraw after the Undo takes the two keys away again, so they are put back to see that nothing hides them.
        await crowd();
        const back = await page.evaluate(() => ({
          reload: document.querySelector(".phone-reload").checkVisibility(), warning: document.querySelector(".phone-bar .offline-note-key").checkVisibility(),
        }));
        check(`${width} px item screen: once the Undo ends, Reload and the warning key are back`, back.reload && back.warning, JSON.stringify(back));
        await page.evaluate(() => { document.querySelector(".phone-reload").hidden = true; document.querySelector(".phone-bar .offline-note-key").classList.remove("available"); });
      }
      check(`${width} px: no page errors`, errors.length === 0, errors.join(" | "));
      await context.close();
    }
    console.error(`  screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failedChecks = results.filter((result) => !result.ok);
  console.error(failedChecks.length ? `${failedChecks.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failedChecks.length ? 1 : 0;
}

// The value `read` gives once `ok` holds it, or its last value after `ms` (5 s unless given).
async function waitFor(read, ok, ms = 5000) {
  const end = Date.now() + ms;
  let value = await read();
  while (!ok(value) && Date.now() < end) {
    await sleep(100);
    value = await read();
  }
  return value;
}

async function call(origin, headers, method, url, body) {
  const response = await fetch(`${origin}${url}`, { method, headers, body });
  const text = await response.text();
  if (!response.ok) throw new Error(`${method} ${url}: ${response.status} ${text}`);
  return text ? JSON.parse(text) : null;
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
