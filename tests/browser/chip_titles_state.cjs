"use strict";

// A core link's hover title (SPEC NEXT-58) shows at most 100 characters (docs/UI-TEXT.md), and a change to it alone
// does not mark the step as updated by an agent (NEXT-28).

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

const { chipTip, stepWords } = vm.runInNewContext(
  section("function clip(", "// The parts of a line") +
  section("function chipTip(", "// A step's links on its card") +
  section("function stepWords(", "// The words of each step") +
  "({ chipTip, stepWords })",
);

const url = "https://github.com/example-org/app/pull/10";
const long = `Make the export ${"really ".repeat(60)}fast`;
const [label, title, ...rest] = chipTip({ label: "app#10", url, title: long }).split("\n");
assert.equal(label, "app#10");
assert.equal(title.length, 100);
assert(title.endsWith("…"));
assert.deepEqual(rest, []);
assert.equal(chipTip({ label: "app#10", url, title: "Short" }), "app#10\nShort");

const step = (links) => ({ ask_html: "Merge?", answers: [], core_links: links });
assert.equal(stepWords(step([{ label: "app#10", url }])), stepWords(step([{ label: "app#10", url, title: "Export" }])));
assert.notEqual(stepWords(step([{ label: "app#10", url }])), stepWords(step([{ label: "app#11", url }])));
console.log("Core link titles show at most 100 characters and a title alone is no agent update");
