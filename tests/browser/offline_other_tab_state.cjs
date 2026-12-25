// Saves from another tab and failed saves, using the real offline.js: a hidden tab reads another tab's saves once
// when shown, many notices make one read, and a failed read or board save is reported once with no unhandled rejection.
// A page in the back-forward cache stops listening, as a notice would make Chrome drop it, and back from the cache
// reads what it missed.
// node tests/browser/offline_other_tab_state.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const owner = "a".repeat(64), until = Math.floor(Date.now() / 1000) + 3600;
const tick = () => new Promise((resolve) => setImmediate(resolve));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

const stores = { reads: new Map([["/api/state", { path: "/api/state", data: { items: [] }, savedAt: Date.now() }]]), writes: new Map() };
const calls = { getAll: 0 }, logged = [], rejections = [], dispatched = [];
let failGetAll = false, failPut = false, failOpen = false, gate = null;
process.on("unhandledRejection", (reason) => rejections.push(reason));
function request(run, fail, wait = null) {
  const req = {};
  const result = wait && run();
  (wait || Promise.resolve()).then(() => setImmediate(() => {
    if (wait) { req.result = result; req.onsuccess?.({ target: req }); return; }
    if (fail) { req.error = new Error("The transaction was aborted, so the request cannot be fulfilled."); req.onerror?.({ target: req }); return; }
    req.result = run(); req.onsuccess?.({ target: req });
  }));
  return req;
}
const database = {
  transaction() {
    let aborted = false;
    const tx = { objectStore: (name) => ({
      getAll: () => { calls.getAll++; return request(() => [...stores[name].values()].map((entry) => structuredClone(entry)), failGetAll, gate); },
      count: () => request(() => stores[name].size),
      get: (id) => request(() => stores[name].get(id)),
      put: (entry) => {
        if (failPut) { aborted = true; tx.error = new Error("Transaction timed out due to inactivity."); return request(() => null); }
        return request(() => stores[name].set(entry.path || entry.id, entry));
      },
      delete: (id) => request(() => stores[name].delete(id)),
    }) };
    setImmediate(() => setImmediate(() => setImmediate(() => (aborted ? tx.onabort?.() : tx.oncomplete?.()))));
    return tx;
  },
  close() {},
};
const documentListeners = {};
const document = {
  hidden: false,
  documentElement: { dataset: { offlineUser: owner, offlineUntil: String(until) } }, readyState: "complete", querySelector: () => null,
  addEventListener(type, listener) { (documentListeners[type] ||= []).push(listener); }, dispatchEvent() {},
};
let channel = null;
class BroadcastChannel { constructor() { channel = this; } postMessage() {} close() { this.closed = true; } }
const storage = new Map();
let windowListeners = {};
const fire = async (type, persisted) => { for (const listener of windowListeners[type] || []) listener({ persisted }); await settle(); };
const load = () => {
  windowListeners = {};
  const context = vm.createContext({
    document, navigator: { onLine: true }, location: { origin: "https://cockpit.test", href: "https://cockpit.test/" },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, String(value)), removeItem: (key) => storage.delete(key) },
    indexedDB: { open: () => request(() => database, failOpen), deleteDatabase: () => request(() => null) },
    async fetch() { return Response.json({ user: owner, until }); },
    addEventListener(type, listener) { (windowListeners[type] ||= []).push(listener); }, dispatchEvent: (event) => dispatched.push(event), BroadcastChannel,
    setTimeout, clearTimeout, setInterval() {},
    AbortController, AbortSignal, CustomEvent: class { constructor(type, init) { this.type = type; this.detail = init?.detail; } },
    Request, Response, URL, Headers, structuredClone, console,
    logError: (place, error) => logged.push({ place, message: error.message }),
  });
  context.window = context;
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/offline.js"), "utf8"), context);
  return context.CockpitOffline;
};
const offline = load();
const notice = (sent) => channel.onmessage({ data: { user: owner, until, scope: `${owner}-${until}`, kind: "changed", sent } });
const sentIds = () => dispatched.filter((event) => event.type === "cockpit:offline-sent").map((event) => event.detail.id);
const show = async (hidden) => { document.hidden = hidden; for (const listener of documentListeners.visibilitychange || []) listener(); await settle(); };

(async () => {
  await offline.ready;
  await settle();
  assert.ok(channel?.onmessage, "the page listens to other tabs");

  await show(true);
  let before = calls.getAll;
  for (let i = 0; i < 26; i++) notice();
  await settle();
  assert.equal(calls.getAll, before, "a hidden tab leaves another tab's saves in storage");
  await show(false);
  assert.equal(calls.getAll - before, 2, "showing the tab reads both stores once for all 26 notices");
  console.log("PASS A hidden tab reads another tab's saves once, when it is shown");

  await show(true);
  notice({ id: 1, path: "/api/part/edit" }); notice(); notice({ id: 2, path: "/api/part/edit" });
  await settle();
  assert.deepEqual(sentIds(), [], "a hidden tab holds the news of edits Cockpit took");
  await show(false);
  assert.deepEqual(sentIds(), [1, 2], "once shown, the tab passes on each edit another tab sent, after reading");
  console.log("PASS A hidden tab passes on each edit another tab sent, once it is shown");

  before = calls.getAll;
  for (let i = 0; i < 26; i++) notice();
  await settle();
  assert.ok(calls.getAll - before <= 4, `26 notices in a shown tab make at most two reads, made ${(calls.getAll - before) / 2}`);
  console.log("PASS Notices that arrive during a read make one more read, not one each");

  // A read in progress took the store as it was; a notice that arrives meanwhile makes one more read.
  let release;
  gate = new Promise((resolve) => { release = resolve; });
  notice();
  await settle();
  stores.reads.set("/api/state", { path: "/api/state", data: { items: [{ id: 9 }] }, savedAt: Date.now() });
  notice();
  gate = null; release();
  await settle();
  assert.deepEqual((await offline.peek("/api/state")).data.items.map((item) => item.id), [9], "the notice during a read brings the newer save");
  console.log("PASS A save another tab makes during a read is read right after it");

  // A read sent before another tab saved, that comes back after, has the older data: the other tab's copy stays.
  let answer;
  const slow = offline.readFresh("/api/state", () => new Promise((resolve) => { answer = resolve; }));
  await new Promise((resolve) => setTimeout(resolve, 5));
  stores.reads.set("/api/state", { path: "/api/state", data: { items: [{ id: 10 }] }, savedAt: Date.now() });
  await new Promise((resolve) => setTimeout(resolve, 5));
  answer({ items: [{ id: 3 }] });
  await slow;
  assert.deepEqual(stores.reads.get("/api/state").data.items.map((item) => item.id), [10], "the read sent earlier leaves the newer save in storage");
  console.log("PASS A read sent before another tab's save leaves that save in place");

  failGetAll = true;
  for (let i = 0; i < 5; i++) notice();
  await settle();
  failGetAll = false;
  assert.deepEqual(logged.map((entry) => entry.place), ["reading data another tab saved on this device"], "a failed read is reported once");
  assert.equal(rejections.length, 0, "a failed read leaves no unhandled rejection");
  assert.ok(offline.status().error, "a failed read shows the storage warning");
  before = calls.getAll;
  await show(true); await show(false);
  assert.equal(calls.getAll - before, 2, "the next time the tab is shown it reads again");
  assert.equal(offline.status().error, null, "the read that works clears the storage warning");
  console.log("PASS A failed read is reported once, tried again when the tab is next shown, and its warning then clears");

  logged.length = 0;
  failPut = true;
  await assert.rejects(offline.save("/api/state", { items: [{ id: 1 }] }, Date.now()), /timed out/);
  failPut = false;
  assert.deepEqual(logged.map((entry) => entry.place), ["saving the offline board"], "a failed board save is reported once, under its own name");
  assert.equal(rejections.length, 0);
  console.log("PASS A failed board save is reported once as saving the offline board");

  failGetAll = true;
  notice();
  await settle();
  failGetAll = false;
  failPut = true;
  await assert.rejects(offline.save("/api/state", { items: [{ id: 2 }] }, Date.now()), /timed out/);
  failPut = false;
  await show(true); await show(false);
  assert.match(offline.status().error || "", /timed out/, "a read that works leaves a later save's warning showing");
  console.log("PASS A read that works clears only its own warning");

  const listening = channel;
  await fire("pagehide", true);
  assert.ok(listening.closed, "a page going into the back-forward cache stops listening to other tabs");
  before = calls.getAll;
  await fire("pageshow", true);
  assert.ok(channel !== listening && !channel.closed, "back from the cache the page listens again");
  assert.equal(calls.getAll - before, 2, "back from the cache the page reads other tabs' saves once");
  assert.equal(offline.status().stopped, false);
  await fire("pagehide", false);
  assert.ok(!channel.closed, "a page that is unloaded rather than cached keeps its channel to the end");
  console.log("PASS A page in the back-forward cache stops listening, and back from it reads what other tabs saved");

  await show(true);
  notice({ id: 7, path: "/api/part/edit" });
  await offline.forget();
  await show(false);
  assert.ok(!sentIds().includes(7), "after sign-out the tab drops news of edits another tab sent");
  console.log("PASS After sign-out a hidden tab passes on no edits when shown");

  // Another sign-in while the page was in the cache took this sign-in's place on the device; the page missed its notice.
  const cached = load();
  await cached.ready;
  await settle();
  assert.equal(cached.status().stopped, false);
  await fire("pagehide", true);
  storage.set("cockpit.offline-owner", `${"b".repeat(64)}-${until}`);
  await fire("pageshow", true);
  assert.equal(cached.status().stopped, true, "back from the cache, a page whose sign-in another took over clears its copy");
  console.log("PASS Back from the cache, a page whose sign-in was replaced meanwhile clears its copy");

  // A page whose storage failed after it took the device still learns, back from the cache, of a sign-out meanwhile.
  failOpen = true;
  storage.clear();
  const broken = load();
  await broken.ready;
  await settle();
  failOpen = false;
  assert.equal(broken.status().stopped, true);
  await fire("pagehide", true);
  await fire("pageshow", true);
  const cleared = () => dispatched.filter((event) => event.type === "cockpit:offline-cleared" && event.detail.scope === `${owner}-${until}`).length;
  const clearedBefore = cleared();
  await fire("pagehide", true);
  storage.delete("cockpit.offline-owner");
  await fire("pageshow", true);
  assert.equal(cleared() - clearedBefore, 1, "back from the cache, a page with failed storage whose sign-in ended locks");
  console.log("PASS Back from the cache, a page whose storage failed locks after a sign-out meanwhile");

  // A sign-out whose storage deletion did not finish leaves the device's owner in place, and records the ended sign-in.
  storage.clear();
  const kept = load();
  await kept.ready;
  await settle();
  assert.equal(kept.status().stopped, false);
  await fire("pagehide", true);
  storage.set("cockpit.offline-ended", `${owner}-${until}`);
  assert.equal(storage.get("cockpit.offline-owner"), `${owner}-${until}`);
  await fire("pageshow", true);
  assert.equal(kept.status().stopped, true, "back from the cache, a page whose sign-out left the owner in place kept its copy");
  console.log("PASS Back from the cache, a page locks after a sign-out that left the device's owner in place");
})().catch((error) => { console.error(error); process.exitCode = 1; });
