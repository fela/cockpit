// Claude's callback is a one-use code: every way of giving it (typed and sent, pasted, the Paste key, the clipboard on
// the way back to the page) sends it once, a refusal shows on the card with the paste kept, and Cockpit's error or
// HTTP status shows even when the response body is empty. A finished sign-in names its account until its card is closed.
// Uses the hub fixture (serve_hub.py) and fake login; no provider receives a real sign-in.
"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const ROOT = path.resolve(__dirname, "..", "..");
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function main() {
  const work = workFolder("cockpit-hub-callback-");
  fs.writeFileSync(path.join(work, "hub.json"), JSON.stringify({ credentials: [] }));
  const server = spawn(path.join(ROOT, ".venv/bin/python"), [path.join(__dirname, "serve_hub.py"), work],
    { stdio: ["ignore", "inherit", "inherit"] });
  let browser;
  try {
    const cookie = path.join(work, "cookie.json");
    for (const end = Date.now() + 180e3; ; await pause(200)) {
      assert.equal(server.exitCode, null, "fixture exited before starting");
      if (fs.existsSync(cookie)) {
        const info = JSON.parse(fs.readFileSync(cookie, "utf8"));
        if (await fetch(`${info.origin}/healthz`).then((response) => response.ok, () => false)) break;
      }
      assert.ok(Date.now() < end, "fixture did not start");
    }
    const info = JSON.parse(fs.readFileSync(cookie, "utf8"));
    browser = await chromium.launch({ executablePath: process.env.BROWSER_EXECUTABLE || undefined });
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: info.origin });
    await context.route("https://claude.ai/**", (route) => route.fulfill({ body: "Fake approval page" }));
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${info.origin}/usage`);
    const start = async () => {
      await page.click(".hub-add > summary");
      await page.click(".hub-add button:has-text('Claude account')");
      await page.locator(".hub-address").waitFor();
      await page.bringToFront();
    };
    await start();
    const field = page.locator(".hub-address");
    const key = page.locator(".hub-address-key");
    const refusal = page.locator(".hub-sign-in .hub-refused");

    let sends = 0;
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/api/hub/claude/callback") sends += 1;
    });
    // Each way of giving the address sends it exactly once.
    const once = async (give) => {
      const before = sends;
      await give();
      for (const end = Date.now() + 10e3; sends === before; await pause(50)) assert.ok(Date.now() < end, "the address was not sent");
      await page.waitForFunction(() => !hubUi.sending && !hubUi.busy);
      await pause(600);
      assert.equal(sends, before + 1, "one-use callback was sent more than once");
    };
    const submit = (address) => once(async () => {
      await field.fill(address);
      assert.equal(await key.innerText(), "Send");
      await key.click();
    });
    const paste = (selector, text) => page.evaluate(([where, pasted]) => {
      const data = new DataTransfer();
      data.setData("text/plain", pasted);
      document.querySelector(where).dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
    }, [selector, text]);
    const copy = (text) => page.evaluate((copied) => navigator.clipboard.writeText(copied), text);
    const banner = () => page.locator("#hub-banner").innerText();

    assert.equal(await key.innerText(), "Paste");
    assert.match(await page.locator(".hub-sign-in .hub-ends").innerText(), /^Ends at \d\d:\d\d$/);

    // A real refusal from Cockpit shows on the card with its useful explanation, and keeps the paste.
    const wrong = "http://localhost:54545/callback?code=fake-code&state=wrong-state";
    await submit(wrong);
    assert.match(await refusal.innerText(), /^That address belongs to another sign-in/);
    assert.equal(await field.inputValue(), wrong);
    assert.equal(await banner(), "");
    console.log("PASS: real callback refusal shows Cockpit's explanation on the card and preserves the paste");

    const address = "http://localhost:54545/callback?code=fake-code&state=state-0123456789abcdefghij";
    for (const status of [502, 500, 200]) {
      const handler = (route) => route.fulfill({ status, contentType: "text/plain", body: "" });
      await page.route("**/api/hub/claude/callback", handler);
      await submit(address);
      assert.match(await refusal.innerText(), new RegExp(`Cockpit answered ${status}`));
      assert.doesNotMatch(await refusal.innerText(), /Unexpected end|SyntaxError/);
      assert.equal(await field.inputValue(), address);
      if (status === 502) {
        for (const width of [1280, 390]) {
          await page.setViewportSize({ width, height: 900 });
          await page.screenshot({ path: path.join(work, `callback-error-${width}.png`) });
        }
      }
      await page.unroute("**/api/hub/claude/callback", handler);
      console.log(`PASS: empty ${status} reports status, preserves paste and sends once`);
    }

    // A pasted address sends itself, in the field and anywhere else on the page; no other paste is sent.
    const down = (route) => route.fulfill({ status: 502, contentType: "text/plain", body: "" });
    await page.route("**/api/hub/claude/callback", down);
    await field.fill("");
    await once(() => paste(".hub-address", address));
    assert.equal(await field.inputValue(), address);
    await field.fill("");
    await once(() => paste("body", address));
    assert.equal(await field.inputValue(), address);
    await field.fill("");
    const before = sends;
    await paste("body", "not an address");
    await paste(".hub-address", "not an address");
    // The address of another sign-in holds a code that is not this one's: only the user's Send sends it.
    await paste("body", wrong);
    await paste(".hub-address", wrong);
    await pause(400);
    assert.equal(sends, before, "a paste that is no address of this sign-in was sent");
    await page.unroute("**/api/hub/claude/callback", down);
    console.log("PASS: a pasted address of this sign-in sends itself once, in the field and beside it; no other paste is sent");

    // The key pastes from the clipboard: it says so when the clipboard holds something else, and sends an address.
    await copy("something else");
    await key.click();
    await refusal.waitFor();
    assert.match(await refusal.innerText(), /^The clipboard holds no address from Claude/);
    await copy(wrong);
    await key.click();
    await page.waitForFunction(() => /another sign-in/.test(hubUi.refusal));
    assert.match(await refusal.innerText(), /^The clipboard holds the address of another sign-in/);
    assert.equal(sends, before);
    await copy(address);
    await once(() => key.click());
    await page.waitForFunction(() => !document.querySelector(".hub-address"));
    const done = page.locator(".hub-signed-in");
    await done.waitFor();
    assert.match(await done.innerText(), /^Claude account is signed in$/);
    assert.equal(await banner(), "");
    assert.equal(await page.evaluate(() => hubUi.address), "");
    await done.locator("button[aria-label=Close]").click();
    await page.waitForFunction(() => !document.querySelector(".hub-sign-in"));
    console.log("PASS: the Paste key sends the copied address; the sign-in's card says so until it is closed");

    // Back on the page with this sign-in's address copied, a browser that lets Cockpit read the clipboard needs no paste.
    await copy("nothing yet");
    await start();
    await copy(address.replace("state-0123456789abcdefghij", "another-state"));
    const untaken = sends;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await pause(400);
    assert.equal(sends, untaken, "an address of another sign-in was taken from the clipboard");
    assert.ok(await field.evaluate((el) => el === document.activeElement), "the field has no focus back on the page");
    await copy(address);
    await page.route("**/api/hub/claude/callback", down);
    await once(() => page.evaluate(() => window.dispatchEvent(new Event("focus"))));
    const retaken = sends;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await pause(400);
    assert.equal(sends, retaken, "an address the page sent before was taken from the clipboard again");
    await submit(`${address}&typed=1`);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await pause(400);
    assert.equal(sends, retaken + 1, "an address sent before another one was taken from the clipboard again");
    await page.unroute("**/api/hub/claude/callback", down);
    await once(() => key.click());
    await done.waitFor();
    assert.deepEqual(errors, []);
    console.log("PASS: the copied address of this sign-in is taken on the way back to the page, without page errors");
  } finally {
    await browser?.close();
    server.kill();
  }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
