// Quick changes to who can open a page (pages.js changeSharing): each Add, Remove or access choice waits for the one
// before, so it starts from the list that one saved instead of putting back a person just removed. Each says what it
// started from, so Cockpit can refuse one made from an older copy, such as a menu a refresh drew before the last save
// landed; the page then reads the latest again. An Add sends the address typed when it was submitted.
// No server or browser: the Share code runs in a vm context with held requests.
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
const notices = [];
let loads = 0;
const redraws = [];
const page = { id: 4, title: "Plan", revision: 2, public: true, access: "people", people: ["a@example.com", "b@example.com", "c@example.com"] };
const context = vm.createContext({
  pages: [page], framedPage: page, overlay: null, share: { open: 4, people: true, typed: "", edits: 0 },
  PERSON: /^[^@\s]+@[^@\s]+$/,
  put: (url, body) => new Promise((resolve, reject) => sent.push({
    body,
    answer: (newer) => resolve({ ...page, access: body.access, people: body.people ?? page.people, ...newer }),
    refuse: (detail) => reject(Object.assign(new Error(detail), { status: 409 })),
  })),
  redrawHead: (drawn) => redraws.push(drawn), renderCount: () => {}, renderList: () => {}, load: async () => { loads += 1; },
  logError: () => {}, notice: (words) => notices.push(words), handOver: async () => {}, confirmShare: () => true,
  document: { querySelector: () => null },
});
vm.runInContext(text.slice(start, end), context);

(async () => {
  const first = context.changeSharing(() => context.removePerson(page, "a@example.com"));
  const second = context.changeSharing(() => context.removePerson(page, "b@example.com"));
  await tick();
  assert.equal(sent.length, 1, "the second change was sent before the first one's reply");
  assert.deepEqual({ ...sent[0].body.seen, people: [...sent[0].body.seen.people] },
    { access: "people", people: ["a@example.com", "b@example.com", "c@example.com"] }, "a change didn't say what it started from");
  sent[0].answer();
  await first;
  await tick();
  assert.equal(sent.length, 2);
  assert.deepEqual([...sent[1].body.people], ["c@example.com"], "the second change put back the person the first one removed");
  assert.deepEqual([...sent[1].body.seen.people], ["b@example.com", "c@example.com"]);
  sent[1].answer();
  await second;
  assert.deepEqual([...page.people], ["c@example.com"]);

  const input = { value: "d@example.com", setCustomValidity: () => {}, reportValidity: () => {} };
  const added = context.submitPerson(page, input);
  const removed = context.changeSharing(() => context.removePerson(page, "c@example.com"));
  await tick();
  sent[2].answer();
  await added;
  await tick();
  assert.deepEqual([...sent[3].body.people], ["d@example.com"], "a removal right after an Add dropped the added person");
  sent[3].answer();
  await removed;

  // Three addresses typed faster than a save: each Add sends the one submitted, and the one being typed stays.
  const typed = (value) => {
    input.value = value;
    context.share.typed = value;
    context.share.edits += 1;
  };
  typed("e@example.com");
  const e = context.submitPerson(page, input);
  await tick();
  typed("f@example.com");
  const f = context.submitPerson(page, input);
  typed("g@example.com");
  sent[4].answer();
  await e;
  await tick();
  assert.deepEqual([...sent[5].body.people], ["d@example.com", "e@example.com", "f@example.com"], "a queued Add sent the box as it is now");
  assert.equal(context.share.typed, "g@example.com", "a queued Add emptied the address being typed");
  sent[5].answer();
  await f;

  // A refresh drew the menu again from a copy read before the first removal was saved. Removing someone there says
  // it started from that copy, and when Cockpit refuses it the page reads who can open it again.
  page.people = ["a@example.com", "b@example.com"];
  const copy = { ...page, people: [...page.people] };
  const removedA = context.changeSharing(() => context.removePerson(page, "a@example.com"));
  const removedB = context.changeSharing(() => context.removePerson(copy, "b@example.com"));
  await tick();
  sent[6].answer();
  await removedA;
  await tick();
  assert.deepEqual([...sent[7].body.seen.people], ["a@example.com", "b@example.com"], "the copy's change didn't say it started from the copy");
  const before = loads;
  sent[7].refuse("who can open page 4 changed meanwhile");
  await removedB;
  assert.ok(loads > before, "a refused change didn't read the page's sharing again");
  assert.match(notices.at(-1), /changed meanwhile/);

  // A refused Add keeps its address in the box for the retry; one refused while another is typed keeps the new one,
  // one refused after the user cleared the box keeps it empty, and one refused after the user moved to another page
  // leaves that page's box alone.
  typed("h@example.com");
  const refusedAdd = context.submitPerson(page, input);
  await tick();
  sent[8].refuse("who can open page 4 changed meanwhile");
  await refusedAdd;
  assert.equal(context.share.typed, "h@example.com", "a refused Add emptied its address");
  typed("i@example.com");
  const refusedAgain = context.submitPerson(page, input);
  await tick();
  typed("j@x");
  sent[9].refuse("who can open page 4 changed meanwhile");
  await refusedAgain;
  assert.equal(context.share.typed, "j@x", "a refused Add replaced the address being typed");
  typed("k@example.com");
  const refusedCleared = context.submitPerson(page, input);
  await tick();
  typed("");
  sent[10].refuse("who can open page 4 changed meanwhile");
  await refusedCleared;
  assert.equal(context.share.typed, "", "a refused Add refilled a box the user cleared");
  typed("l@example.com");
  const refusedElsewhere = context.submitPerson(page, input);
  await tick();
  context.framedPage = { id: page.id + 1 };
  sent[11].refuse("who can open page 4 changed meanwhile");
  await refusedElsewhere;
  assert.equal(context.share.typed, "", "a refused Add put its address in another page's box");
  context.framedPage = page;
  // Closing the Share menu while the Add is out keeps the address for when it opens again on this page.
  typed("m@example.com");
  const refusedClosed = context.submitPerson(page, input);
  await tick();
  context.share.open = null;
  sent[12].refuse("who can open page 4 changed meanwhile");
  await refusedClosed;
  assert.equal(context.share.typed, "m@example.com", "a refused Add lost its address when the menu closed");
  context.share.open = page.id;
  sent.splice(8, 5);

  // An access choice waits its turn too.
  page.people = ["b@example.com"];
  const removedLast = context.changeSharing(() => context.removePerson(page, "b@example.com"));
  const opened = context.changeSharing(() => context.chooseAccess(page, "anyone"));
  await tick();
  assert.equal(sent.length, 9, "an access choice was sent before the change ahead of it was answered");
  sent[8].answer();
  await removedLast;
  await tick();
  assert.equal(sent[9].body.access, "anyone");
  assert.equal(sent[9].body.seen.access, "me", "the access choice started from the list before the removal");
  sent[9].answer();
  await opened;

  // An Add queued from the menu of one version says that version, also when a newer version of the page shows by the
  // time it is sent, so Cockpit refuses it instead of sharing a version the user never saw.
  typed("n@example.com");
  const firstAdd = context.submitPerson(page, input);
  typed("o@example.com");
  const secondAdd = context.submitPerson(page, input);
  await tick();
  context.framedPage = { id: page.id, revision: page.revision + 1 };
  sent[10].answer();
  await firstAdd;
  await tick();
  assert.equal(sent[11].body.revision, page.revision, "a queued Add sent the newer version the user never saw");
  sent[11].refuse("page 4 changed since it was opened");
  await secondAdd;
  context.framedPage = page;

  // Only me is saved at any version, so its answer can carry a newer one; the menu keeps the version it was drawn for,
  // so an Add made from it next is still refused instead of sharing the newer version.
  const seenRevision = page.revision;
  const closed = context.setSharing(page, "me");
  await tick();
  sent[12].answer({ revision: seenRevision + 1 });
  await closed;
  assert.equal(page.revision, seenRevision, "Only me's answer moved the menu to a version the user never saw");

  // A refresh that drew the newer version while a save was out keeps that menu: the save's answer leaves it in place,
  // so the next change is made from the version on screen.
  const reopened = context.setSharing(page, "anyone");
  await tick();
  context.pages = [{ ...page, revision: seenRevision + 1 }];
  redraws.length = 0;
  sent[13].answer();
  await reopened;
  assert.deepEqual(redraws, [], "an older save's answer replaced the menu a refresh drew for the newer version");
  console.log("PASS quick Share changes keep their effect, send what they started from, and keep typed addresses");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
