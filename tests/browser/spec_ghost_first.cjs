// The Spec page, the skills pages and the writing examples show their loading placeholder from their first frame, in
// the place it keeps until the content replaces it (SPEC UI-48), as the other helper pages do: the placeholder is in
// spec.html, and the list of skills and the writing examples arrive with their one-column layout and without the More
// menu, so nothing moves or goes when spec.js arrives and runs.
//
// At 1434 px light, 390 px light and 1434 px dark, on a synthetic database through serve_preview.py with one skill:
// opens /spec, /skills, /skills/tasks and /writing with spec.js held 0.8 s, as over a slow network, and the page's
// content held 0.8 s more, so spec.js runs while the placeholder still stands. Records on every frame whether the
// placeholder is there, its label and its box, and whether the More menu shows, until the placeholder goes. Checks
// that it was there on the first frame, that its box stayed the same until it went, that the More menu did not show
// and then go, and that spec.js names what is loading in its label.
//
// Starts serve_preview.py (README.md says what it needs) and drives a headless Chromium. Prints one line per check
// and exits 1 when one failed. Saves a screenshot of each page and width in its work folder.
//
// Usage, from the checkout: node tests/browser/spec_ghost_first.cjs
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { startPreview } = require("./work.cjs");
const { chromium } = require("./playwright.cjs");

const CHROMIUM = process.env.BROWSER_EXECUTABLE || undefined;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const SKILL = `---
name: tasks
description: Keep the Tasks app's lists in order.
---

# Tasks

Sort a list by its due dates.
`;

// On every frame once #doc is parsed: whether the page's placeholder is there, its label and box, and whether the
// More menu shows. Every label the placeholder has had, also one spec.js sets and the content replaces before the
// next frame, and one set before the placeholder was put in the page, which only its insertion shows.
const WATCH = `(() => {
  window.docFrames = [];
  window.docLabels = [];
  new MutationObserver((changes) => {
    for (const change of changes) {
      const ghosts = change.type === "attributes" ? [change.target]
        : change.target.closest?.("#doc") ? [...change.addedNodes].filter((node) => node.nodeType === 1).flatMap((node) => [node, ...node.querySelectorAll("*")]) : [];
      for (const ghost of ghosts) if (ghost.matches("[data-ghost]") && (change.type === "childList" || ghost.matches("#doc [data-ghost]"))) window.docLabels.push(ghost.getAttribute("aria-label"));
    }
  }).observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["aria-label"] });
  const note = () => {
    if (document.querySelector("#doc")) {
      const ghost = document.querySelector("#doc [data-ghost]");
      const rect = ghost?.getBoundingClientRect();
      const more = document.querySelector("#spec-more");
      const look = { ghost: Boolean(ghost), label: ghost ? ghost.getAttribute("aria-label") : "",
        box: rect ? [rect.x, rect.y, rect.width, rect.height].map(Math.round).join(" ") : "",
        more: Boolean(more?.checkVisibility()) };
      const last = window.docFrames[window.docFrames.length - 1];
      if (!last || ["ghost", "label", "box", "more"].some((key) => last[key] !== look[key])) window.docFrames.push(look);
    }
    requestAnimationFrame(note);
  };
  requestAnimationFrame(note);
})();`;

async function main() {
  const { work, info } = await startPreview("cockpit-spec-ghost-");
  // The harness's skills checkout (serve_slow.py) is a folder per skill; the page reads it on every request.
  fs.mkdirSync(path.join(work, "skills-repo", "skills", "tasks"), { recursive: true });
  fs.writeFileSync(path.join(work, "skills-repo", "skills", "tasks", "SKILL.md"), SKILL);
  const browser = await chromium.launch({ executablePath: CHROMIUM });
  const results = [];
  const check = (name, ok, detail) => {
    results.push({ name, ok });
    console.error(`  ${ok ? "pass" : "FAIL"} ${name}${ok ? "" : `: ${detail}`}`);
  };
  try {
    for (const [width, height, scheme] of [[1434, 911, "light"], [390, 844, "light"], [1434, 911, "dark"]]) {
      for (const [where, name] of [["/spec", "the spec"], ["/skills", "the skills"], ["/skills/tasks", "the tasks skill"],
        ["/writing", "the writing examples"]]) {
        const label = `${where} ${width} px ${scheme}`;
        const context = await browser.newContext({ viewport: { width, height }, colorScheme: scheme,
          extraHTTPHeaders: { Cookie: `${info.name}=${info.value}` } });
        await context.addInitScript(WATCH);
        const page = await context.newPage();
        const errors = [];
        page.on("pageerror", (error) => errors.push(error.message));
        await page.route(/\/static\/spec\.js/, async (route) => { await sleep(800); await route.continue(); });
        await page.route(/\/api\/(spec|skills|writing)(\/|\?|$)/, async (route) => { await sleep(800); await route.continue(); });
        await page.goto(`${info.origin}${where}`);
        await page.waitForFunction(() => window.docFrames.length > 1 && !document.querySelector("#doc [data-ghost]"), null, { timeout: 60e3 });
        await sleep(300);
        const { frames, labels } = await page.evaluate(() => ({ frames: window.docFrames, labels: window.docLabels }));
        await page.screenshot({ path: path.join(work, `${where.slice(1).replaceAll("/", "-")}-${width}-${scheme}.png`) });
        // The frames until the content replaced the placeholder, and those from its first frame on.
        const first = frames.findIndex((frame) => frame.ghost);
        const loading = frames.slice(0, frames.findIndex((frame, index) => index > first && !frame.ghost));
        const shown = loading.slice(first);
        check(`${label}: the placeholder is there on the first frame`, frames.length > 0 && frames[0].ghost, JSON.stringify(frames));
        check(`${label}: the placeholder keeps its box from its first frame until it goes`,
          first >= 0 && shown.every((frame) => frame.box === shown[0].box), JSON.stringify(frames));
        check(`${label}: the More menu does not show and then go while the page loads`,
          !loading.some((frame, index) => frame.more && loading.slice(index + 1).some((later) => !later.more)), JSON.stringify(frames));
        check(`${label}: its label says it is loading ${name}`, labels.includes(`Loading ${name}`), JSON.stringify(labels));
        check(`${label}: no page errors`, errors.length === 0, errors.join("; "));
        await context.close();
      }
    }
  } finally {
    await browser.close();
  }
  const failed = results.filter((result) => !result.ok).length;
  console.error(`${results.length - failed}/${results.length} checks passed`);
  process.exit(failed ? 1 : 0);
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
