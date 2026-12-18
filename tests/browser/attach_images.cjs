// Images and other files sent with any message (SPEC MSG-18). Puts its own item, whose step asks for the harness's working fake session,
// into the user's queue, then checks, on the card of the item picked in the list at the left, at desktop width in the
// light scheme (the queued step) and at phone width in the dark one (the step the first width's Send handed to the
// session):
// - the menu of the arrow beside Send shows Attach files;
// - two images picked through it wait above the box as thumbnails, and Remove takes one away;
// - Send uploads the one left to the item and the message carries its id, so the session is told about it;
// - the box is empty of images after Send;
// - on the step's card, the hand-off's Undo in Busy puts the image back above the box, and sending again carries it
//   without a copy;
// - on another item's last step, Task done + send carries a staged image with the last message, and the close's Undo
//   in Finished this week puts it back;
// - on a third item's step, a zip picked with an image waits above the box as a tile with its name and size beside the
//   image's thumbnail; Send uploads it to the item as a file and the hand-off carries its id; Take back puts the tile
//   back, and sending again carries the same file; a file whose name is over 200 characters is refused as it is
//   picked, with a notice, at desktop and phone width;
// - on a fourth item's last step, Task done with a file staged and no words keeps the task and the file, with a
//   notice, at desktop and phone width;
// - on a fifth item's step, a closing answer pressed with words typed and a file staged keeps the task, the words and
//   the file, with a notice, at desktop and phone width;
// - no sideways scroll and no page errors.
// Saves screenshots of the open menu and of the box with its images, per width, of the box with the zip, and of the
// three notices at each width, in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and drives a
// headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/attach_images.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

// Browser dependencies can be selected through the environment (README.md).
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
// serve_slow.py's working session, and the harness's agent token (tests/conftest.py).
const SESSION_B = "22222222-2222-4222-8222-222222222222";
const AGENT = { authorization: `Bearer ${"t".repeat(40)}`, "x-cockpit-as": "attach-images-test", "content-type": "application/json" };

const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The notice the page shows, once it reads `words`, shot with the page under it at 1440 and at 390 px wide; `show`
// makes it show again at each width.
async function noticeShots(page, work, name, words, show) {
  const said = [];
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await show();
    const text = page.locator("#toast:not([hidden]) .toast-text");
    await text.filter({ hasText: words }).waitFor({ timeout: 5000 }).catch(() => {});
    said.push(await text.innerText().catch(() => ""));
    await page.screenshot({ path: path.join(work, `${name}-${width}.png`) });
  }
  await page.setViewportSize({ width: 1280, height: 1000 });
  return said;
}

async function main() {
  const work = workFolder("cockpit-attach-images-");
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
    const cookie = `${info.name}=${info.value}`;
    const getState = () => fetch(`${info.origin}/api/state`, { headers: { cookie } }).then((response) => response.json());
    const call = async (method, url, headers, body) => {
      const response = await fetch(info.origin + url, { method, headers, body: JSON.stringify(body) });
      if (!response.ok) throw new Error(`${method} ${url}: HTTP ${response.status}: ${await response.text()}`);
      return response.json();
    };
    // The fixture database's open steps are snoozed, so this run's step takes Next up.
    const user = { cookie, origin: info.origin, "content-type": "application/json" };
    const initial = await getState();
    await Promise.all([...initial.queue, ...initial.ready_next, ...initial.snoozed].map((one) => call("POST", `/api/steps/${one.id}/snooze`, user, { until: "2099-01-01T08:00:00Z" })));
    const itemKey = `note:attach-images-${Date.now()}`;
    await call("PUT", "/api/items", AGENT, { key: itemKey, title: "Tasks export layout", sessions: [SESSION_B] });
    const { step: own } = await call("POST", "/api/steps", AGENT,
      { item_key: itemKey, need: "decide:layout", ask: "Which export layout should Tasks ship?", score: 100, session_id: SESSION_B });

    browser = await chromium.launch({ executablePath: CHROMIUM });
    // Two small pictures to attach, drawn by the browser.
    const painter = await browser.newPage({ viewport: { width: 240, height: 160 } });
    const picture = async (colour, words) => {
      await painter.setContent(`<body style="margin:0;background:${colour};font:28px sans-serif;color:#fff;display:grid;place-items:center;height:160px">${words}</body>`);
      return painter.screenshot();
    };
    const files = [
      { name: "layout-a.png", mimeType: "image/png", buffer: await picture("#2d6a9f", "Layout A") },
      { name: "layout-b.png", mimeType: "image/png", buffer: await picture("#9f4a2d", "Layout B") },
    ];
    await painter.close();

    for (const [width, scheme] of [[1280, "light"], [390, "dark"]]) {
      const state = await getState();
      const queued = state.queue.some((one) => one.id === own.id);
      if (!queued && !state.with_agents.some((one) => one.id === own.id)) throw new Error(`step ${own.id} is neither queued nor handed`);
      const itemId = own.item_id;

      const context = await browser.newContext({ viewport: { width, height: 1000 }, colorScheme: scheme });
      await context.setExtraHTTPHeaders({ cookie });
      const page = await context.newPage();
      page.setDefaultTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), itemId);
      // The queued step's card, or the handed step's card, which ends in what the agent is doing.
      const row = page.locator(`#next .next-card[data-step="${own.id}"]`).first();
      await row.waitFor();
      const key = `msg:step:${own.id}`;
      const composer = row.locator(".composer").first();
      const words = `Like this one (${width})`;
      await row.locator(`textarea[data-key="${key}"]`).fill(words);
      await composer.locator("summary.send-more").click({ noWaitAfter: true });
      const attach = composer.locator("button.attach-way");
      check(`${width}: Attach files shows in Send's menu`, await attach.isVisible() && (await attach.innerText()).includes("Attach files"),
        `${await attach.count()} found`);
      // The menu opens above the box, so the shot takes the page around both.
      const menuShot = async () => {
        const boxes = [await composer.boundingBox(), await composer.locator("details:has(> summary.send-more) .menu-list").boundingBox()];
        const x = Math.max(0, Math.min(...boxes.map((one) => one.x)) - 8);
        const y = Math.max(0, Math.min(...boxes.map((one) => one.y)) - 8);
        const right = Math.max(...boxes.map((one) => one.x + one.width)) + 8;
        const bottom = Math.max(...boxes.map((one) => one.y + one.height)) + 8;
        await page.screenshot({ path: path.join(work, `menu-${width}-${scheme}.png`), clip: { x, y, width: right - x, height: bottom - y } });
      };
      await menuShot().catch(menuShot).catch((error) => console.error(`  (no menu screenshot at ${width}: ${error.message.split("\n")[0]})`));
      await composer.locator("summary.send-more").click({ noWaitAfter: true });

      await composer.locator('input[type="file"]').setInputFiles(files);
      const strip = composer.locator(".composer-images");
      await strip.locator(".thumb img").nth(1).waitFor();
      check(`${width}: the picked images wait above the box`, await strip.isVisible() && await strip.locator(".thumb").count() === 2,
        `${await strip.locator(".thumb").count()} thumbnails`);
      // Staging redraws Next up once or twice, which can replace the box while it is shot; retry a replaced box.
      for (let tries = 0; ; tries += 1) {
        try { await composer.screenshot({ path: path.join(work, `staged-${width}-${scheme}.png`), timeout: 5000 }); break; } catch (error) { if (tries >= 3) throw error; }
      }
      await strip.locator(".thumb-remove").nth(1).click();
      check(`${width}: Remove takes an image away`, await strip.locator(".thumb").count() === 1, `${await strip.locator(".thumb").count()} left`);

      const imagesOf = async () => (await getState()).items.find((one) => one.id === itemId).images;
      const before = new Set((await imagesOf()).map((one) => one.id));
      // A queued step's Send hands the step off; a handed step's sends a message. Both answer with the message.
      const answered = page.waitForResponse((response) => response.request().method() === "POST"
        && (/\/api\/messages$/.test(response.url()) || /\/api\/steps\/\d+\/hand-off$/.test(response.url())));
      await composer.locator("button.send").first().click();
      const response = await answered;
      const sent = response.ok() ? await call("GET", `/api/messages/${(await response.json()).id}`, user) : null;
      const added = (await imagesOf()).filter((one) => !before.has(one.id));
      check(`${width}: Send puts the image on the task`, added.length === 1, JSON.stringify(added));
      check(`${width}: the message carries the image`, Boolean(sent) && JSON.stringify(sent.images) === JSON.stringify(added.map((one) => one.id)),
        JSON.stringify(sent && { id: sent.id, images: sent.images }));
      check(`${width}: the box is empty of images after Send`, await strip.locator(".thumb").count() === 0 && await strip.isHidden(),
        `${await strip.locator(".thumb").count()} left`);

      if (queued) {
        // The hand-off's Undo in Busy, at its heading or as the step's row, puts the image back above the box; sending
        // again carries the same image.
        const taken = page.waitForResponse((one) => one.request().method() === "POST" && /\/api\/steps\/\d+\/return$/.test(one.url()));
        await page.locator('#sidebar button[aria-label^="Take back your message"]').first().click();
        await taken;
        const back = page.locator(`[data-staged="${key}"] .thumb img`).first();
        await back.waitFor();
        check(`${width}: Take back puts the image back above the box`, await page.locator(`[data-staged="${key}"] .thumb`).count() === 1,
          `${await page.locator(`[data-staged="${key}"] .thumb`).count()} thumbnails`);
        const again = page.waitForResponse((one) => one.request().method() === "POST" && /\/api\/steps\/\d+\/hand-off$/.test(one.url()));
        await page.locator(`.composer:has(textarea[data-key="${key}"]) button.send`).first().click();
        const resent = await call("GET", `/api/messages/${(await (await again).json()).id}`, user);
        const after = (await imagesOf()).filter((one) => !before.has(one.id));
        check(`${width}: sending again carries the same image, not a copy`,
          after.length === 1 && JSON.stringify(resent.images) === JSON.stringify(added.map((one) => one.id)),
          JSON.stringify({ added: after.map((one) => one.id), images: resent.images }));
      }

      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
      check(`${width}: no sideways scroll`, overflow <= 0, `${overflow} px`);
      check(`${width}: no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }

    // Task done + send on an item's last step: the staged image goes with the last message, and Undo puts it back.
    {
      const doneKey = `note:attach-images-done-${Date.now()}`;
      await call("PUT", "/api/items", AGENT, { key: doneKey, title: "Tasks export wording", sessions: [SESSION_B] });
      const { step: last } = await call("POST", "/api/steps", AGENT,
        { item_key: doneKey, need: "decide:wording", ask: "Is the export wording right?", score: 100, session_id: SESSION_B });
      const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
      await context.setExtraHTTPHeaders({ cookie });
      const page = await context.newPage();
      page.setDefaultTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), last.item_id);
      const row = page.locator(`#next .next-card[data-step="${last.id}"]`).first();
      await row.waitFor();
      const key = `msg:step:${last.id}`;
      const composer = row.locator(".composer").first();
      await row.locator(`textarea[data-key="${key}"]`).fill("Ship it with this wording");
      await composer.locator('input[type="file"]').setInputFiles([files[0]]);
      await page.locator(`[data-staged="${key}"] .thumb img`).first().waitFor();
      const finishing = page.waitForRequest((request) => request.method() === "POST" && /\/api\/items\/\d+\/finish$/.test(request.url()));
      const finished = page.waitForResponse((response) => response.request().method() === "POST" && /\/api\/items\/\d+\/finish$/.test(response.url()));
      await row.locator(".task-done").click();
      const body = JSON.parse((await finishing).postData());
      const response = await finished;
      const message = response.ok() ? (await response.json()).message : null;
      check("Task done + send carries the staged image with the last message", body.images.length === 1
        && JSON.stringify(message && message.images) === JSON.stringify(body.images),
        JSON.stringify({ status: response.status(), sent: body.images, message: message && { id: message.id, images: message.images } }));
      const undone = page.waitForResponse((one) => one.request().method() === "POST" && /\/api\/items\/\d+\/reopen$/.test(one.url()));
      // The close's Undo sits in Finished this week, at its heading or as the task's row.
      await page.locator('#sidebar button[aria-label^="Undo closing"]').first().click();
      await undone;
      const back = page.locator(`[data-staged="${key}"] .thumb`);
      await back.first().waitFor();
      check("Undo of Task done puts the image back above the box", await back.count() === 1, `${await back.count()} thumbnails`);
      check("Task done: no page errors", errors.length === 0, errors.join("; "));
      await context.close();
    }

    // A file of any kind: a zip waits as a tile beside an image's thumbnail and goes up as a file with the hand-off.
    {
      const zipKey = `note:attach-files-${Date.now()}`;
      await call("PUT", "/api/items", AGENT, { key: zipKey, title: "Build logs", sessions: [SESSION_B] });
      const { step: asked } = await call("POST", "/api/steps", AGENT,
        { item_key: zipKey, need: "decide:data", ask: "Can you send the build logs?", score: 100, session_id: SESSION_B });
      const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
      await context.setExtraHTTPHeaders({ cookie });
      const page = await context.newPage();
      page.setDefaultTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), asked.item_id);
      const row = page.locator(`#next .next-card[data-step="${asked.id}"]`).first();
      await row.waitFor();
      const key = `msg:step:${asked.id}`;
      const composer = row.locator(".composer").first();
      await row.locator(`textarea[data-key="${key}"]`).fill("Here is last night's data");
      const zip = { name: "build-logs.zip", mimeType: "application/zip", buffer: Buffer.alloc(3 * 1024 * 1024, 7) };
      await composer.locator('input[type="file"]').setInputFiles([zip, files[0]]);
      const strip = page.locator(`[data-staged="${key}"]`).first();
      await strip.locator(".thumb img").first().waitFor();
      const chip = strip.locator(".file-chip");
      check("a zip waits above the box as its name and size, beside the image", await chip.count() === 1
        && (await chip.innerText()).replace(/\s+/g, " ").trim() === "build-logs.zip 3.0 MB" && await strip.locator(".thumb-open img").count() === 1,
        JSON.stringify({ chips: await chip.count(), text: await chip.first().innerText().catch(() => ""), images: await strip.locator(".thumb-open img").count() }));
      for (let tries = 0; ; tries += 1) {
        try { await composer.screenshot({ path: path.join(work, "staged-file.png"), timeout: 5000 }); break; } catch (error) { if (tries >= 3) throw error; }
      }
      const desktop = page.viewportSize();
      await page.setViewportSize({ width: 390, height: 844 });
      for (let tries = 0; ; tries += 1) {
        try { await composer.screenshot({ path: path.join(work, "staged-file-390.png"), timeout: 5000 }); break; } catch (error) { if (tries >= 3) throw error; }
      }
      await page.setViewportSize(desktop);
      await strip.locator(".thumb-remove").nth(1).click();
      check("Remove takes the image away and leaves the zip", await strip.locator(".thumb").count() === 1 && await chip.count() === 1,
        `${await strip.locator(".thumb").count()} left`);
      // store.FILE_NAME_MAX: the server would refuse the name at Send, after the files before it went up.
      const longName = { name: `${"quarterly-export-".repeat(12)}final.zip`, mimeType: "application/zip", buffer: Buffer.alloc(1024, 7) };
      const said = await noticeShots(page, work, "notice-long-name", "not added", () => composer.locator('input[type="file"]').setInputFiles([longName]));
      check("a file whose name is over 200 characters is refused as it is picked", said.every((text) =>
        /^File not added, name over 200 characters: quarterly-export-.*final\.zip$/.test(text)) && await chip.count() === 1,
        JSON.stringify({ said, chips: await chip.count() }));
      // store.file_name drops a name's leading dots before it counts, so this 201-character name is 200 to Cockpit.
      await composer.locator('input[type="file"]').setInputFiles([{ name: `.${"d".repeat(200)}`, mimeType: "text/plain", buffer: Buffer.from("x") }]);
      check("a dotfile whose name is 200 characters without its dot is added", await chip.count() === 2, `${await chip.count()} chips`);
      await strip.locator(".thumb-remove").nth(1).click();
      await page.waitForFunction((stagedKey) => document.querySelectorAll(`[data-staged="${stagedKey}"] .file-chip`).length === 1, key);
      // store.file_name keeps nothing of this name and refuses it, so the picker refuses it too.
      await composer.locator('input[type="file"]').setInputFiles([{ name: ".".repeat(201), mimeType: "text/plain", buffer: Buffer.from("x") }]);
      const dots = page.locator("#toast:not([hidden]) .toast-text").filter({ hasText: "only dots" });
      await dots.waitFor({ timeout: 5000 }).catch(() => {});
      check("a name of only dots is refused as it is picked", /^File not added, name of only dots and spaces: \.+$/.test(await dots.innerText().catch(() => ""))
        && await chip.count() === 1, JSON.stringify({ said: await dots.innerText().catch(() => ""), chips: await chip.count() }));
      const handing = () => ({
        request: page.waitForRequest((one) => one.method() === "POST" && /\/api\/steps\/\d+\/hand-off$/.test(one.url())),
        response: page.waitForResponse((one) => one.request().method() === "POST" && /\/api\/steps\/\d+\/hand-off$/.test(one.url())),
      });
      const first = handing();
      await composer.locator("button.send").first().click();
      const body = JSON.parse((await first.request).postData());
      const sent = await call("GET", `/api/messages/${(await (await first.response).json()).id}`, user);
      check("Send uploads the zip as a file and the hand-off carries its id", body.images.length === 0 && body.files.length === 1
        && JSON.stringify(sent.files) === JSON.stringify(body.files), JSON.stringify({ images: body.images, files: body.files, sent: sent.files }));
      const taken = page.waitForResponse((one) => one.request().method() === "POST" && /\/api\/steps\/\d+\/return$/.test(one.url()));
      await page.locator('#sidebar button[aria-label^="Take back your message"]').first().click();
      await taken;
      const back = page.locator(`[data-staged="${key}"] .file-chip`).first();
      await back.waitFor();
      check("Take back puts the zip back above the box", (await back.innerText()).includes("build-logs.zip"), await back.innerText());
      const again = handing();
      await page.locator(`.composer:has(textarea[data-key="${key}"]) button.send`).first().click();
      const resent = JSON.parse((await again.request).postData());
      check("sending again carries the same file, not a copy", (await again.response).ok() && JSON.stringify(resent.files) === JSON.stringify(body.files),
        JSON.stringify({ first: body.files, again: resent.files }));
      // A Take back still on its way when the page reloads: the next page sends it again and applies its answer.
      const returning = /\/api\/steps\/\d+\/return$/;
      // The first page's request is never answered, so only the reloaded page can apply the answer.
      let holding = true;
      await page.route(returning, (route) => { if (!holding) route.continue(); });
      const held = page.waitForRequest((one) => returning.test(one.url()));
      await page.locator('#sidebar button[aria-label^="Take back your message"]').first().click();
      await held;
      holding = false;
      const replayed = page.waitForResponse((one) => returning.test(one.url()));
      await page.reload();
      await replayed;
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), asked.item_id);
      const backAgain = page.locator(`[data-staged="${key}"] .file-chip`).first();
      await backAgain.waitFor({ timeout: 10000 }).catch(() => {});
      check("a Take back answered after a reload puts the zip back above the box",
        (await backAgain.innerText().catch(() => "")).includes("build-logs.zip"), await backAgain.innerText().catch(() => "no file above the box"));
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
        await page.screenshot({ path: path.join(work, `take-back-reload-${width}.png`) });
      }
      check("files: no page errors", errors.length === 0, errors.join("; "));
      await context.close();
    }
    // Task done with a file staged and no words: the file goes only with words, so the task stays open with the file.
    {
      const keepKey = `note:attach-files-done-${Date.now()}`;
      await call("PUT", "/api/items", AGENT, { key: keepKey, title: "Tasks crash report", sessions: [SESSION_B] });
      const { step: last } = await call("POST", "/api/steps", AGENT,
        { item_key: keepKey, need: "decide:data", ask: "Is the crash report ready to file?", score: 100, session_id: SESSION_B });
      const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
      await context.setExtraHTTPHeaders({ cookie });
      const page = await context.newPage();
      page.setDefaultTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      const finishes = [];
      page.on("request", (request) => { if (/\/api\/items\/\d+\/finish$/.test(request.url())) finishes.push(request.url()); });
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), last.item_id);
      const row = page.locator(`#next .next-card[data-step="${last.id}"]`).first();
      await row.waitFor();
      const key = `msg:step:${last.id}`;
      await row.locator(".composer").first().locator('input[type="file"]').setInputFiles([{ name: "crash.log", mimeType: "text/plain", buffer: Buffer.from("trace") }]);
      await page.locator(`[data-staged="${key}"] .file-chip`).first().waitFor();
      const said = await noticeShots(page, work, "notice-task-done", "Not done", () => page.locator(`#next .next-card[data-step="${last.id}"] .task-done`).first().click());
      await sleep(500);
      const state = await getState();
      check("Task done with a file and no words keeps the task, the file and says so", finishes.length === 0
        && said.every((text) => text === "Not done: add words to send the file, or remove it")
        && await page.locator(`[data-staged="${key}"] .file-chip`).count() === 1
        && state.queue.some((one) => one.id === last.id),
        JSON.stringify({ finishes, said, chips: await page.locator(`[data-staged="${key}"] .file-chip`).count() }));
      check("Task done with a file: no page errors", errors.length === 0, errors.join("; "));
      await context.close();
    }
    // A closing answer pressed with words typed and a file staged: the closed card would take both unsent, so the task
    // stays open with them and the notice points to Task done + send.
    {
      const closeKey = `note:attach-files-closer-${Date.now()}`;
      await call("PUT", "/api/items", AGENT, { key: closeKey, title: "Tasks crash log", sessions: [SESSION_B] });
      const { step: last } = await call("POST", "/api/steps", AGENT, { item_key: closeKey, need: "decide:log",
        ask: "Did you file the crash log?", score: 100, session_id: SESSION_B,
        answers: [{ text: "Filed it myself; close", closes: true }, "Not yet"] });
      const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
      await context.setExtraHTTPHeaders({ cookie });
      const page = await context.newPage();
      page.setDefaultTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      const finishes = [];
      page.on("request", (request) => { if (/\/api\/items\/\d+\/finish$/.test(request.url())) finishes.push(request.url()); });
      await page.goto(`${info.origin}/`);
      await page.locator("#sidebar li[data-item]").first().waitFor({ state: "attached" });
      await page.evaluate((id) => showInSidebar(id), last.item_id);
      const row = page.locator(`#next .next-card[data-step="${last.id}"]`).first();
      await row.waitFor();
      const key = `msg:step:${last.id}`;
      await row.locator(`textarea[data-key="${key}"]`).fill("Here is the log");
      await row.locator(".composer").first().locator('input[type="file"]').setInputFiles([{ name: "crash.log", mimeType: "text/plain", buffer: Buffer.from("trace") }]);
      await page.locator(`[data-staged="${key}"] .file-chip`).first().waitFor();
      const said = await noticeShots(page, work, "notice-closing-answer", "Not done",
        () => page.locator(`#next .next-card[data-step="${last.id}"] .answers button.answer.closes:not(.task-done)`).first().click());
      await sleep(500);
      const state = await getState();
      const card = page.locator(`#next .next-card[data-step="${last.id}"]`).first();
      check("a closing answer with words and a file typed keeps the task, both, and says so", finishes.length === 0
        && said.every((text) => text === "Not done: use Task done + send, or clear the box")
        && await card.locator(`textarea[data-key="${key}"]`).inputValue().catch(() => "") === "Here is the log"
        && await page.locator(`[data-staged="${key}"] .file-chip`).count() === 1
        && state.queue.some((one) => one.id === last.id),
        JSON.stringify({ finishes, said, chips: await page.locator(`[data-staged="${key}"] .file-chip`).count() }));
      check("closing answer with words: no page errors", errors.length === 0, errors.join("; "));
      await context.close();
    }
    console.error(`screenshots in ${work}`);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length} of ${results.length} checks passed`);
  if (failed.length) process.exitCode = 1;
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
