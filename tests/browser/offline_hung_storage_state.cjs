// Run with node tests/browser/offline_hung_storage_state.cjs.
//
// A browser can leave the open of this device's storage unanswered for a whole visit: no success, no error. Run on
// offline.js with simulated browser state and a registered part whose reads and edits live under /api/example/:
// - with the open unanswered, a save of anything else (a step's action) is told at once to go to Cockpit, while
//   an edit and a read of the registered part wait for the storage;
// - once the start-up deadline passes, the store stops with one logged error, and the waiting edit and read go to
//   Cockpit;
// - a storage that opens after the deadline is closed again, and nothing is read from it;
// - a storage that opens in time starts as before, with what it held, and logs nothing when the deadline time comes;
// - Sign out after a failed start deletes this sign-in's storage on the device, and goes on with one logged error
//   when the browser leaves that deletion unanswered too, keeping the owner mark so a later start deletes it.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/offline.js"), "utf8");
const owner = "a".repeat(64);
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const settledWithin = (promise, ms) => Promise.race([promise.then((value) => ({ value })), new Promise((resolve) => setTimeout(resolve, ms, null))]);

// A page whose storage answers only when the test says so. Timers of a second or more wait for `pass()`.
function page() {
  const until = Math.floor(Date.now() / 1000) + 3600;
  const storage = new Map(), errors = [], long = [], opens = [], deletes = [];
  const context = vm.createContext({
    document: { documentElement: { dataset: { offlineUser: owner, offlineUntil: String(until) } }, readyState: "complete", querySelector: () => null, addEventListener() {}, dispatchEvent() {} },
    navigator: { onLine: true }, location: { origin: "https://cockpit.test", href: "https://cockpit.test/" },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    indexedDB: { open() { const request = {}; opens.push(request); return request; }, deleteDatabase(name) { const request = { name }; deletes.push(request); return request; } },
    BroadcastChannel: class { postMessage() {} },
    fetch: () => new Promise(() => {}), addEventListener() {}, dispatchEvent() {},
    setTimeout: (run, ms, ...rest) => {
      if (ms < 1000) return setTimeout(run, ms, ...rest);
      const timer = { run: () => run(...rest), cleared: false };
      long.push(timer);
      return timer;
    },
    clearTimeout: (timer) => { if (timer && typeof timer === "object" && "cleared" in timer) timer.cleared = true; else clearTimeout(timer); },
    setInterval() {}, AbortController, CustomEvent, Request, Response, URL, Headers,
    structuredClone, crypto: require("node:crypto").webcrypto, console,
    logError: (what, error) => errors.push(`${what}: ${error.message}`),
  });
  context.window = context;
  vm.runInContext(source, context);
  context.CockpitOffline.register({
    name: "Example", root: "/api/example/", send: "/api/example/offline", label: () => "example",
    saves: (pathname) => pathname === "/api/example/list",
    prepare: (path) => { if (path.startsWith("/api/example/")) throw new Error("this check sends no edit to a storage"); return null; },
  });
  const pass = () => { for (const timer of long.splice(0)) if (!timer.cleared) timer.run(); };
  return { store: context.CockpitOffline, errors, opens, deletes, long, pass, storage };
}

// A storage holding `reads`, counting how often it is closed.
function database(reads) {
  const answer = (result) => { const request = { result }; setTimeout(() => request.onsuccess?.()); return request; };
  const held = { closed: 0, asked: 0, close() { held.closed++; },
    transaction: (name) => ({ objectStore: () => ({ getAll: () => { held.asked++; return answer(name === "reads" ? reads : []); } }) }) };
  return held;
}

(async () => {
  {
    const { store, errors, opens, pass } = page();
    await tick();
    assert.equal(opens.length, 1, "the page did not open its storage");
    const action = await settledWithin(store.write("/api/steps/5/done", {}), 500);
    assert.deepEqual(action, { value: null }, "a step's action waited for the device's storage");
    const edit = store.write("/api/example/add", { title: "One" });
    const read = store.read("/api/example/list", async () => ({ from: "Cockpit" }));
    assert.equal(await settledWithin(edit, 200), null, "an edit of the registered part did not wait for the storage");
    assert.equal(await settledWithin(read, 200), null, "a read of the registered part did not wait for the storage");
    assert.deepEqual(errors, []);
    pass();
    assert.notEqual(await settledWithin(store.ready, 500), null, "the store's start-up did not end at its deadline");
    assert.equal(store.status().stopped, true, "the store kept waiting past the start-up deadline");
    assert.deepEqual(errors, ["saving Example data on this device: The browser's storage did not open within 10 seconds"]);
    assert.deepEqual(await settledWithin(edit, 500), { value: null }, "the waiting edit did not go to Cockpit after the deadline");
    assert.deepEqual(await settledWithin(read, 500), { value: { from: "Cockpit" } }, "the waiting read did not go to Cockpit after the deadline");
    const late = database([{ path: "/api/example/list", data: { from: "storage" }, savedAt: 1 }]);
    opens[0].result = late;
    opens[0].onsuccess();
    await tick();
    assert.equal(late.closed, 1, "the storage that opened after the deadline stayed open");
    assert.equal(late.asked, 0, "the stopped store read from the late storage");
    assert.equal(store.status().saved, false);
    assert.equal(errors.length, 1, `the late storage logged again: ${errors.slice(1)}`);
  }
  {
    const { store, errors, opens, long, pass } = page();
    await tick();
    const read = store.read("/api/example/list", () => new Promise(() => {}));
    const held = database([{ path: "/api/example/list", data: { from: "storage" }, savedAt: 1 }]);
    opens[0].result = held;
    opens[0].onsuccess();
    assert.notEqual(await settledWithin(store.ready, 500), null, "the store's start-up did not end once its storage opened");
    assert.equal(store.status().stopped, false);
    assert.deepEqual(await settledWithin(read, 500), { value: { from: "storage" } }, "the saved read did not come from the storage");
    assert.equal(long.filter((timer) => !timer.cleared).length, 0, "the start-up deadline stayed set after the storage opened");
    pass();
    await tick();
    assert.equal(store.status().stopped, false);
    assert.equal(held.closed, 0);
    assert.deepEqual(errors, []);
  }
  for (const answered of [true, false]) {
    const { store, errors, deletes, pass, storage } = page();
    await tick();
    pass();
    await settledWithin(store.ready, 500);
    assert.equal(store.status().stopped, true);
    assert.equal(storage.get("cockpit.offline-owner"), store.scope);
    const signOut = store.forget();
    await tick();
    assert.deepEqual(deletes.map((request) => request.name), [`cockpit-offline-v1-${store.scope}`], "Sign out after a failed start left this sign-in's storage on the device");
    if (answered) deletes[0].onsuccess();
    else pass();
    assert.notEqual(await settledWithin(signOut, 500), null, "Sign out waited for a deletion the browser left unanswered");
    assert.equal(storage.get("cockpit.offline-owner"), answered ? undefined : store.scope);
    assert.equal(errors.length, answered ? 1 : 2, `errors: ${errors}`);
    if (!answered) assert.match(errors[1], /did not delete this device's storage within 3 seconds/);
    await store.forget();
    assert.equal(deletes.length, 1, "a second forget deleted the storage again");
  }
  console.log("pass: with the storage's open unanswered a step's action goes to Cockpit at once; past the deadline the store stops with one error and the waiting edit and read go to Cockpit; a late storage is closed unread; a storage in time starts as before; Sign out after a failed start deletes the device's copy, without waiting on an unanswered deletion");
})().catch((error) => { console.error(error); process.exitCode = 1; }).finally(() => process.exit());
