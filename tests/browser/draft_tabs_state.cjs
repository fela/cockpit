// Two tabs of one browser share the stored drafts (app.js saveDrafts, takeStoredDrafts, takeDraft). A tab whose
// user is in a box keeps its words there while another tab changes or empties them; once the user leaves the box, a
// save of another box keeps the other tab's words, and the box left takes them, after any press has landed. Words
// the tab's user types in that box are the newest and are saved; Send sends the words on screen and keeps the
// other tab's newer ones for the box.
// No server or browser: the functions run in two vm contexts sharing one stand-in storage.
// Usage: node tests/browser/draft_tabs_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const text = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/app.js"), "utf8");
function piece(head) {
  const start = text.indexOf(head);
  assert.ok(start >= 0, `${head} not found`);
  return text.slice(start, text.indexOf("\n}\n", start) + 3);
}
const code = [
  "const waitingDrafts = new Map();",
  piece("function storedDrafts("),
  piece("function saveDrafts("),
  piece("function takeStoredDrafts("),
  piece("function takeWaitingDrafts("),
  piece("function takeDraft("),
  "Object.assign(globalThis, { saveDrafts, takeStoredDrafts, takeWaitingDrafts, takeDraft });",
].join("\n");

const KEY = "msg:step:7";
const storage = new Map();
function tab() {
  const context = vm.createContext({
    DRAFTS_KEY: "cockpit.drafts", TARGETS_KEY: "t", STARTS_KEY: "s", REPLACING_KEY: "r", PICKS_KEY: "p", PICK_KEY: "fb:pick",
    ui: { drafts: new Map(), choices: new Map(), starts: new Map(), replacing: new Map(), picks: new Map(), state: null, pick: null },
    readStored: (key, fallback) => (storage.has(key) ? JSON.parse(storage.get(key)) : fallback),
    writeStored: (key, value) => storage.set(key, JSON.stringify(value)),
    window: { CockpitDraftSync: { changed() {} } },
    document: { activeElement: null },
    typing: null,
    pressing: false,
    typingKey: () => context.typing,
    pressHeld: () => context.pressing,
  });
  vm.runInContext(code, context);
  return context;
}
const stored = () => new Map(JSON.parse(storage.get("cockpit.drafts")));
// What the storage listener does in every other tab when one saves.
const save = (from, others) => { from.saveDrafts(); for (const other of others) other.takeStoredDrafts(other.typingKey()); };

const a = tab(), b = tab();
a.ui.drafts.set(KEY, "Nine"); save(a, [b]);
assert.equal(b.ui.drafts.get(KEY), "Nine");

// B's user is in the box; A changes the words. B's box keeps its own until the user leaves it.
b.typing = KEY;
a.ui.drafts.set(KEY, "Noon"); save(a, [b]);
assert.equal(b.ui.drafts.get(KEY), "Nine", "the box the user is in keeps its words");
// B's user moves to another box and types: A's words stay stored.
b.typing = "add:new";
b.pressing = true;
assert.equal(b.takeWaitingDrafts(), false, "a press waits until its click has landed");
b.ui.drafts.set("add:new", "Buy stamps"); save(b, [a]);
assert.equal(stored().get(KEY), "Noon", "a save of another box keeps the other tab's words");
assert.equal(a.ui.drafts.get(KEY), "Noon");
b.pressing = false;
assert.equal(b.takeWaitingDrafts(), true, "the box left takes the stored words");
assert.equal(b.ui.drafts.get(KEY), "Noon");

// A empties the box while B's user is in it: B's next save, of another box, keeps it empty.
b.typing = KEY;
a.ui.drafts.delete(KEY); save(a, [b]);
assert.equal(b.ui.drafts.get(KEY), "Noon");
b.typing = null;
b.ui.drafts.set("add:new", "Buy stamps and envelopes"); save(b, [a]);
assert.equal(stored().has(KEY), false, "an emptied box stays empty");
b.takeWaitingDrafts();
assert.equal(b.ui.drafts.has(KEY), false);

// B's user types in the box after A changed it: those words are the newest and are saved.
a.ui.drafts.set(KEY, "Ten"); save(a, [b]);
b.typing = KEY;
a.ui.drafts.set(KEY, "Eleven"); save(a, [b]);
b.ui.drafts.set(KEY, "Ten, or twelve"); save(b, [a]);
assert.equal(stored().get(KEY), "Ten, or twelve");
assert.equal(a.ui.drafts.get(KEY), "Ten, or twelve");

// The box shown twice on one page: focus moving to its twin keeps the words waiting.
a.ui.drafts.set(KEY, "One"); save(a, [b]);
assert.equal(b.takeWaitingDrafts(), false, "a twin box of the same draft is still the box the user is in");
assert.equal(b.ui.drafts.get(KEY), "Ten, or twelve");

// B's user sends from the box: Send takes the words on screen, and the newer ones A stored stay for the box.
b.pressing = true;
b.takeDraft(KEY);
assert.equal(stored().get(KEY), "One", "sending older words here keeps the newer ones another tab stored");
b.typing = null;
assert.equal(b.takeWaitingDrafts(), false);
b.pressing = false;
assert.equal(b.takeWaitingDrafts(), true);
assert.equal(b.ui.drafts.get(KEY), "One");
console.log("draft_tabs_state: all checks passed");
