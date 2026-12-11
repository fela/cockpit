"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
function section(from, to) {
  const start = source.indexOf(from);
  const end = source.indexOf(to, start);
  assert(start >= 0 && end > start, from);
  return source.slice(start, end);
}

const display = vm.runInNewContext(
  section("function plainSummary(", "// The state with the item changed") +
  section("function sessionDetailText(", "// A session's detail, on a line") +
  "sessionDetailText",
);
for (const provider of ["codex", "gemini", "grok"]) {
  const diagnostic = 'Traceback:\nFile "/work/__init__.py"\nKeyError: `x`';
  assert.equal(display({ provider, state: "failed", detail: diagnostic }),
    'Traceback: File "/work/__init__.py" KeyError: `x`');
}
assert.equal(display({ provider: "claude", state: "failed", detail: "Failed: **tests failed**." }),
  "Failed: tests failed.");
console.log("Agent startup diagnostics keep their punctuation and Claude summaries show as plain words");
