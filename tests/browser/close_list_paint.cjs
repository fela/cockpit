// Close these tasks (SPEC CONTROL-23) dissolves its card as painted pixels (close-gpu.js). The painter draws the list's
// tick boxes as boxes: before, it drew each box's value, the word "on", in its place, so for the first frames of the
// close the ticks turned into "on". On a synthetic database, at 1434 px, light, with one task unticked:
// - the browser runs WebGL2, so the close paints (the check means something);
// - the painted card holds no word "on";
// - the ticked box is painted in its accent colour;
// - the unticked box is painted hollow, light inside;
// - no page errors.
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and drives a
// headless Chromium. Prints one line per check and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/close_list_paint.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const PYTHON = path.join(__dirname, "..", "..", ".venv", "bin", "python");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// The harness's agent token (tests/conftest.py TOKEN) and its first fake session.
const AGENT_TOKEN = "t".repeat(40);
const SESSION = "11111111-1111-4111-8111-111111111111";

async function harnessUp(work, server) {
  const file = path.join(work, "cookie.json");
  for (let i = 0; i < 600; i++) {
    if (server.exitCode !== null) throw new Error(`serve_preview.py exited with ${server.exitCode}`);
    if (fs.existsSync(file)) {
      const info = JSON.parse(fs.readFileSync(file, "utf8"));
      if (await fetch(`${info.origin}/healthz`).then((r) => r.ok, () => false)) return info;
    }
    await sleep(200);
  }
  throw new Error("serve_preview.py did not come up");
}

// Runs in the page: plays the close on `card` and returns the words the painter drew and, from the painted canvas,
// the colour at a point inside each tick box (3 px in from its corner, and its middle) with the box's accent colour.
async function paintClose(card) {
  const words = [];
  const canvases = [];
  const fillText = CanvasRenderingContext2D.prototype.fillText;
  const getContext = HTMLCanvasElement.prototype.getContext;
  CanvasRenderingContext2D.prototype.fillText = function (text, ...rest) { words.push(String(text)); return fillText.call(this, text, ...rest); };
  HTMLCanvasElement.prototype.getContext = function (kind, ...rest) { if (kind === "2d") canvases.push(this); return getContext.call(this, kind, ...rest); };
  const from = card.getBoundingClientRect();
  const boxes = [...card.querySelectorAll(".close-list-row:not(.own) input[type=checkbox]")]
    .map((box) => ({ checked: box.checked, rect: box.getBoundingClientRect(), accent: getComputedStyle(box).accentColor }));
  try {
    closeAnimation(card, null, false);
    await new Promise((resolve) => setTimeout(resolve, 600));
  } finally {
    CanvasRenderingContext2D.prototype.fillText = fillText;
    HTMLCanvasElement.prototype.getContext = getContext;
  }
  const cv = canvases.find((c) => Math.abs(c.width - Math.ceil(from.width + 4) * devicePixelRatio) <= 2);
  if (!cv) return { words, boxes: [], canvases: canvases.map((c) => `${c.width}x${c.height}`) };
  const ox = Math.round(from.left * devicePixelRatio) / devicePixelRatio - 2;
  const oy = Math.round(from.top * devicePixelRatio) / devicePixelRatio - 2;
  const px = (x, y) => [...cv.getContext("2d").getImageData(Math.round((x - ox) * devicePixelRatio), Math.round((y - oy) * devicePixelRatio), 1, 1).data];
  const rgb = (css) => {
    const swatch = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
    swatch.fillStyle = css;
    swatch.fillRect(0, 0, 1, 1);
    return [...swatch.getImageData(0, 0, 1, 1).data];
  };
  return {
    words,
    boxes: boxes.map((box) => ({
      checked: box.checked, accent: rgb(box.accent),
      corner: px(box.rect.left + 3, box.rect.top + 3),
      middle: px(box.rect.left + box.rect.width / 2, box.rect.top + box.rect.height / 2),
    })),
  };
}

async function main() {
  const work = workFolder("cockpit-close-list-paint-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const failures = [];
  const check = (name, ok, detail) => {
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
    if (!ok) failures.push(name);
  };
  try {
    const info = await harnessUp(work, server);
    const agent = { authorization: `Bearer ${AGENT_TOKEN}`, "x-cockpit-as": "check-close-list-paint", "content-type": "application/json" };
    const call = async (method, url, body) => {
      const response = await fetch(`${info.origin}${url}`, { method, headers: agent, body: JSON.stringify(body) });
      const text = await response.text();
      if (!response.ok) throw new Error(`${method} ${url}: HTTP ${response.status}: ${text}`);
      return JSON.parse(text);
    };
    const keys = { a: "note:check-paint-a", b: "note:check-paint-b", l: "note:check-paint-list" };
    const ids = {};
    for (const [name, title] of [["a", "Tasks CSV export"], ["b", "Tasks list sharing"], ["l", "Tasks finished work"]]) {
      ids[name] = (await call("PUT", "/api/items", { key: keys[name], title, stage: "building", sessions: [SESSION] })).id;
    }
    const step = (await call("POST", "/api/steps", {
      item_key: keys.l, need: "close:check-paint", ask: "Close these two finished tasks?",
      closes: [{ item_id: ids.a, why: "The CSV contains completed tasks" }, { item_id: ids.b, why: "Alex can open the shared list" }],
    })).step;

    browser = await chromium.launch({ executablePath: CHROMIUM });
    const context = await browser.newContext({ viewport: { width: 1434, height: 911 }, colorScheme: "light" });
    await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto(`${info.origin}/`);
    await page.waitForFunction((id) => typeof selectItem === "function" && ui.state && ui.state.items.some((item) => item.id === id), ids.l, { timeout: 60e3 });
    await page.evaluate((id) => selectItem(id), ids.l);
    const card = page.locator(`#next [data-step="${step.id}"]`).first();
    await card.locator(".close-list").waitFor();
    await card.locator(".close-list-row input[type=checkbox]").nth(1).click();
    await sleep(800);
    const gpu = await page.waitForFunction(() => window.GpuCloses.ready(), null, { timeout: 30e3 }).then(() => true, () => false);
    check("the browser runs WebGL2, so the close paints", gpu, "GpuCloses never got ready");
    const painted = await card.evaluate(paintClose);
    check("the painted card holds no word \"on\"", !painted.words.includes("on"), `words: ${JSON.stringify(painted.words)}`);
    const [ticked, unticked] = painted.boxes;
    const near = (pixel, want) => want.slice(0, 3).every((v, i) => Math.abs(v - pixel[i]) <= 40);
    check("the ticked box is painted in its accent colour", ticked && ticked.checked && near(ticked.corner, ticked.accent),
      ticked ? `pixel ${ticked.corner} for ${ticked.accent}` : `no painted canvas: ${JSON.stringify(painted)}`);
    check("the unticked box is painted hollow, light inside", unticked && !unticked.checked && unticked.middle.slice(0, 3).every((v) => v >= 200)
      && !near(unticked.corner, ticked.accent), unticked ? `middle ${unticked.middle}, corner ${unticked.corner}` : "no unticked box");
    check("no page errors", errors.length === 0, errors.join("; "));
    await context.close();
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  if (failures.length) {
    console.error(`${failures.length} check(s) failed`);
    process.exit(1);
  }
  console.error("all checks passed");
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
