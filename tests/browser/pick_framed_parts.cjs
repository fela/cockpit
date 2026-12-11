// Feedback picking reaches the parts of a page framed from another origin, once Cockpit bridges it (SPEC FEEDBACK-7).
// Checks, on the page at / with a test frame from another origin bridged by `Pick.bridge`:
// - the hover mark moves from the frame to the part under the pointer once the framed page lists its parts;
// - a part sticking out of the part around it, as a popup menu does, is found where it sticks out;
// - a page loaded in the frame while picking is asked for its parts without the pointer moving;
// - a click there picks that part, named by the framed page's path and the part's kind, with its words, and its
//   description carries the framed page's own detail;
// - Wider steps out through the parts around it to the frame, then on to the whole page;
// - a malformed answer is logged and leaves the parts as they were;
// - no page errors.
// Saves a screenshot of the pick in the work dir.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database, on 127.0.0.1) and a small page server on
// localhost, which is another origin, and drives a headless Chromium. Prints one line per check and exits 1 when
// one failed.
//
// Usage, from the checkout: node tests/browser/pick_framed_parts.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { workFolder } = require("./work.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const { chromium } = require("./playwright.cjs");

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The framed page: a list with a heading and two lines. Asked by its parent, it answers with each part's box,
// kind, words and detail, as an app's page that Cockpit bridges does. `?bad` answers with a malformed list.
const FRAMED = (parent) => `<!doctype html><meta charset="utf-8"><title>Framed</title>
<style>body { margin: 16px; font: 16px system-ui; } section { padding: 12px; background: #eef; } p { margin: 8px 0; }</style>
<section id="list"><h2>Sample list</h2><p class="line">Buy bread</p><p class="line" style="position:relative">Water the plants<b class="menu" style="position:absolute;left:220px;top:-30px;width:80px;height:24px;background:#fc0">Done</b></p></section>
<script>
const parts = () => {
  const out = [];
  const add = (el, parent) => {
    const r = el.getBoundingClientRect();
    const key = el.id || el.tagName.toLowerCase() + ":" + [...el.parentElement.children].indexOf(el);
    out.push({ key, parent, box: { x: r.x, y: r.y, w: r.width, h: r.height }, kind: el.className || el.tagName.toLowerCase(),
      words: [...el.childNodes].filter((node) => node.nodeType === 3).map((node) => node.data).join("").trim() || el.textContent.trim(), detail: el.tagName.toLowerCase() + " · in the list" });
    for (const child of el.children) add(child, key);
  };
  add(document.getElementById("list"), null);
  return out;
};
addEventListener("message", (event) => {
  if (event.origin !== ${JSON.stringify(parent)} || event.source !== parent || event.data?.cockpitPick !== "parts") return;
  const answer = location.search === "?bad" ? { path: location.pathname, parts: [{ key: "x", parent: "missing" }] }
    : { path: location.pathname, parts: parts() };
  parent.postMessage({ cockpitPick: "parts", ...answer }, ${JSON.stringify(parent)});
});
</script>`;

async function main() {
  const work = workFolder("cockpit-pick-framed-parts-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "inherit", "inherit"] });
  let cockpitOrigin = "";
  const pages = http.createServer((request, response) => {
    response.writeHead(200, { "content-type": "text/html" });
    response.end(FRAMED(cockpitOrigin));
  });
  await new Promise((resolve) => pages.listen(0, "127.0.0.1", resolve));
  const framedOrigin = `http://localhost:${pages.address().port}`;
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    cockpitOrigin = info.origin;
    browser = await chromium.launch({ executablePath: CHROMIUM });
    // The test frame's origin is not among the page's allowed frame origins, which come from installed parts.
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, bypassCSP: true });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    const logged = [];
    page.on("pageerror", (error) => errors.push(error.message));
    page.on("console", (message) => { if (message.type() === "error") logged.push(message.text()); });
    await page.goto(`${info.origin}/`);
    await page.locator("#sidebar .side-row").first().waitFor({ timeout: 30e3 });

    // The frame sits in a fixed box over the page and is bridged with `Pick.bridge`.
    const addFrame = (search) => page.evaluate(({ src, origin }) => {
      document.getElementById("test-holder")?.remove();
      const holder = document.createElement("div");
      holder.id = "test-holder";
      holder.style.cssText = "position:fixed;left:400px;top:120px;width:520px;height:320px;z-index:20;background:#fff";
      const frame = document.createElement("iframe");
      frame.className = "test-page";
      frame.src = src;
      frame.style.cssText = "width:500px;height:300px;margin:10px;border:0";
      holder.append(frame);
      document.body.append(holder);
      Pick.bridge(frame, origin);
      return new Promise((resolve) => frame.addEventListener("load", resolve, { once: true }));
    }, { src: `${framedOrigin}/sample${search}`, origin: framedOrigin });
    await addFrame("");
    const frame = page.frameLocator("iframe.test-page");
    const line = frame.locator("p.line").nth(1);
    await line.waitFor();
    const spot = await line.boundingBox();
    const x = spot.x + 20;
    const y = spot.y + spot.height / 2;

    await page.mouse.move(x, y + 400);
    await page.evaluate(() => startPicking("feedback"));
    await page.mouse.move(x, y, { steps: 4 });
    await sleep(400);
    const hover = await page.evaluate(() => {
      const el = document.querySelector(".pick-hover");
      return el && { standIn: el.classList.contains("pick-standin"), words: el.dataset.words };
    });
    check("the hover mark moves from the frame to the part under the pointer", hover?.standIn && hover.words === "Water the plants",
      JSON.stringify(hover));

    const menu = await frame.locator("b.menu").boundingBox();
    await page.mouse.move(menu.x + menu.width / 2, menu.y + 4, { steps: 2 });
    await sleep(200);
    const out = await page.evaluate(() => document.querySelector(".pick-hover")?.dataset.words);
    check("a part sticking out of the part around it is found where it sticks out", out === "Done", out);
    await page.evaluate(() => new Promise((resolve) => {
      const reloaded = document.querySelector("iframe.test-page");
      reloaded.addEventListener("load", resolve, { once: true });
      reloaded.src = reloaded.src;
    }));
    await sleep(300);
    const redrawn = await page.evaluate(() => document.querySelectorAll(".pick-standin").length);
    check("a page loaded in the frame while picking is asked for its parts at once", redrawn > 0, redrawn);
    await page.mouse.move(x, y, { steps: 2 });
    await page.mouse.click(x, y);
    await sleep(300);
    const picked = await page.evaluate(() => ui.pick && { target: ui.pick.target, quote: ui.pick.quote, detail: Pick.describe(ui.pick.el),
      box: !document.getElementById("pick-box").hidden });
    check("a click picks the part, named by the framed page's path and the part's kind, with its words",
      picked?.target === "page:/sample/test-holder/line" && picked.quote === "Water the plants" && picked.box, JSON.stringify(picked));
    check("its description carries the framed page's detail and names the frame",
      picked?.detail.startsWith("p · in the list · in the framed page /sample · ") && picked.detail.includes("framed by iframe.test-page"),
      picked?.detail);
    await page.screenshot({ path: path.join(work, "pick-in-framed-page.png") });

    const way = await page.evaluate(() => {
      const steps = [];
      let part = ui.pick.el;
      for (let i = 0; i < 30 && part !== document.body; i++) {
        part = Pick.wider(part, PICKABLE, FEEDBACK_CONTROLS);
        steps.push(part === document.body ? "body" : part.classList.contains("pick-standin") ? `part:${part.dataset.framedKey}` : part.localName);
      }
      return steps;
    });
    check("Wider steps out through the part around it to the frame, then on to the whole page",
      way[0] === "part:list" && way[1] === "iframe" && way.at(-1) === "body", JSON.stringify(way));
    await page.keyboard.press("Escape");
    await page.evaluate(() => { if (ui.pick) closePick(); if (ui.picking) stopPicking(); });

    await addFrame("?bad");
    await page.evaluate(() => startPicking("feedback"));
    await page.mouse.move(x, y + 400);
    await page.mouse.move(x, y, { steps: 4 });
    await sleep(400);
    const bad = await page.evaluate(() => ({ hovered: document.querySelector(".pick-hover")?.localName, standIns: document.querySelectorAll(".pick-standin").length }));
    check("a malformed answer is logged and draws no parts; the frame itself is picked",
      logged.some((text) => text.includes("malformed")) && bad.hovered === "iframe" && bad.standIns === 0, JSON.stringify({ bad, logged }));
    await page.evaluate(() => { if (ui.picking) stopPicking(); });

    check("no page errors", errors.length === 0, errors.join(" | "));
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
    pages.close();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length}/${results.length} checks pass; screenshots in ${work}`);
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
