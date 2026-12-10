"use strict";
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const owner = "a".repeat(64), until = Math.floor(Date.now() / 1000) + 3600;
const listeners = {}, documentListeners = {}, timers = new Map(), messages = [], errors = [], warnings = [], storage = new Map();
let now = 0, timerId = 0, registered = 0, outdated = false, runningVersion = "page-build", sessionLookupFails = false;
let proxyRefusals = 0, registerFails = 0;
const request = (result) => {
  const found = {};
  queueMicrotask(() => { found.result = result; found.onsuccess?.(); });
  return found;
};
const context = vm.createContext({
  document: { documentElement: { dataset: { offlineUser: owner, offlineUntil: String(until) } }, readyState: "complete", querySelector: () => ({ content: "page-build" }),
    visibilityState: "visible", addEventListener(name, fn) { documentListeners[name] = fn; } },
  navigator: { onLine: true, serviceWorker: { ready: Promise.resolve({ active: { postMessage(data, ports) { messages.push({ data, port: ports[0] }); } } }),
    async register() {
      registered++;
      if (registerFails > 0) { registerFails--; throw new Error("Failed to register a ServiceWorker: the script could not be fetched"); }
    }, addEventListener() {} } },
  location: { origin: "https://cockpit.test", href: "https://cockpit.test/" },
  localStorage: { getItem: (key) => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
  indexedDB: { open: () => request({ transaction: () => ({ objectStore: () => ({ getAll: () => request([]), count: () => request(0) }) }), close() {} }), deleteDatabase: () => request(undefined) },
  fetch: async () => {
    if (proxyRefusals > 0) {
      proxyRefusals--;
      return new Response("Proxy refused the request", { status: 403 });
    }
    if (sessionLookupFails) throw new TypeError("Failed to fetch");
    return Response.json({ user: owner, until }, { headers: { "X-Cockpit-Version": runningVersion } });
  },
  addEventListener(name, fn) { listeners[name] = fn; }, dispatchEvent() {},
  setTimeout(fn, ms) { const id = ++timerId; timers.set(id, { fn, at: now + ms }); return id; }, clearTimeout(id) { timers.delete(id); }, setInterval() {},
  MessageChannel: class { constructor() { const port = this.port1 = { closed: false, close() { this.closed = true; } }; this.port2 = { postMessage(data) { if (!port.closed) port.onmessage?.({ data }); }, owner: port }; } },
  AbortController, AbortSignal, CustomEvent, Request, Response, URL, Headers, structuredClone, crypto: require("node:crypto").webcrypto,
  console: { warn(message, error) { warnings.push({ message, error: error.message }); } },
  pageOutdated: () => outdated,
  logError(place, error) { errors.push({ place, message: error.message }); },
});
context.window = context;
vm.runInContext(fs.readFileSync(path.join(__dirname, "../../src/cockpit/static/offline.js"), "utf8"), context);
const tick = () => new Promise((resolve) => setImmediate(resolve));
function advance(ms) {
  now += ms;
  for (const [id, timer] of [...timers]) if (timer.at <= now) { timers.delete(id); timer.fn(); }
}
(async () => {
  await context.CockpitOffline.ready;
  outdated = true;
  listeners.online(); await tick();
  assert.equal(registered, 0, "A page that already knows it is stale skips preparation");
  outdated = false;
  runningVersion = "new-build";
  listeners.DOMContentLoaded(); await tick();
  assert.equal(registered, 0, "The session check finds a deploy before the first board state");
  assert.equal(messages.length, 0, "A stale tab starts no download");
  assert.equal(context.CockpitOffline.status().shellReady, false);
  assert.equal(errors.length, 0);
  for (const download of [true, undefined]) {
    runningVersion = "page-build";
    listeners.DOMContentLoaded(); await tick();
    runningVersion = "new-build";
    messages.shift().port.postMessage({ error: "Could not download the offline page: Failed to fetch", download }); await tick();
    assert.equal(errors.length, 0, "A deploy during the download skips the report even with an older worker");
  }
  assert.equal(warnings.length, 0);
  runningVersion = "page-build";
  listeners.online(); await tick();
  runningVersion = "new-build";
  messages.shift().port.postMessage({ error: "Could not store the offline page: Quota exceeded", download: false }); await tick();
  assert.match(errors.shift().message, /Quota exceeded/, "A deploy does not hide a storage failure");
  runningVersion = "page-build";
  proxyRefusals = 1;
  listeners.DOMContentLoaded(); await tick();
  assert.equal(context.CockpitOffline.status().stopped, false, "A failed optional version check cannot clear offline data");
  assert.equal(messages[0].data.version, "page-build");
  messages.shift().port.postMessage({ error: "Could not save offline file /static/app.js: HTTP 503", version: "previous-build", download: true });
  await tick();
  assert.equal(messages.length, 1, "A current tab asks again after joining an older save");
  assert.equal(context.CockpitOffline.status().shellReady, false, "An older save cannot confirm the current version");
  messages.shift().port.postMessage({ skipped: true, version: "new-build" }); await tick();
  assert.equal(messages.length, 0, "A version mismatch retries only once");
  assert.equal(errors.length, 0);
  runningVersion = "page-build";
  sessionLookupFails = true;
  registered = 0;
  listeners.online(); await tick();
  listeners.online(); listeners.online(); await tick();
  assert.equal(messages.length, 1); assert.equal(registered, 1);
  assert.equal(messages[0].data.supportsProgress, true, "The modern client opts in before accepting progress replies");
  advance(25000); messages[0].port.postMessage({ progress: true }); await tick();
  assert.equal(context.CockpitOffline.status().shellReady, false, "Progress alone cannot mark an incomplete shell ready");
  advance(25000); messages[0].port.postMessage({ progress: true }); await tick();
  assert.equal(errors.length, 0, "A preparation making progress for50s is still active");
  messages[0].port.postMessage({ ok: true }); await tick();
  assert.equal(context.CockpitOffline.status().shellReady, true); assert.equal(timers.size, 0);
  sessionLookupFails = false;
  console.log("pass: repeated online events share preparation; 50s of progress stays pending until complete without a false30s error");
  listeners.online(); await tick();
  advance(30000); await tick();
  assert.equal(errors.length, 1); assert.match(errors[0].message, /did not finish saving/);
  assert.equal(messages[1].port.owner.closed, true);
  console.log("pass: 30s without progress reports an error and closes the reply port");
  messages.length = 0;
  errors.length = 0;
  const connectionError = "Could not download the offline page: Failed to fetch";
  const timeoutError = "Could not download the offline page: signal timed out";
  for (const reply of [
    { error: connectionError, download: true, version: "page-build" },
    { error: connectionError, download: true, version: "previous-build" },
    { error: connectionError },
  ]) {
    listeners.online(); await tick();
    const reported = context.CockpitOffline.status().error;
    messages.shift().port.postMessage(reply); await tick();
    assert.match(warnings.shift()?.error ?? "", /Failed to fetch/, "A quiet retry logs the connection failure");
    assert.equal(errors.length, 0, "The first failed reply does not reach the page error log");
    assert.equal(context.CockpitOffline.status().error, reported);
    listeners.online(); await tick();
    advance(4999); await tick();
    assert.equal(messages.length, 0, "Online events share the pending retry and the retry waits for the connection");
    advance(1); await tick();
    assert.equal(messages.length, 1);
    messages.shift().port.postMessage({ ok: true }); await tick();
    assert.equal(warnings.length, 0);
    assert.equal(timers.size, 0);
    assert.equal(errors.length, 0);
  }
  listeners.online(); await tick();
  messages.shift().port.postMessage({ error: connectionError, download: true }); await tick();
  context.navigator.onLine = false;
  listeners.offline(); await tick();
  assert.equal(timers.size, 0, "Going offline cancels the wait");
  advance(5000); await tick();
  assert.equal(messages.length, 0, "The delayed retry skips a page that went offline");
  context.navigator.onLine = true;
  errors.length = 0;
  warnings.length = 0;
  const timeoutReply = { error: timeoutError, download: true, connectionFailure: true };
  listeners.online(); await tick();
  const reported = context.CockpitOffline.status().error;
  for (const delay of [5000, 10000, 20000, 40000, 60000, 60000]) {
    messages.shift().port.postMessage(timeoutReply); await tick();
    assert.equal(warnings.length, 1, "The console records the outage once");
    assert.equal(warnings[0].error, timeoutError, "The worker can identify a transport failure by type");
    assert.equal(errors.length, 0, "Transport failures keep retrying without a page error");
    assert.equal(context.CockpitOffline.status().error, reported);
    advance(delay - 1); await tick();
    assert.equal(messages.length, 0);
    advance(1); await tick();
    assert.equal(messages.length, 1);
  }
  messages.shift().port.postMessage({ ok: true }); await tick();
  assert.equal(timers.size, 0, "Success ends the retry loop");
  warnings.length = 0;
  listeners.online(); await tick();
  messages.shift().port.postMessage(timeoutReply); await tick();
  assert.equal(warnings.shift()?.error, timeoutError);
  runningVersion = "new-build";
  advance(5000); await tick();
  assert.equal(messages.length, 0, "A deploy during the wait stops the retry before the page learns it is stale");
  assert.equal(errors.length, 0);
  runningVersion = "page-build";
  listeners.online(); await tick();
  const serverError = "Could not download the offline page: HTTP 503";
  messages.shift().port.postMessage({ error: serverError, download: true, connectionFailure: false }); await tick();
  assert.equal(errors[0]?.message, serverError, "An HTTP failure has already used its worker retry");
  assert.equal(warnings.length, 0);
  assert.equal(timers.size, 0);
  console.log("pass: transport failures retry with capped backoff, pause offline, and stop on recovery or a deploy");
  errors.length = 0;
  registered = 0;
  registerFails = 1;
  listeners.online(); await tick();
  assert.equal(registered, 1);
  assert.match(errors.shift()?.message ?? "", /Failed to register/);
  assert.match(context.CockpitOffline.status().error, /Failed to register/);
  context.document.visibilityState = "hidden";
  documentListeners.visibilitychange(); await tick();
  assert.equal(registered, 1, "A hidden page waits until it is looked at again");
  context.document.visibilityState = "visible";
  documentListeners.visibilitychange(); await tick();
  assert.equal(registered, 2, "Coming back to the page tries the failed registration again");
  messages.shift().port.postMessage({ ok: true }); await tick();
  assert.equal(context.CockpitOffline.status().shellReady, true);
  assert.equal(context.CockpitOffline.status().error, null, "The success clears the failure it replaces");
  documentListeners.visibilitychange(); await tick();
  assert.equal(registered, 2, "A prepared page does not register again on each visit");
  assert.equal(errors.length, 0);
  console.log("pass: a failed registration is tried again when the page is looked at again, and success clears its message");
  listeners.online(); await tick();
  await context.CockpitOffline.forget();
  messages.shift().port.postMessage({ ok: true }); await tick();
  assert.equal(context.CockpitOffline.status().shellReady, false);
  assert.equal(context.CockpitOffline.status().stopped, true);
  assert.equal(timers.size, 0);
  console.log("pass: a late preparation reply after sign-out cannot restore shell-ready status");
})().catch((error) => { console.error(error); process.exitCode = 1; });
