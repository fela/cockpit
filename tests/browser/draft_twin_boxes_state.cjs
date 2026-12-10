// A task open in Next up and in Search has two reply boxes for one draft key (app.js draftArea). Typing in one shows
// the same words in the other, whose own input handlers run; the box typed in keeps its value.
// No server or browser: draftArea runs in a vm context with stand-in text boxes.
// Usage: node tests/browser/draft_twin_boxes_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const text = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
const start = text.indexOf("function draftArea(");
const end = text.indexOf("\n}\n", start) + 3;
assert.ok(start >= 0 && end > start, "draftArea not found");

const boxes = [];
class Box {
  constructor(props) {
    this.props = props;
    this.value = "";
    this.style = {};
    this.listeners = [];
    this.events = 0;
    boxes.push(this);
  }
  addEventListener(type, handler) { if (type === "input") this.listeners.push(handler); }
  dispatchEvent() { this.events += 1; for (const handler of this.listeners) handler(); }
}
const context = vm.createContext({
  ui: { drafts: new Map([["msg:item:7", "draft"]]), fieldHeights: new Map() },
  h: (tag, props) => new Box(props),
  saveDrafts: () => {},
  showDraftMarks: () => {},
  CSS: { escape: (value) => value },
  Event: class { constructor(type) { this.type = type; } },
  document: {
    querySelectorAll: (selector) => boxes.filter((box) => selector === `textarea[data-key="${box.props["data-key"]}"]`),
  },
});
vm.runInContext(text.slice(start, end), context);

const next = context.draftArea("msg:item:7", "", 1, "");
const search = context.draftArea("msg:item:7", "", 1, "");
const other = context.draftArea("msg:item:8", "", 1, "");
let searchSaw = "";
search.addEventListener("input", () => { searchSaw = search.value; });
assert.equal(next.value, "draft");
assert.equal(search.value, "draft");

next.value = "draft and more";
next.dispatchEvent();
assert.equal(context.ui.drafts.get("msg:item:7"), "draft and more");
assert.equal(search.value, "draft and more", "the other box for the same draft kept the old words");
assert.equal(searchSaw, "draft and more", "the other box's own input handlers did not run");
assert.equal(next.events, 1, "the box typed in got its words written back");
assert.equal(other.value, "", "a box for another draft changed");
console.log("PASS two boxes for one draft show the same words");
