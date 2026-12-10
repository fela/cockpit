// The device copy's 15 s retry, using the real offline.js: with no edit waiting it still checks the sign-in,
// but leaves the saved board in storage, and an edit another tab queued is still sent.
// node tests/browser/offline_replay_idle_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const owner = "a".repeat(64), until = Math.floor(Date.now() / 1000) + 3600;
const tick = () => new Promise((resolve) => setImmediate(resolve));

const stores = { reads: new Map([["/api/state", { path: "/api/state", data: { items: [] }, savedAt: Date.now() }]]), writes: new Map() };
const calls = { getAll: 0, session: 0 }, sent = [];
let retry = null;
function request(run) {
  const req = {};
  setImmediate(() => { req.result = run(); req.onsuccess?.({ target: req }); });
  return req;
}
const database = {
  transaction() {
    const tx = { objectStore: (name) => ({
      getAll: () => { calls.getAll++; return request(() => [...stores[name].values()].map((entry) => structuredClone(entry))); },
      count: () => request(() => stores[name].size),
      get: (id) => request(() => stores[name].get(id)),
      put: (entry) => request(() => stores[name].set(entry.path || entry.id, entry)),
      delete: (id) => request(() => stores[name].delete(id)),
    }) };
    setImmediate(() => setImmediate(() => tx.oncomplete?.()));
    return tx;
  },
  close() {},
};
const context = vm.createContext({
  document: { documentElement: { dataset: { offlineUser: owner, offlineUntil: String(until) } }, readyState: "complete", querySelector: () => null, addEventListener() {}, dispatchEvent() {} },
  navigator: { onLine: true }, location: { origin: "https://cockpit.test", href: "https://cockpit.test/" },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  indexedDB: { open: () => request(() => database) },
  async fetch(url, options) {
    if (url === "/api/offline/session") { calls.session++; return Response.json({ user: owner, until }); }
    sent.push({ url, method: options.method });
    return Response.json({ ok: true });
  },
  addEventListener() {}, dispatchEvent() {},
  setTimeout, clearTimeout, setInterval: (callback, ms) => { if (ms === 15000) retry = callback; },
  AbortController, AbortSignal, CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
  Request, Response, URL, Headers, structuredClone, console,
});
context.window = context;
vm.runInContext(fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/offline.js"), "utf8"), context);
const offline = context.CockpitOffline;

async function retryOnce() {
  retry();
  for (let i = 0; i < 20; i++) await tick();
}

(async () => {
  await offline.ready;
  assert.equal(typeof retry, "function", "the page retries every 15 s");
  const startup = calls.getAll;
  for (let i = 0; i < 40; i++) await retryOnce();
  assert.equal(calls.session, 40, "each retry still checks the sign-in");
  assert.equal(calls.getAll - startup, 0, `ten idle minutes must not reload the saved board, reloaded ${calls.getAll - startup} stores`);
  assert.equal(sent.length, 0);
  console.log("PASS An empty queue checks the sign-in every 15 s and leaves the saved board in storage");

  // Another tab queued an edit and its notice never arrived: the next retry still finds and sends it.
  stores.writes.set("edit-1", { id: "edit-1", order: 1, path: "/api/items/1/done", body: {}, originalPath: "/api/items/1/done", originalBody: {}, at: Date.now(), error: null });
  await retryOnce();
  assert.deepEqual(sent, [{ url: "/api/items/1/done", method: "POST" }], "an edit queued by another tab is sent on the next retry");
  assert.equal(stores.writes.size, 0, "the sent edit leaves the queue");
  assert.equal(offline.status().pending, 0);
  console.log("PASS An edit another tab queued is still sent on the next retry");

  // Another tab sent this tab's known edit and its notice never arrived: the retry reloads and sends nothing.
  stores.writes.set("edit-2", { id: "edit-2", order: 2, path: "/api/items/2/done", body: {}, originalPath: "/api/items/2/done", originalBody: {}, at: Date.now(), error: "refused" });
  await retryOnce();
  assert.equal(offline.status().refused, 1, "the refused edit shows in this tab");
  stores.writes.clear();
  const before = calls.getAll;
  await retryOnce();
  assert.ok(calls.getAll > before, "an edit this tab still holds makes the retry read the queue again");
  assert.equal(offline.status().refused, 0, "an edit another tab cleared leaves this tab too");
  assert.equal(sent.length, 1);
  console.log("PASS An edit cleared in another tab leaves this tab on the next retry");
})().catch((error) => { console.error(error); process.exitCode = 1; });
