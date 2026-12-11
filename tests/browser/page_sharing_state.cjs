// Two quick changes to a page's Share list (pages.js changePeople): each Add or Remove sends the whole list, so the
// second waits for the first reply and starts from the list it saved, instead of putting back a person just removed.
// No server or browser: the Share code runs in a vm context with a held request.
// Usage: node tests/browser/page_sharing_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const text = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/pages.js"), "utf8");
const start = text.indexOf("async function setSharing(");
const end = text.indexOf("// Replaces a shared page's link", start);
assert.ok(start >= 0 && end > start, "the Share code was not found");

const tick = () => new Promise((resolve) => setImmediate(resolve));
const sent = [];
const page = { id: 4, title: "Plan", revision: 2, public: true, access: "people", people: ["a@example.com", "b@example.com", "c@example.com"] };
const context = vm.createContext({
  framedPage: page, overlay: null, share: { open: 4, people: true, typed: "" },
  PERSON: /^[^@\s]+@[^@\s]+$/,
  put: (url, body) => new Promise((resolve) => sent.push({ body, answer: () => resolve({ ...page, people: body.people }) })),
  redrawHead: () => {}, renderCount: () => {}, renderList: () => {}, load: async () => {},
  logError: (where, error) => { throw error; }, notice: () => {}, handOver: async () => {}, confirmShare: () => true,
  document: { querySelector: () => null },
});
vm.runInContext(text.slice(start, end), context);

(async () => {
  const first = context.changePeople(() => context.removePerson(page, "a@example.com"));
  const second = context.changePeople(() => context.removePerson(page, "b@example.com"));
  await tick();
  assert.equal(sent.length, 1, "the second change was sent before the first one's reply");
  sent[0].answer();
  await first;
  await tick();
  assert.equal(sent.length, 2);
  assert.deepEqual([...sent[1].body.people], ["c@example.com"], "the second change put back the person the first one removed");
  sent[1].answer();
  await second;
  assert.deepEqual([...page.people], ["c@example.com"]);

  const input = { value: "d@example.com", setCustomValidity: () => {}, reportValidity: () => {} };
  const added = context.changePeople(() => context.addPerson(page, input));
  const removed = context.changePeople(() => context.removePerson(page, "c@example.com"));
  await tick();
  sent[2].answer();
  await added;
  await tick();
  assert.deepEqual([...sent[3].body.people], ["d@example.com"], "a removal right after an Add dropped the added person");
  sent[3].answer();
  await removed;
  console.log("PASS two quick Share changes both keep their effect");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
