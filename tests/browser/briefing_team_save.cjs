// The team's Save on the Briefing page, and every main key that cannot be pressed yet (SPEC CONTROL-36). At desktop
// width in light and phone width in dark, it checks:
// - with nothing typed, Save is disabled and wears no amber, with no line beside it;
// - typing a team lights Save amber;
// - a save shows its outcome beside Save, and Save goes grey again;
// - typing back to the saved team greys Save again;
// - on Cockpit's main page, a disabled main key wears no amber either;
// - no page errors.
//
// Starts serve_preview.py (this checkout's Cockpit on a synthetic database; README.md says what it needs) and drives
// headless Chromium. Prints one line per check, saves screenshots in its work folder and exits 1 when one failed.
//
// Usage, from the checkout: node tests/browser/briefing_team_save.cjs

"use strict";

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { workFolder } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const ROOT = path.resolve(__dirname, "..", "..");
const PYTHON = path.join(ROOT, ".venv", "bin", "python");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const LOOKS = [
  { name: "desktop-light", viewport: { width: 1280, height: 900 }, colorScheme: "light" },
  { name: "phone-dark", viewport: { width: 390, height: 844 }, colorScheme: "dark", isMobile: true, hasTouch: true },
];

async function main() {
  const work = workFolder("cockpit-briefing-team-save-");
  const server = spawn(PYTHON, [path.join(__dirname, "serve_preview.py"), work], { stdio: ["ignore", "ignore", "inherit"] });
  let browser = null;
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    const info = await harnessUp(work, server);
    const headers = { cookie: `${info.name}=${info.value}`, origin: info.origin, "content-type": "application/json" };
    browser = await chromium.launch({ executablePath: CHROMIUM });
    for (const look of LOOKS) {
      // Each look starts from no team, so Save begins with nothing to save.
      await call(info.origin, headers, "PUT", "/api/team", { team: "" });
      const context = await browser.newContext({ ...look, baseURL: info.origin });
      await context.addCookies([{ name: info.name, value: info.value, domain: new URL(info.origin).hostname, path: "/", secure: true, httpOnly: true, sameSite: "Lax" }]);
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto("/briefing");
      const save = page.locator("#team .briefing-team-actions > button.primary");
      const said = page.locator("#team .briefing-team-actions > [role=status]");
      await save.waitFor();
      const at = `${look.name}:`;

      const key = () => save.evaluate((el) => ({ disabled: el.disabled, background: getComputedStyle(el).backgroundColor }));
      const amber = await page.evaluate(() => {
        const probe = document.createElement("button");
        probe.className = "button small primary";
        document.body.append(probe);
        const colour = getComputedStyle(probe).backgroundColor;
        probe.remove();
        return colour;
      });

      let state = await key();
      check(`${at} empty box: Save disabled`, state.disabled, JSON.stringify(state));
      check(`${at} empty box: Save is not amber`, state.background !== amber, `${state.background} is the main key's ${amber}`);
      check(`${at} empty box: nothing beside Save`, (await said.textContent()) === "" && (await page.locator("#team .briefing-team-actions > *").count()) === 2, await said.textContent());
      await page.screenshot({ path: path.join(work, `${look.name}-empty.png`), fullPage: true });

      await page.locator("#team-field").fill("Ana works on Tasks reminders");
      state = await key();
      check(`${at} typed: Save enabled and amber`, !state.disabled && state.background === amber, JSON.stringify(state));
      await page.screenshot({ path: path.join(work, `${look.name}-typed.png`), fullPage: true });

      await save.click();
      await waitFor(() => said.textContent(), (text) => text !== "");
      state = await key();
      check(`${at} saved: the outcome shows`, (await said.textContent()).startsWith("Saved;"), await said.textContent());
      check(`${at} saved: Save disabled and not amber`, state.disabled && state.background !== amber, JSON.stringify(state));

      await page.locator("#team-field").fill("Ana works on Tasks reminders, and Sam");
      await page.locator("#team-field").fill("Ana works on Tasks reminders");
      state = await key();
      check(`${at} back to the saved team: Save disabled and not amber`, state.disabled && state.background !== amber, JSON.stringify(state));
      await page.screenshot({ path: path.join(work, `${look.name}-unchanged.png`), fullPage: true });

      await page.goto("/");
      await page.locator("body").waitFor();
      const main = await page.evaluate(() => {
        const probe = (disabled) => {
          const button = document.createElement("button");
          button.className = "button primary";
          button.disabled = disabled;
          document.body.append(button);
          const colour = getComputedStyle(button).backgroundColor;
          button.remove();
          return colour;
        };
        return { on: probe(false), off: probe(true) };
      });
      check(`${at} main page: a disabled main key is not amber`, main.off !== main.on, JSON.stringify(main));
      check(`${at} no page errors`, errors.length === 0, errors.join("; "));
      await context.close();
    }
  } catch (error) {
    check("ran to the end", false, error.stack || error.message);
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
  const failed = results.filter((result) => !result.ok);
  console.error(`${results.length - failed.length}/${results.length} checks passed; screenshots in ${work}`);
  if (failed.length) process.exitCode = 1;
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
