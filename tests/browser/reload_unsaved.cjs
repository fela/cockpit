// Reload greys while leaving would lose something (SPEC UI-13). Checks, on the main page at 1280 px light and 390 px
// dark, that a newer Cockpit's gold Reload turns grey and still, with a hover text saying to wait, while words sit in a
// notice's Add more box, and turns gold again once the box is empty. On the spec page, whose Reload comes from
// page-update.js, it checks the same with a check of its own on the page's list. Saves screenshots in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database, fake sessions; README.md says what
// it needs) and drives a headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/reload_unsaved.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

const PLAYWRIGHT = process.env.PLAYWRIGHT_MODULE || "playwright";
const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;

const { chromium } = require(PLAYWRIGHT);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const WAITING = "Still saving; a reload now would lose it, so wait until this turns gold";

// The key's look: whether it carries the grey mark, its animation, background and hover text.
const look = (page, selector) => page.locator(selector).evaluate((key) => ({
  unsaved: key.classList.contains("unsaved"),
  animation: getComputedStyle(key).animationName,
  background: getComputedStyle(key).backgroundColor,
  // The page moves a title into data-tip, where its tooltip reads it.
  title: key.dataset.tip || key.title,
}));

async function main() {
  const work = workFolder("cockpit-reload-unsaved-");
  const server = spawn(path.join(__dirname, "..", "..", ".venv", "bin", "python"), [path.join(__dirname, "serve_preview.py"), work],
    { stdio: ["ignore", "inherit", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${JSON.stringify(detail)}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const [width, scheme] of [[1280, "light"], [390, "dark"]]) {
      const context = await browser.newContext({ viewport: { width, height: 800 }, colorScheme: scheme, reducedMotion: "no-preference" });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      await page.addLocatorHandler(page.locator("dialog#idle[open]"), (dialog) => dialog.locator("button", { hasText: "Return" }).click()
        .catch((error) => { if (!/has been closed/.test(error.message)) throw error; }));
      page.setDefaultTimeout(15000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      await page.locator(".layout > .primary").waitFor();
      await page.waitForFunction(() => typeof ui !== "undefined" && ui.version !== null && ui.state);
      // The page stands in for one sent by an older Cockpit.
      await page.evaluate(() => { ui.version = "an older build"; renderStatus(); });
      // A phone opens on the item screen, whose bar holds .phone-reload.
      const key = width <= 1000 ? ".phone-reload" : "#reload";
      await page.locator(key).waitFor({ state: "visible" });
      const gold = await look(page, key);
      check(`${width}: Reload shows gold and breathing`, !gold.unsaved && gold.animation === "reload-breathe", gold);
      check(`${width}: the main page's guards are on the list`,
        await page.evaluate(() => window.leaveLoses.length >= 3), await page.evaluate(() => window.leaveLoses.length));

      // Words in a notice's Add more box, which has no stored draft, are what a reload would lose.
      await page.evaluate(() => {
        const toast = document.getElementById("toast");
        toast.hidden = false;
        const form = document.createElement("form");
        form.className = "toast-follow";
        form.append(Object.assign(document.createElement("textarea"), { value: "One more thing" }));
        toast.append(form);
      });
      await sleep(1300);
      const grey = await look(page, key);
      check(`${width}: Reload turns grey and still while words would be lost`,
        grey.unsaved && grey.animation === "none" && grey.background !== gold.background && grey.title === WAITING, grey);
      check(`${width}: the phone bar's Reload greys with it`,
        await page.locator(".phone-reload").evaluate((el) => el.classList.contains("unsaved")), "not grey");
      await page.screenshot({ path: path.join(work, `reload-grey-${width}.png`), clip: { x: 0, y: 0, width, height: 120 } });

      await page.evaluate(() => { document.querySelector("#toast .toast-follow textarea").value = ""; });
      await sleep(1300);
      const back = await look(page, key);
      check(`${width}: Reload turns gold again once nothing would be lost`,
        !back.unsaved && back.animation === "reload-breathe" && back.title !== WAITING, back);
      await page.evaluate(() => { document.querySelector("#toast .toast-follow").remove(); document.getElementById("toast").hidden = true; });
      await page.screenshot({ path: path.join(work, `reload-gold-${width}.png`), clip: { x: 0, y: 0, width, height: 120 } });
      // A sandboxed report open in the center, which the page cannot read, leaves the key gold and raises no error.
      await page.evaluate(() => {
        const report = Object.assign(document.createElement("iframe"), { className: "center-page", srcdoc: "<p>report</p>" });
        report.setAttribute("sandbox", "");
        report.style.display = "none";
        document.body.append(report);
      });
      await sleep(1300);
      check(`${width}: a sandboxed center frame leaves Reload gold`, !(await look(page, key)).unsaved, await look(page, key));
      // A page of Cockpit's own open in the center, such as Spec, keeps its own list; an edit still saving there greys
      // the key too.
      await page.evaluate(() => {
        document.querySelector("iframe.center-page").remove();
        const frame = Object.assign(document.createElement("iframe"), { className: "center-page", srcdoc: "<p>center</p>" });
        frame.style.display = "none";
        document.body.append(frame);
        return new Promise((resolve) => frame.addEventListener("load", () => { frame.contentWindow.leaveLoses = [() => true]; resolve(); }));
      });
      await sleep(1300);
      check(`${width}: Reload greys while the center page is saving`, (await look(page, key)).unsaved, await look(page, key));
      await page.evaluate(() => { for (const frame of document.querySelectorAll("iframe.center-page")) frame.remove(); });
      await sleep(1300);
      check(`${width}: and turns gold once it is through`, !(await look(page, key)).unsaved, await look(page, key));
      check(`${width}: no page errors`, errors.length === 0, errors);
      await context.close();
    }

    // The other pages' Reload (page-update.js).
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.route("**/api/version", (route) => route.fulfill({ json: { version: "another build" } }));
    await page.goto(`${info.origin}/spec`);
    await page.locator("#reload").waitFor({ state: "visible" });
    await page.evaluate(() => { window.holdWriting = true; window.leaveLoses.push(() => window.holdWriting); });
    await sleep(1300);
    const grey = await look(page, "#reload");
    check("spec page: Reload greys while a check holds", grey.unsaved && grey.title === WAITING, grey);
    await page.evaluate(() => { window.holdWriting = false; });
    await sleep(1300);
    const back = await look(page, "#reload");
    check("spec page: Reload turns gold again", !back.unsaved && back.title !== WAITING, back);
    check("spec page: no page errors", errors.length === 0, errors);
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length}/${results.length} passed; screenshots in ${work}`);
  if (failed.length) process.exitCode = 1;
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
