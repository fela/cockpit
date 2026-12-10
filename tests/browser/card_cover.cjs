// A task's picture (SPEC NEXT-68, app.js `liftCover`): the banner across the top of the step's card in Next up.
// Checks, on the main page at phone and desktop width, light and dark:
// - a card whose item has a picture shows it as the banner, edge to edge, and not again in the image strip;
// - a step whose body starts with an image, with or without words under it, keeps it in the body, once, and the
//   item's picture is the banner; on an item with no picture no banner shows and the menu has no picture entry;
// - Hide picture on the ⋯ takes the banner away and leaves Show picture in the menu; Show picture brings it back;
// - a picture that arrives while a pictureless card is open shows once the card opens again, after a reload or after
//   another card filled Next up; after a reload only the first poll's drawing counts as opening it again;
// - a snoozed step's card and a handed step's card show the item's picture as the banner;
// - no page errors.
// Saves a screenshot of each card per width in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and
// drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/card_cover.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder, screenshotRedrawn } = require("./work.cjs");
const zlib = require("node:zlib");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
// The harness's agent token and second fake session (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const TOKEN = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "card-cover-test" };

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-card-cover-");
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
    const agent = (method, url, body) => call(info.origin, { ...TOKEN, "content-type": "application/json" }, method, url,
      body === undefined ? undefined : JSON.stringify(body));
    const user = (method, url, body) => call(info.origin, { ...cookie, "content-type": "application/json" }, method, url,
      body === undefined ? undefined : JSON.stringify(body));
    const snooze = (stepId) => user("POST", `/api/steps/${stepId}/snooze`, { until: "2099-01-01T08:00:00Z" });
    // An item shows one card at a time, so each of this run's steps is closed before the next is put. The user
    // closes it: an agent's Done on the step the user is on would wait for the user to leave it.
    const finish = (stepId) => user("POST", `/api/steps/${stepId}/dismiss`, {});

    // The fixture database's open steps are snoozed, so this run's steps are Next up, one at a time.
    const initial = await user("GET", "/api/state");
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((step) => snooze(step.id)));

    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const [width, height, scheme] of [[390, 844, "light"], [1280, 900, "light"], [1280, 900, "dark"]]) {
      const at = `${width} px, ${scheme}`;
      const run = `${Date.now()}-${width}-${scheme}`;
      const key = `note:card-cover-${run}`;
      const item = await agent("PUT", "/api/items", { key, title: "Card cover test", priority: "urgent" });
      const bare = await agent("PUT", "/api/items", { key: `${key}-bare`, title: "Card cover test, no picture", priority: "urgent" });
      const addImage = (owner, width) => call(info.origin, { ...TOKEN, "content-type": "image/png" }, "POST",
        `/api/items/${owner.id}/images`, png(width, 90));
      let cover = await addImage(item, 300);
      const shot = await addImage(item, 240);
      const redrawn = await addImage(item, 360);
      const bareShot = await addImage(bare, 260);
      const bareCover = await addImage(bare, 320);
      const late = await agent("PUT", "/api/items", { key: `${key}-late`, title: "Card cover test, late picture", priority: "urgent" });
      const lateCover = await addImage(late, 280);
      await agent("POST", `/api/item-images/${cover.id}/cover`);
      const putStep = async (on, need, body) => (await agent("POST", "/api/steps", {
        item_key: on.key, need: `${need}-${run}`, ask: "Ship the new form?", score: 100, session_id: SESSION_B, body,
      })).step.id;
      const src = (image) => `/item-images/${image.id}`;

      const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme });
      // A cookie in the jar, not a request header: the service worker serves later loads, and its fetches carry no
      // extra headers, so a header-only sign-in sent the second load to Google.
      await context.addCookies([{ name: info.name, value: info.value, domain: new URL(info.origin).hostname, path: "/", secure: true, httpOnly: true, sameSite: "Lax" }]);
      const page = await context.newPage();
      page.setDefaultTimeout(30e3);
      // A minute without the user answers the "Back after" dialog as the user would, so it covers nothing.
      await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click()
        .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
      let moves = 0;
      await page.addLocatorHandler(page.locator("#idle-veil"), () => page.mouse.move(5 + (moves++ % 2), 5)
        .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      // The card for `stepId` in Next up, on a page loaded afresh.
      const open = async (stepId) => {
        await page.goto(`${info.origin}/`, { timeout: 60e3 });
        const card = page.locator(`#next > .next-card[data-step="${stepId}"]`);
        await card.waitFor({ timeout: 60e3 });
        return card;
      };
      const banner = (card) => card.locator(":scope > .card-cover > img.figure-image");
      const count = (card, image) => card.locator(`img[src="${src(image)}"]`).count();
      // The page draws the state afresh, as it does when the server says something changed.
      const redraw = () => page.evaluate(() => { ui.pendingRender = true; return refresh(); });
      const save = async (card, name) => {
        await sleep(300);
        const file = path.join(work, `card-cover-${name}-${width}-${scheme}.png`);
        await screenshotRedrawn(card, { path: file, timeout: 30e3 });
        console.error(`  screenshot: ${file}`);
      };

      // The item's picture over a step with words only.
      const plain = await putStep(item, "plain", "The export form now asks which lists to include.");
      let card = await open(plain);
      check(`${at}: the item's picture shows as the banner`,
        (await banner(card).getAttribute("src")) === src(cover) && await banner(card).isVisible()
          && (await card.evaluate((el) => el.classList.contains("has-cover"))), await card.evaluate((el) => el.outerHTML.slice(0, 400)));
      check(`${at}: the item's picture shows once, not in the image strip`,
        (await count(card, cover)) === 1 && (await card.locator(`.thumbs img[src="${src(cover)}"]`).count()) === 0,
        `${await count(card, cover)} times`);
      const edges = await card.evaluate((el) => {
        const outer = el.getBoundingClientRect();
        const style = getComputedStyle(el);
        const inner = { left: outer.left + parseFloat(style.borderLeftWidth), right: outer.right - parseFloat(style.borderRightWidth),
          top: outer.top + parseFloat(style.borderTopWidth) };
        const box = el.querySelector(":scope > .card-cover").getBoundingClientRect();
        return { left: box.left - inner.left, right: inner.right - box.right, top: box.top - inner.top };
      });
      check(`${at}: the banner reaches the card's edges and top`,
        Math.abs(edges.left) <= 1 && Math.abs(edges.right) <= 1 && Math.abs(edges.top) <= 1, JSON.stringify(edges));
      await save(card, "plain");

      // A new picture for the item replaces the shown one on the same open card at once.
      // The old picture stays one of the item's images, so it may show in the image strip.
      await agent("POST", `/api/item-images/${redrawn.id}/cover`);
      await redraw();
      const replaced = await waitFor(() => banner(card).getAttribute("src"), (value) => value === src(redrawn), 10e3);
      check(`${at}: a replaced picture shows at once on the open card`,
        replaced === src(redrawn) && (await count(card, redrawn)) === 1
          && (await card.locator(":scope > .card-cover img").count()) === 1, `${replaced}, ${await count(card, redrawn)} times`);
      cover = redrawn;
      await finish(plain);

      // A lone uncaptioned screenshot first in the body stays in the body, whole, under the item's picture.
      const lone = await putStep(item, "lone", `![](image:${shot.id})\n\nThe form after the change.`);
      card = await open(lone);
      check(`${at}: a lone uncaptioned first image stays in the body, once`,
        (await card.locator(`.prose.body img[src="${src(shot)}"]`).count()) === 1 && (await count(card, shot)) === 1,
        `${await count(card, shot)} times`);
      const whole = await waitFor(() => card.locator(`.prose.body img[src="${src(shot)}"]`).evaluate((img) => img.complete
        && img.naturalWidth > 0 && Math.abs(img.clientWidth / img.clientHeight - img.naturalWidth / img.naturalHeight) < 0.02),
        (value) => value, 10e3);
      check(`${at}: the lone first image loads and shows whole, uncropped`, whole, "not loaded or cropped");
      check(`${at}: over a lone first image the item's picture is the banner`,
        (await banner(card).getAttribute("src")) === src(cover), await banner(card).getAttribute("src"));
      await save(card, "lone");
      await finish(lone);

      // A first figure with words under it stays in the body; the item's picture is the banner.
      const captioned = await putStep(item, "captioned", `![The new form](image:${shot.id})\n\nThe form after the change.`);
      card = await open(captioned);
      check(`${at}: a captioned first figure stays in the body`,
        (await card.locator(`.prose.body .figure img[src="${src(shot)}"]`).count()) === 1
          && (await card.locator(".prose.body .figure-caption").first().textContent()) === "The new form"
          && (await count(card, shot)) === 1, `${await count(card, shot)} times`);
      check(`${at}: over a captioned figure the item's picture is the banner`,
        (await banner(card).getAttribute("src")) === src(cover), await banner(card).getAttribute("src"));

      // Hide picture on the ⋯ takes the banner away; the menu then offers Show picture.
      const entry = (words) => card.locator(".step-menu .menu-list [role=menuitem]", { hasText: words });
      await openMenu(card);
      check(`${at}: the menu offers Hide picture`, (await entry("Hide picture").count()) === 1 && (await entry("Show picture").count()) === 0,
        await card.locator(".step-menu .menu-list").textContent());
      await entry("Hide picture").click();
      const hidden = await waitFor(() => card.locator(":scope > .card-cover").count(), (value) => value === 0, 10e3);
      check(`${at}: Hide picture takes the banner away`,
        hidden === 0 && !(await card.evaluate((el) => el.classList.contains("has-cover"))) && (await count(card, cover)) === 0,
        `${hidden} banners`);
      const kept = await waitFor(async () => (await agent("GET", `/api/items?key=${encodeURIComponent(key)}`)).cover_hidden, (value) => value === 1, 15e3);
      check(`${at}: the server keeps the picture hidden`, kept === 1, kept);
      check(`${at}: the captioned figure stays in the body while the picture is hidden`,
        (await card.locator(`.prose.body .figure img[src="${src(shot)}"]`).count()) === 1, "gone");
      await openMenu(card);
      check(`${at}: with the picture hidden the menu offers Show picture`,
        (await entry("Show picture").count()) === 1 && (await entry("Hide picture").count()) === 0,
        await card.locator(".step-menu .menu-list").textContent());
      await closeMenu(card);
      await save(card, "hidden");
      await finish(captioned);

      // Hidden, a lone image stays in the body as any figure, and no banner shows.
      const hiddenLone = await putStep(item, "hidden-lone", `![](image:${shot.id})\n\nThe form after the change.`);
      card = await open(hiddenLone);
      check(`${at}: with the picture hidden a lone first image stays in the body, with no banner`,
        (await card.locator(":scope > .card-cover").count()) === 0
          && (await card.locator(`.prose.body img[src="${src(shot)}"]`).count()) === 1 && (await count(card, shot)) === 1,
        `${await card.locator(":scope > .card-cover").count()} banners, ${await count(card, shot)} images`);

      // Show picture brings the banner back.
      await openMenu(card);
      await entry("Show picture").click();
      const shown = await waitFor(() => card.locator(":scope > .card-cover").count(), (value) => value === 1, 10e3);
      check(`${at}: Show picture brings the banner back`,
        shown === 1 && (await banner(card).getAttribute("src")) === src(cover) && (await count(card, shot)) === 1,
        `${shown} banners`);
      await finish(hiddenLone);

      // On an item with no picture, a lone screenshot stays in the body, no banner shows, and the menu has no picture entry.
      const bareLone = await putStep(bare, "bare-lone", `![](image:${bareShot.id})\n\nThe form after the change.`);
      card = await open(bareLone);
      check(`${at}: on an item with no picture a lone first image stays in the body, with no banner`,
        (await card.locator(":scope > .card-cover").count()) === 0
          && (await card.locator(`.prose.body img[src="${src(bareShot)}"]`).count()) === 1 && (await count(card, bareShot)) === 1,
        `${await card.locator(":scope > .card-cover").count()} banners, ${await count(card, bareShot)} images`);
      await openMenu(card);
      check(`${at}: on an item with no picture the menu offers no picture entry`,
        (await entry("Hide picture").count()) === 0 && (await entry("Show picture").count()) === 0,
        await card.locator(".step-menu .menu-list").textContent());
      await closeMenu(card);
      await save(card, "bare-lone");
      await finish(bareLone);

      // A picture that arrives while the user reads a pictureless card waits for the card to open again.
      const barePlain = await putStep(bare, "bare-plain", "The export form now asks which lists to include.");
      card = await open(barePlain);
      check(`${at}: a step on an item with no picture has no banner`,
        (await card.locator(":scope > .card-cover").count()) === 0, "a banner");
      await agent("POST", `/api/item-images/${bareCover.id}/cover`);
      await redraw();
      const arrived = await waitFor(() => page.evaluate((id) => ui.state.items.find((other) => other.id === id).cover_image_id, bare.id),
        (value) => value === bareCover.id, 10e3);
      check(`${at}: the page has the new picture`, arrived === bareCover.id, arrived);
      check(`${at}: a new picture leaves the open pictureless card as it is`,
        (await card.locator(":scope > .card-cover").count()) === 0 && (await count(card, bareCover)) === 0,
        `${await count(card, bareCover)} times`);
      // Another card in Next up, then this item again without a reload, opens its card afresh, with the new picture.
      await page.evaluate((id) => selectItem(id), item.id);
      await page.locator(`#next > .item-card[data-item="${item.id}"]`).waitFor();
      await page.evaluate((id) => selectItem(id), bare.id);
      card = page.locator(`#next > .next-card[data-step="${barePlain}"]`);
      await card.waitFor();
      check(`${at}: the new picture shows when the card opens again after another card`,
        (await banner(card).count()) === 1 && (await banner(card).getAttribute("src")) === src(bareCover),
        `${await banner(card).count()} banners`);
      card = await open(barePlain);
      check(`${at}: the new picture shows when the card opens again`,
        (await banner(card).getAttribute("src")) === src(bareCover), await banner(card).getAttribute("src"));
      await finish(barePlain);

      // After a reload the first answer from the server opens the card afresh, also when it leaves the card in place;
      // a picture a later poll brings then waits for the card to open again.
      const latePlain = await putStep(late, "late-plain", "The export form now asks which lists to include.");
      // The last check left the other item picked, so this item is picked by hand.
      await page.goto(`${info.origin}/`, { timeout: 60e3 });
      await page.waitForFunction((id) => typeof ui !== "undefined" && ui.state?.items.some((other) => other.id === id), late.id, { timeout: 60e3 });
      await page.evaluate((id) => selectItem(id), late.id);
      card = page.locator(`#next > .next-card[data-step="${latePlain}"]`);
      await card.waitFor({ timeout: 60e3 });
      const afterLive = await page.evaluate(async () => {
        while (ui.refreshing) await new Promise((resolve) => setTimeout(resolve, 50));
        // The page as just after a reload: no card seen yet, drawn from the copy kept from the last visit.
        ui.coverSeen = null;
        ui.pendingRender = true;
        await refresh(structuredClone(ui.state));
        const kept = { ...ui.coverSeen };
        // The first live poll comes while the user selects words on the card, so it leaves the card in place.
        getSelection().selectAllChildren(document.querySelector("#next > .next-card .prose.body"));
        await refresh();
        return { kept, live: { ...ui.coverSeen } };
      });
      check(`${at}: the first live poll after the kept copy clears its mark, also when it leaves the card in place`,
        afterLive.kept.saved === true && afterLive.live.saved === false, JSON.stringify(afterLive));
      await agent("POST", `/api/item-images/${lateCover.id}/cover`);
      await page.evaluate(() => { getSelection().removeAllRanges(); ui.pendingRender = true; return refresh(); });
      const lateArrived = await waitFor(() => page.evaluate((id) => ui.state.items.find((other) => other.id === id).cover_image_id, late.id),
        (value) => value === lateCover.id, 10e3);
      check(`${at}: a picture a later poll brings leaves the card the user reads as it is`,
        lateArrived === lateCover.id && (await card.locator(":scope > .card-cover").count()) === 0,
        `${lateArrived}, ${await card.locator(":scope > .card-cover").count()} banners`);
      await finish(latePlain);

      // A snoozed step's card and a handed step's card show the item's picture as the banner too.
      const snoozed = await putStep(item, "snoozed", "The export form now asks which lists to include.");
      await snooze(snoozed);
      await redraw();
      await page.waitForFunction((id) => ui.state.snoozed.some((step) => step.id === id), snoozed);
      await page.evaluate((id) => selectItem(id), item.id);
      card = page.locator(`#next > .next-card[data-step="${snoozed}"]`);
      await card.waitFor();
      check(`${at}: a snoozed step's card shows the item's picture as the banner`,
        (await banner(card).count()) === 1 && (await banner(card).getAttribute("src")) === src(cover), `${await banner(card).count()} banners`);
      await save(card, "snoozed");
      await finish(snoozed);
      const handed = await putStep(item, "handed", "The export form now asks which lists to include.");
      await user("POST", `/api/steps/${handed}/hand-off`, { text: "Go ahead with the form.", session_id: SESSION_B });
      await redraw();
      await page.waitForFunction((id) => ui.state.with_agents.some((step) => step.id === id), handed);
      await page.evaluate((id) => selectItem(id), item.id);
      card = page.locator(`#next > .working-card[data-step="${handed}"]`);
      await card.waitFor();
      check(`${at}: a handed step's card shows the item's picture as the banner`,
        (await banner(card).count()) === 1 && (await banner(card).getAttribute("src")) === src(cover), `${await banner(card).count()} banners`);
      await save(card, "handed");
      await finish(handed);

      check(`${at}: no page errors`, errors.length === 0, errors.join(" | "));
      await context.close();
    }
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failedChecks = results.filter((result) => !result.ok);
  console.error(failedChecks.length ? `${failedChecks.length} of ${results.length} checks failed` : `all ${results.length} checks passed`);
  process.exitCode = failedChecks.length ? 1 : 0;
}

async function openMenu(card) {
  const menu = card.locator(".step-menu").first();
  if (!(await menu.evaluate((el) => el.open))) await menu.locator(":scope > summary").click();
}

async function closeMenu(card) {
  const menu = card.locator(".step-menu").first();
  if (await menu.evaluate((el) => el.open)) await card.page().keyboard.press("Escape");
}

// The value `read` gives once `ok` holds it, or its last value after `ms` (5 s unless given).
async function waitFor(read, ok, ms) {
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

// A PNG of a blue-to-green gradient.
function png(width, height) {
  const rows = [];
  for (let y = 0; y < height; y += 1) {
    const row = Buffer.alloc(1 + width * 3);
    for (let x = 0; x < width; x += 1) row.set([40, Math.round((x / width) * 200), 220], 1 + x * 3);
    rows.push(row);
  }
  const chunk = (type, data) => {
    const length = Buffer.alloc(4);
    length.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type), data]);
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(zlib.crc32(body));
    return Buffer.concat([length, body, crc]);
  };
  const header = Buffer.alloc(13);
  header.writeUInt32BE(width, 0);
  header.writeUInt32BE(height, 4);
  header.set([8, 2, 0, 0, 0], 8);
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk("IHDR", header),
    chunk("IDAT", zlib.deflateSync(Buffer.concat(rows))), chunk("IEND", Buffer.alloc(0))]);
}

// The harness's cookie file, once it is written and the server answers.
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
