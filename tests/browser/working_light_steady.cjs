// A working light keeps its pulse through a redraw. The poll draws the board again each minute and on every agent change,
// which makes each working light (the sidebar's Busy row dot, a session's dot) anew; a new light that started its fade
// from the top would blink back to full mid-fade. Checks, at 1434 and 390 px: - the redraw replaced the Busy row's light
// (so the check means something); - right after it, every working light is at the pulse's place the old light had
// reached. Starts serve_preview.py (this checkout's Cockpit on a synthetic database, whose second fake session works;
// README.md says what it needs) and drives a headless Chromium. Exits 1 when a check failed. A run takes about 20 s.
// Usage, from the checkout: node tests/browser/working_light_steady.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const PYTHON = path.join(__dirname, "..", "..", ".venv", "bin", "python");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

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

// Runs in the page: redraws the board as the poll does and says where each working light is in its pulse, before and after.
function redrawLights() {
  const LIGHT = "#sidebar .sidebar-group.busy .sidebar-working";
  const pulseOf = (el) => el.getAnimations().find((animation) => animation.animationName === "lamp-pulse");
  const place = (animation) => animation.currentTime % animation.effect.getTiming().duration;
  const old = document.querySelector(LIGHT);
  const was = place(pulseOf(old));
  safeRender();
  const now = document.querySelector(LIGHT);
  const lights = [...document.querySelectorAll(".sidebar-working, .dot.working")].map(pulseOf).filter(Boolean);
  return { replaced: old !== now, was, now: lights.map(place) };
}

async function main() {
  const work = workFolder("cockpit-working-light-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const failures = [];
  const check = (name, ok, detail) => {
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
    if (!ok) failures.push(name);
  };
  try {
    const info = await harnessUp(work, server);
    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const [width, height] of [[1434, 911], [390, 844]]) {
      const context = await browser.newContext({ viewport: { width, height }, colorScheme: "light" });
      await context.setExtraHTTPHeaders({ cookie: `${info.name}=${info.value}` });
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(`${info.origin}/`);
      const busy = page.locator("#sidebar .sidebar-group.busy");
      await busy.waitFor({ state: "attached", timeout: 60e3 });
      if (!await busy.isVisible()) await page.locator(".phone-back").click();
      if (!await busy.evaluate((el) => el.open)) await busy.locator(":scope > summary").click();
      await busy.locator(".sidebar-working").first().waitFor();
      // Into the pulse, so a light that starts again shows a different place.
      await sleep(1200);
      const { replaced, was, now } = await page.evaluate(redrawLights);
      check(`${width} px: the redraw draws the Busy row's light anew`, replaced, "the same light stayed");
      const off = now.filter((at) => Math.abs(at - was) > 50);
      check(`${width} px: every working light carries on from where the old light was in its pulse`, now.length > 0 && off.length === 0,
        `the old light was ${Math.round(was)} ms into its pulse, the new ones at ${now.map(Math.round).join(", ")} ms`);
      check(`${width} px: no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }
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
