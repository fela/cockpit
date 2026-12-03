"use strict";
// A page without a sign-in (the demo) stays open and leaves sign-out to its form; a signed-in page whose sign-in ran
// out still locks, and a signed-in page clears its copy before signing out.
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/offline.js"), "utf8");

function page(dataset) {
  const events = [], ticks = [], listeners = {};
  const storage = new Map();
  const context = vm.createContext({
    document: { documentElement: { dataset }, readyState: "complete", querySelector: () => null, addEventListener() {} },
    navigator: { onLine: true }, location: { origin: "https://cockpit.test", href: "https://cockpit.test/", assign() {} },
    localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    indexedDB: { open() { throw new Error("No page here may open a database"); }, deleteDatabase() { throw new Error("No page here may delete a database"); } },
    BroadcastChannel: class { postMessage() {} },
    fetch: async () => Response.json({}), addEventListener: (type, fn) => (listeners[type] ||= []).push(fn), dispatchEvent: (event) => events.push(event.type),
    setTimeout, clearTimeout, setInterval: (fn) => ticks.push(fn), AbortController, CustomEvent, Request, Response, URL, Headers,
    structuredClone, crypto: require("node:crypto").webcrypto, console,
  });
  context.window = context;
  vm.runInContext(source, context);
  const signOut = () => {
    let prevented = false;
    const event = { target: { getAttribute: () => "/auth/sign-out" }, preventDefault: () => { prevented = true; }, stopImmediatePropagation() {} };
    (listeners.submit || []).forEach((fn) => fn(event));
    return prevented;
  };
  return { offline: context.CockpitOffline, events, signOut, tick: () => ticks.forEach((fn) => fn()) };
}

(async () => {
  const unsigned = page({});
  await unsigned.offline.ready;
  assert.equal(await unsigned.offline.peek("/api/state"), null);
  unsigned.tick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(!unsigned.events.includes("cockpit:offline-cleared"), "a page without a sign-in must not lock");
  assert.equal(unsigned.signOut(), false, "a page without a sign-in leaves sign-out to its form");
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.ok(!unsigned.events.includes("cockpit:offline-cleared"), "signing out of a page without a sign-in must not lock");

  const ended = page({ offlineUser: "a".repeat(64), offlineUntil: String(Math.floor(Date.now() / 1000) - 60) });
  await ended.offline.ready;
  assert.equal(await ended.offline.peek("/api/state"), null);
  assert.ok(ended.events.includes("cockpit:offline-cleared"), "a signed-in page whose sign-in ended must lock");

  const signed = page({ offlineUser: "b".repeat(64), offlineUntil: String(Math.floor(Date.now() / 1000) + 3600) });
  await signed.offline.ready;
  assert.equal(signed.signOut(), true, "a signed-in page signs out through its own handler");
  await new Promise((resolve) => setTimeout(resolve, 20));
  assert.ok(signed.events.includes("cockpit:offline-cleared"), "a signed-in page clears its copy when signing out");
  console.log("pass: an unsigned page stays open and signs out by its form; a signed-in page still clears and locks");
})().catch((error) => { console.error(error); process.exitCode = 1; });
