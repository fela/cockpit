"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function section(file, from, to) {
  const source = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static", file), "utf8");
  const start = source.indexOf(from);
  const end = source.indexOf(to, start);
  assert(start >= 0 && end > start, `${file}: ${from}`);
  return source.slice(start, end);
}

const NOW = Date.UTC(2026, 11, 13, 12, 0, 0);
const hubCountdown = vm.runInNewContext(`Date.now = () => ${NOW};` +
  section("app.js", "function countdown(", "// A day in the user's local time") + "countdown");
const usageCountdown = vm.runInNewContext(`Date.now = () => ${NOW};` +
  section("usage-common.js", "function countdown(", "\n}\n") + "\n}\ncountdown");

const cases = [
  [20e3, "1 min"], [29e3, "1 min"], [1, "1 min"], [0, "0 min"], [-30e3, "0 min"],
  [90e3, "2 min"], [45 * 60e3, "45 min"], [(4 * 60 + 12) * 60e3, "4 h 12 min"], [(3 * 24 + 22) * 3600e3, "3 d 22 h"],
];
for (const [ms, words] of cases) {
  assert.equal(hubCountdown(new Date(NOW + ms)), words, `app.js countdown ${ms} ms`);
  assert.equal(usageCountdown(new Date(NOW + ms).toISOString()), words, `usage-common.js countdown ${ms} ms`);
}

const plainSummary = vm.runInNewContext(
  section("app.js", "function plainSummary(", "// The state with the item changed") + "plainSummary");
assert.equal(plainSummary("**Done:** see [the PR](https://example.com/1)"), "Done: see the PR");
assert.equal(plainSummary("[a [b](c)"), "[a b");
const started = performance.now();
plainSummary("[".repeat(32000));
const took = performance.now() - started;
assert(took < 300, `a run of 32,000 "[" took ${Math.round(took)} ms`);

console.log("Countdowns say at least 1 min while time is left, and a run of brackets stays quick in a session summary");
