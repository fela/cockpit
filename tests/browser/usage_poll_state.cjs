// The Usage page's report reads, using the page's real load loop: a minute apart while shown, none while hidden.
// node tests/browser/usage_poll_state.cjs [static source directory]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const folder = process.argv[2] || path.resolve(__dirname, "../../src/cockpit/static");
const source = fs.readFileSync(path.join(folder, "usage.js"), "utf8");
const tick = () => new Promise((resolve) => setImmediate(resolve));

function usageWorld() {
  const reads = [], timers = new Map(), listeners = {};
  let nextTimer = 1, renders = 0;
  const document = {
    hidden: false,
    querySelector: () => ({ classList: { toggle() {}, remove() {} }, querySelectorAll: () => [] }),
    addEventListener: (name, callback) => { listeners[name] = callback; },
  };
  const context = vm.createContext({
    document, POLL_MS: 60e3, COUNTING_MS: 5e3, timer: null,
    ui: { period: "week", shownPeriod: null, data: null, loads: 0, lineOn: false },
    api: (url) => new Promise((resolve) => reads.push({ url, resolve })),
    render: () => { renders++; }, fill() {}, showBanners() {}, logError() {},
    Loading: { start() {}, stop() {}, failed() {} },
    setTimeout: (callback, ms) => { timers.set(nextTimer, { callback, ms }); return nextTimer++; },
    clearTimeout: (id) => { timers.delete(id); },
  });
  const from = source.indexOf("async function load()"), to = source.indexOf("function linkTo(", from);
  assert.ok(from >= 0 && to > from, "the load loop is present");
  vm.runInContext(source.slice(from, to), context);
  // Fires the pending poll, if any, and answers its read with a ready report.
  const elapse = async () => {
    const [id, pending] = [...timers][0] || [];
    if (!pending) return null;
    timers.delete(id);
    pending.callback();
    reads.at(-1).resolve({ ready_at: "now" });
    await tick();
    return pending.ms;
  };
  const show = (hidden) => { document.hidden = hidden; listeners.visibilitychange?.(); };
  return { context, reads, timers, elapse, show, renders: () => renders };
}

async function main() {
  const w = usageWorld();
  w.context.load();
  w.reads[0].resolve({ ready_at: "now" });
  await tick();
  assert.equal(w.renders(), 1, "a ready report draws the page");
  assert.deepEqual([...w.timers.values()].map((t) => t.ms), [60e3], "a shown page reads again in a minute");
  assert.equal(await w.elapse(), 60e3);
  assert.equal(w.reads.length, 2, "the minute's poll reads the report");
  assert.equal(w.renders(), 2);

  w.show(true);
  for (let minute = 0; minute < 60; minute++) await w.elapse();
  assert.equal(w.reads.length, 2, `a hidden tab must read no reports in an hour, read ${w.reads.length - 2}`);

  w.show(false);
  assert.equal(w.reads.length, 3, "showing the tab again reads the report at once");
  w.reads[2].resolve({ ready_at: "now" });
  await tick();
  assert.equal(w.renders(), 3, "the read on showing draws the page");
  assert.equal(await w.elapse(), 60e3, "the minute's polls go on once shown");
  assert.equal(w.reads.length, 4);

  // A read in flight when the tab hides schedules nothing after it.
  w.context.load();
  w.show(true);
  w.reads[4].resolve({ ready_at: "now" });
  await tick();
  assert.equal(w.timers.size, 0, "a read that ends while hidden must schedule no poll");
  console.log("PASS The Usage page reads its report every minute while shown, none while hidden, and at once on showing");

  const counting = usageWorld();
  counting.context.load();
  counting.reads[0].resolve({});
  await tick();
  assert.deepEqual([...counting.timers.values()].map((t) => t.ms), [5e3], "a report still being counted is asked for again in 5 s");
  console.log("PASS A report still being counted is asked for again soon");
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
