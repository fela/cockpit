// Page recovery and request ordering checks use invented data and controlled requests.
// node tests/browser/page_bug_fixes_state.cjs [static source directory]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const source = (file) => fs.readFileSync(path.join(folder, file), "utf8");
function part(file, from, to) {
  const text = source(file), start = text.indexOf(from), end = text.indexOf(to, start + from.length);
  assert.ok(start >= 0 && end > start, `${file}: missing boundary ${from}`);
  return text.slice(start, end);
}
const noop = () => {};
const tick = () => new Promise((resolve) => setImmediate(resolve));
const gate = () => {
  let resolve, reject;
  const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
};
function world(extra = {}, storage = new Map()) {
  const events = [];
  const context = vm.createContext({ console, CustomEvent, logError: noop,
    localStorage: { getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    dispatchEvent: (event) => { events.push(event); return true; }, ...extra });
  context.window = context;
  return { context, events, storage, run: (text) => vm.runInContext(text, context) };
}
function replayWorld(storage) {
  const w = world({ stored: new Set(), KEEP_MS: 86400e3, writesElsewhere: () => false,
    scope: "a".repeat(64), scopeUntil: 2000000000, scoped: true, revoked: false,
    keeping: false, recoveryByResource: new Map(),
    forget: noop, putBack: noop, throughRestart: async () => ({ response: { ok: false, status: 409 }, data: { detail: "Edit refused" } }),
    withJson: noop }, storage);
  w.run(part("errors.js", "  function queuedAction(path, method)", "  function clearScope()"));
  w.run(part("errors.js", "  async function sendOne(action, entry)", "  // Whether the box"));
  return w;
}
const tests = [];
const check = (name, body) => tests.push([name, body]);

check("P1: refused settings and priorities survive replay and another reload", async () => {
  for (const [url, body, words] of [
    ["/api/goals", { goals: [{ text: "Finish tasks", paused: false }, { text: "Review reminders", paused: true }] },
      ["Finish tasks", "(paused) Review reminders"]],
    // A save queued by a page from before priorities could pause.
    ["/api/goals", { texts: ["Finish tasks", "Review reminders"] }, ["Finish tasks", "Review reminders"]],
    ["/api/inbox-settings", { rules: ["Help Ana first", "Review tasks"], sources: "Check the tasks list" },
      ["Help Ana first", "Review tasks", "Check the tasks list"]],
  ]) {
    const w = replayWorld();
    w.context.entry = { user: "a".repeat(64), until: 2000000000, path: url, method: "PUT", body: JSON.stringify(body), at: Date.now(), words: null };
    await w.run('sendOne("edit", entry)');
    const notice = w.events.find((event) => event.type === "cockpit:not-sent");
    assert.ok(notice, "refused replay has no notice");
    for (const text of words) assert.ok(notice.detail.message.includes(text), `notice loses ${text}`);
    const reopened = world({}, w.storage);
    assert.deepEqual(JSON.parse(reopened.storage.get(`cockpit.unsaved:${url}`)), body, "reload loses the refused edit");
  }
});

check("P1: an edited retry clears its recovered draft and keeps a later refused edit", async () => {
  for (const laterFailure of [false, true]) {
    const key = "cockpit.unsaved:/api/goals";
    const original = JSON.stringify({goals:[{text:"Finish tasks",paused:false}]});
    const later = JSON.stringify({goals:[{text:"Review reminders",paused:false}]});
    const held = gate(), w = replayWorld(new Map([[key,original]]));
    w.context.crypto = {randomUUID: () => "retry"};
    w.context.sending = new Set();
    w.context.leftSent = Promise.resolve();
    w.context.keep = noop;
    w.context.withJson = async (response) => ({response,data:{}});
    w.context.throughRestart = async (_url, _options, read) => { await held.promise; return read({ok:true}); };
    w.run(part("errors.js", "  function sendAction(path, options, tryMs, words)", "  // An upload's body"));
    const retry = w.run('sendAction("/api/goals", {method:"PUT",body:JSON.stringify({goals:[{text:"Finish tasks and reminders",paused:false}]})}, 30000, null)');
    await tick();
    if (laterFailure) w.storage.set(key,later);
    held.resolve();
    await retry;
    assert.equal(w.storage.get(key), laterFailure ? later : undefined);
  }
});

function commentsWorld(write) {
  const w = world({ write, draw: noop, onChange: noop, stepId: null });
  w.run('let comments = [{id:1},{id:2}]; let writes = 0; let error = "";');
  w.run(part("page-comments.js", "  const deletions =", "  function h("));
  w.run(part("page-comments.js", "    async function remove(comment)", "    function show(comment)"));
  return w;
}
check("P2: a revision rebuild keeps deleted ids out of Send and Add as new item", async () => {
  for (const action of ["sendToItem", "addAsItem"]) {
    const deletion = gate(), sent = [];
    const w = commentsWorld(() => deletion.promise);
    w.run(`
      const PageComments = {settled};
      let rebuilt = [{id:1},{id:2}];
      const mine = () => true;
      const column = {stepId:null, mine:${source("page-comments.js").match(/mine: (\(\) => [^\n]+),/)[1].replace(/comments/g, "rebuilt")}};
      const pages = [{id:9,item_title:"Tasks"}], shown = 9;
      const state = {checkouts:["/tasks"]};
      let busy = false, replyError = "";
      const replyKey = () => "draft", savedReply = () => "Answer";
      const keepReply = () => {}, renderReply = () => {}, notice = () => {}, reload = async () => {};
    `);
    const removing = w.run("remove({id:1})");
    w.context.write = async (url, body) => { sent.push({ url, body }); return {id:10,summary:"Review tasks"}; };
    w.run(part("pages.js", `async function ${action}()`, action === "sendToItem" ? "// Add as new item:" : "function notice(text)"));
    const sending = w.run(`${action}()`);
    await tick();
    assert.equal(sent.length, 0, "Send overtakes deletion");
    deletion.resolve({});
    await Promise.all([removing, sending]);
    assert.equal(JSON.stringify(sent[0].body.comment_ids), "[2]", "rebuilt list sends a deleted comment");
    assert.equal(w.run("replyError"), "");
  }
});

check("P3: Send waits for a deletion begun while a page choice saves", async () => {
  for (const refuses of [false, true]) {
    const choice = gate(), deletion = gate(), requests = [];
    const w = commentsWorld(() => deletion.promise);
    w.run(`
      const PageComments = {settled};
      const CockpitChoices = {settled:() => choice.promise};
      const step = {id:7,item:{title:"Tasks"}};
      const theStep = () => step, stepTakes = () => true;
      let busy = false, replyError = "", sent = null;
      const savedReply = () => "Review tasks", replyKey = () => "draft";
      const keepReply = () => {}, renderReply = () => {}, reload = async () => {}, notice = () => {}, release = () => {};
      const TAKE_BACK_SHOWN_MS = 8000;
    `);
    w.context.choice = choice;
    w.context.setTimeout = noop;
    w.context.write = async (url) => { requests.push(url); return {id:10}; };
    w.run(part("pages.js", "async function send()", "async function release()"));
    const sending = w.run("send()");
    await tick();
    w.context.write = (method, url) => {
      if (method === "DELETE") return deletion.promise;
      requests.push(method);
      return Promise.resolve({id:10});
    };
    w.context.stepId = 7;
    const removing = w.run("remove({id:1})");
    choice.resolve();
    await tick();
    const overtook = requests.length;
    if (refuses) deletion.reject(new Error("Delete refused")); else deletion.resolve({});
    await Promise.all([sending, removing]);
    assert.equal(overtook, 0, "Send overtakes a deletion begun during the choice save");
    assert.equal(requests.length, refuses ? 0 : 1);
    if (refuses) assert.match(w.run("replyError"), /Delete refused/);
    else assert.equal(w.run("error"), "", "successful Delete shows an error");
  }
});

check("P4: Take back expires during hover", async () => {
  const timers = new Map();
  let now = 1000, next = 0;
  const button = {disabled:false};
  const toast = {hidden:false, matches: () => true, querySelector: () => button};
  const w = world({ ui: {toastShown:3}, document: {getElementById: () => toast},
    Date: {now: () => now, parse: Date.parse}, api: async () => ({take_back_until:new Date(61000).toISOString()}),
    setTimeout: (fn, ms) => { timers.set(++next, {fn, at:now + ms}); return next; },
    clearTimeout: (id) => timers.delete(id) });
  w.run(part("app.js", "function holdMessage(mark)", "// This box belongs"));
  w.run('const mark = {id:9,notice:3};');
  await w.run("holdMessage(mark)");
  assert.equal(button.disabled, false);
  now = 61000;
  for (const timer of [...timers.values()]) if (timer.at <= now) timer.fn();
  assert.equal(button.disabled, true, "hover leaves expired Take back enabled");
  assert.equal(toast.hidden, false, "expiry hides unsent follow-up text");
});

check("F7: an exact time reads on the 24-hour clock in a 12-hour locale", () => {
  class USDate extends Date { toLocaleString(_locale, options) { return super.toLocaleString("en-US", options); } }
  const w = world({ Date: USDate });
  w.run(part("motion.js", "  function exactTime(iso)", "  // A control's shortcut"));
  const year = new Date().getFullYear();
  for (const [hour, clock] of [[14, "14:05"], [0, "00:05"]]) {
    const shown = w.run(`exactTime(${JSON.stringify(new Date(year, 10, 11, hour, 5).toISOString())})`);
    assert.ok(shown.includes(clock), `${shown} lacks ${clock}`);
    assert.doesNotMatch(shown, /AM|PM/);
  }
});

check("F8: words in a session view opened without an item mark no item and stay in that view", () => {
  const drafts = new Map([["msg:view:S1", "Loose thought"]]);
  const state = { items: [{ id: 5, sessions: ["S1"] }], queue: [], ready_next: [], with_agents: [], snoozed: [] };
  const w = world({ ui: { navigations: 0, state, drafts, next: null, shownItem: 5 }, sessionView: { turn: 0, timer: null }, closeSettings: noop,
    hasDraft: () => false, addMoreKey: (id) => `more:${id}`, onPhone: () => false, phoneListAsked: () => false,
    drawn: () => ({ timer: null }), leaveTimedStep: noop, leaveFeedbackHoldStep: noop, slideView: (_way, show) => show(),
    showPhoneItem: noop, clearTimeout: noop, document: { body: { classList: { add: noop } } }, keepSelected: noop, leaveAddPage: noop,
    drawSessionView: noop, render: noop, scrollTo: noop, loadSessionLog: noop, saveDrafts: noop });
  w.run(part("sidebar.js", "function itemHasDraft(itemId)", "// Typing shows and hides"));
  w.run(part("sidebar.js", "function openSessionView(sessionId, itemId)", "// Back gives the focus"));
  assert.equal(w.run("itemHasDraft(5)"), false, "the item the session leads shows a pencil");
  w.run("openSessionView('S1', 5)");
  assert.deepEqual([...drafts], [["msg:view:S1", "Loose thought"]], "the view opened for the item takes the words over");
  drafts.set("msg:view:S1:5", "Item thought");
  assert.equal(w.run("itemHasDraft(5)"), true, "words in the view opened for the item show no pencil");
});

check("F9: a session view opened before the first state draws its box once the state arrives", () => {
  const box = { children: null, replaceChildren(...nodes) { this.children = nodes; }, querySelector: () => null };
  const listeners = [];
  const ui = { state: null, drafts: new Map() };
  const w = world({ ui, sessionView: { id: "S1", item: null, from: null, drawnFor: null },
    document: { getElementById: (id) => (id === "session-composer" ? box : null), activeElement: null,
      querySelector: () => null, addEventListener: (type, listener) => listeners.push([type, listener]) },
    CSS: { escape: (text) => text }, drawn: (state) => state, shownOrder: () => [],
    stepPageComments: () => [], stepPageChoices: () => [], drawSessionHead: noop, drawSessionLog: noop,
    composer: (key, { session }) => { w.run("sessionMap(ui.state)"); return { key, session: session.session_id }; } });
  w.run(part("app.js", "function sessionMap(state)", "// The session the user's Done"));
  w.run(part("sidebar.js", "function viewedSession()", "// Opening a session slides"));
  w.run(part("sidebar.js", "function viewedStep()", "// The session's name and one line"));
  w.run(part("sidebar.js", "// The session view follows the state", "\n});") + "\n});");
  w.run("drawSessionComposer()");
  assert.deepEqual(box.children, [], "the box shows something before the state");
  ui.state = { sessions: [{ session_id: "S1", name: "Planner", state: "idle" }], items: [], queue: [], ready_next: [], snoozed: [] };
  for (const [type, listener] of listeners) if (type === "cockpit:redraw") listener();
  assert.deepEqual(box.children.map((made) => made.session), ["S1"], "the first state leaves the box empty");
});

check("F11: opening another step lets the one opened before give way, unless it holds a draft or a timer (NEXT-16)", () => {
  const step = (id, extra = {}) => ({ id, queued_at: "2026-12-01T08:00:00Z", ...extra });
  const [a, b, c, d] = [1, 2, 3, 4];
  const run = (aExtra, drafts) => {
    const ui = { state: null, order: [a, b, c, d], placed: new Map(), held: new Map(), drafts };
    const w = world({ ui, drawn: (state) => state, askHold: noop });
    w.run("const STEP_LISTS = [\"queue\", \"ready_next\", \"snoozed\", \"with_agents\"];");
    w.run(part("app.js", "function holdPlace(stepId)", "// The server's hold for a step the page placed."));
    w.run(part("app.js", "function timerRuns(step)", "// The words of a step that the user reads."));
    w.run(part("app.js", "function hasDraft(stepId)", "// A step that holds words the user wrote"));
    w.run(part("app.js", "function shownOrder(queue)", "// A queue step whose timer runs"));
    w.run(part("app.js", "function releasePlaces(state", "\n}\n") + "\n}\n");
    ui.state = { queue: [step(a, aExtra), step(b), step(c), step(d)], ready_next: [], snoozed: [], with_agents: [] };
    w.run(`holdPlace(${a}); holdPlace(${b})`);
    // A re-rank puts C above A.
    ui.state = { ...ui.state, queue: [step(c), step(a, aExtra), step(b), step(d)] };
    return w.run("shownOrder(ui.state.queue)");
  };
  const left = run({}, new Map());
  assert.equal(left[0], c, `Next up keeps the step the user left: ${left}`);
  assert.ok(left.indexOf(c) < left.indexOf(a), `the cards show A above C: ${left}`);
  assert.equal(left.indexOf(b), 1, `the step the user is on loses its place: ${left}`);
  assert.equal(run({}, new Map([[`msg:step:${a}`, "Half a reply"]]))[0], a, "a step holding a draft gives way");
  assert.equal(run({ timer: { started_at: "2026-12-01T08:00:00Z" } }, new Map())[0], a, "a step whose timer runs gives way");
});

check("F12: a press that takes Next up's step away shows the step Inbox lists first, also over a step opened before (NEXT-54)", () => {
  const step = (id, extra = {}) => ({ id, queued_at: "2026-12-01T08:00:00Z", ...extra });
  const [a, b, c, d] = [1, 2, 3, 4];
  const cases = [["nothing", {}, new Map()], ["a draft", {}, new Map([[`msg:step:${a}`, "Half a reply"]])],
    ["a paused timer", { timer: { started_at: null } }, new Map()],
    ["a running timer", { timer: { started_at: "2026-12-01T09:00:00Z" } }, new Map()]];
  for (const [what, aExtra, drafts] of cases) {
    // The user opened A at the top, then picked B lower down and sent on it, which took B off Inbox.
    const ui = { next: step(b), removedByUser: new Map([[b, Date.now()]]), placed: new Map([[a, 0]]), drafts,
      order: [a, b, c, d], holdAsks: new Map() };
    const w = world({ ui });
    w.run("const STEP_LISTS = [\"queue\", \"ready_next\", \"snoozed\", \"with_agents\"];");
    w.run(part("app.js", "function releasePlaces(state", "\n}\n") + "\n}\n");
    w.run(part("app.js", "function timerRuns(step)", "// The words of a step that the user reads."));
    w.run(part("app.js", "function hasDraft(stepId)", "// A step that holds words the user wrote"));
    w.run(part("app.js", "function shownOrder(queue)", "function displayedQueue(queue)"));
    w.run(`function afterPress(state) {\n${part("app.js", "  const took = ui.next && ui.removedByUser", "  keepLeftSteps(state);")}}`);
    w.context.state = { queue: [step(c), step(a, aExtra), step(d)], ready_next: [], snoozed: [], with_agents: [] };
    w.run("afterPress(state); placeSteps(state.queue)");
    assert.deepEqual(w.run("shownOrder(state.queue)"), [c, a, d], `A holding ${what} keeps Next up over Inbox's first step`);
  }
});

// The card's choice of a picked task the page does not hold, as renderSelected makes it: the task it keeps, or null
// once it dropped the selection for the queue's first step.
function unarchiveWorld(answer, toast = noop) {
  const archived = { id: 7, title: "Shelve the old draft", stage: "build", action: "archived", closed_at: "2026-11-01T10:00:00Z" };
  let selected = 7;
  const w = world({ ui: { state: { items: [], closed_recently: { items: [] } }, mentionedClosed: new Map([[7, archived]]),
    closedLookups: new Map(), openedHidden: new Set() },
    patchItem: async () => true, nextState: async () => {}, refresh: () => {}, closedTask: () => answer instanceof Promise ? answer : Promise.resolve(answer), toast,
    selectedItem: () => selected, dropSelection: () => { selected = null; }, stepOfItem: () => null });
  w.run(part("sidebar.js", "function closedEntry(state, itemId)", "// After the user answers"));
  w.run(`function cardItem(state, lists) {\n${part("sidebar.js", "  let itemId = selectedItem();", "  const warnings = warningList(state);")}\n  return itemId;\n}`);
  w.run("function render() { cardItem(ui.state, null); }");
  w.run(part("app.js", "async function unarchiveClosed(entry)", "// What a session holding"));
  return { w, archived, selected: () => selected };
}
const settle = async () => { for (let n = 0; n < 10; n++) await tick(); };

check("F10: Unarchive whose next refresh fails keeps the task on the card until a state holds it", async () => {
  // The closed work no longer has the task once it is open again.
  const { w, archived, selected } = unarchiveWorld(null);
  await w.run("unarchiveClosed(ui.mentionedClosed.get(7))");
  await settle();
  w.run("render()");
  await settle();
  assert.equal(selected(), 7, "the card drops the task for the queue after a failed refresh");
  assert.equal(w.run("closedEntry(ui.state, 7)"), archived, "the card loses the task's copy before a state holds it");
  w.run(part("app.js", "function forgetListedMentions(state)", "// Unarchive on a closed task's row."));
  w.run("ui.state = { items: [{ id: 7, title: 'Shelve the old draft' }], closed_recently: { items: [] } }; forgetListedMentions(ui.state); render();");
  assert.equal(w.run("ui.mentionedClosed.has(7)"), false, "the archived copy outlives the state that holds the task");
  assert.equal(selected(), 7);
});

check("F10: Unarchive on a task done before this week shows it done from the closed work", async () => {
  const done = { id: 7, title: "Shelve the old draft", stage: "done", action: "stage done", closed_at: "2026-11-01T10:00:00Z" };
  const { w, selected } = unarchiveWorld(done);
  await w.run("unarchiveClosed(ui.mentionedClosed.get(7))");
  await settle();
  assert.equal(selected(), 7);
  assert.equal(w.run("closedEntry(ui.state, 7)"), done, "the card keeps the archived copy of a task done before this week");
  assert.equal(w.run("ui.openedHidden.has(7)"), true, "the page does not ask the next state for the whole task");
});

check("F10: a lookup that fails after a state holds the task again shows no error", async () => {
  let fail;
  const toasts = [];
  const { w, selected } = unarchiveWorld(new Promise((_, reject) => { fail = reject; }), (text) => toasts.push(text));
  await w.run("unarchiveClosed(ui.mentionedClosed.get(7))");
  w.run(part("app.js", "function forgetListedMentions(state)", "// Unarchive on a closed task's row."));
  w.run("ui.state = { items: [{ id: 7, title: 'Shelve the old draft' }], closed_recently: { items: [] } }; forgetListedMentions(ui.state); render();");
  fail(new Error("offline"));
  await settle();
  assert.deepEqual(toasts, [], "a lookup the page no longer waits for shows its error");
  assert.equal(selected(), 7);
});

check("the saved page reads as last known once it has shown for OFFLINE_NOTE_MS, and stops when Cockpit answers", () => {
  let clock = 0;
  const w = world({ performance: { now: () => clock }, when: (date) => `at ${date.toISOString()}`, navigator: { onLine: true } });
  w.run(part("app.js", "const OFFLINE_NOTE_MS", "// A saved page that has lasted OFFLINE_NOTE_MS"));
  w.run(part("app.js", "function lastKnown()", "// A saved copy carries"));
  w.run(`var ui = { state: { now: "2026-03-02T09:30:00Z" }, savedState: true, error: SAVED_PAGE_NOTE, lastOk: null, outOfTouchSince: null };`);
  assert.equal(w.run("lastKnown()"), null, "the saved page's first moment reads as live");
  clock = 1999;
  assert.equal(w.run("lastKnown()"), null);
  clock = 2000;
  assert.equal(w.run("lastKnown()"), "at 2026-03-02T09:30:00.000Z", "a saved page still showing reads as when it was saved");
  w.run(`ui.savedState = false; ui.error = ""; ui.lastOk = new Date("2026-03-02T10:00:00Z");`);
  assert.equal(w.run("lastKnown()"), null, "a fresh state reads as live");
  w.run("ui.savedState = true;");
  clock = 3000;
  assert.equal(w.run("lastKnown()"), null, "a saved page shown again waits OFFLINE_NOTE_MS again");
});

check("a text cut just after the first half of an emoji drops that half", () => {
  for (const [file, from, to] of [
    ["app.js", "function clip(text, length)", "// The parts of a line"],
    ["feedback.js", "  function clip(text, length)", "  // The page's own toast"],
    ["page-comments.js", "  const clip = (text, length)", "  const isText ="],
  ]) {
    const w = world();
    w.run(part(file, from, to));
    assert.equal(w.run(`clip(${JSON.stringify(`${"a".repeat(598)}😀 and more`)}, 600)`), `${"a".repeat(598)}…`, `${file} keeps half an emoji`);
  }
});

(async () => {
  const failures = [];
  for (const [name, body] of tests) {
    try { await body(); console.log(`PASS ${name}`); }
    catch (error) { failures.push(name); console.error(`FAIL ${name}: ${error.stack}`); }
  }
  assert.deepEqual(failures, []);
})().catch((error) => { console.error(error); process.exitCode = 1; });
