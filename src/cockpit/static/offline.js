"use strict";

// A saved read is a server snapshot. Queued edits are projected over it until the server accepts them.
window.CockpitOffline = (() => {
  const user = document.documentElement.dataset.offlineUser || "";
  const until = Number(document.documentElement.dataset.offlineUntil || 0);
  const scope = `${user}-${until}`;
  const version = document.querySelector('meta[name="cockpit-version"]')?.content;
  const PREFIX = "cockpit-offline-v1-";
  const OWNER = "cockpit.offline-owner";
  // The last sign-in that ended on this device. OWNER can outlive a sign-out whose storage deletion did not finish.
  const ENDED = "cockpit.offline-ended";
  const signedOut = "cockpit.offline-sign-out";
  const FIRST_SHELL_RETRY_MS = 5000;
  const MAX_SHELL_RETRY_MS = 60000;
  // A browser can leave the open of this storage unanswered for a whole visit, with no success and no error.
  // The registered part's reads and edits wait for the start-up, so one still unanswered after this long has failed.
  const STORAGE_START_MS = 10000;
  // A deletion queued behind an open the browser never answers never finishes; Sign out goes on without it.
  const STORAGE_DELETE_MS = 3000;
  const reads = new Map(), writes = new Map(), inflight = new Map();
  const stale = new Set();
  const readGenerations = new Map(), mutations = new Map();
  const touched = (paths) => { for (const path of paths) mutations.set(path, (mutations.get(path) || 0) + 1); };
  // Tabs tell each other of saves and sign-ins on this channel. A message that reaches a page in the back-forward cache
  // makes Chrome drop it, so a page leaving for the cache stops listening, and on its return reads what it missed.
  const CHANNEL = "cockpit-offline";
  let channel = null;
  const post = (message) => {
    if (channel) { channel.postMessage(message); return; }
    if (!("BroadcastChannel" in window)) return;
    const once = new BroadcastChannel(CHANNEL);
    once.postMessage(message);
    once.close();
  };
  // A page served without a sign-in, such as the demo, has no device copy and no sign-in to run out.
  const expired = () => Boolean(user) && until * 1000 <= Date.now();
  let database = null, adapter = null, stopped = !/^[a-f0-9]{64}$/.test(user) || until * 1000 <= Date.now(), replaying = false, failure = null, sendFailure = null, shellReady = false, forgetting = false, owned = false;
  // True while the warning shown is a failed read of another tab's saves, which a read that works then clears.
  let failureIsRead = false;
  let serial = Promise.resolve();
  let saving = 0, replayAgain = false, shellPreparation = null;
  let wakeShellRetry = null;
  // The device-storage message a failed preparation reported, so a later visit to the page tries again and a success
  // clears it.
  let shellFailure = null;
  let replayAbort = null;
  let cleared = false;
  let materialized = null, changeTimer = null;
  const changedPaths = new Set();

  function key(path) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin) return null;
    if (url.pathname === "/api/state") return "/api/state";
    if (!adapter?.saves(url.pathname)) return null;
    url.searchParams.sort();
    return url.pathname + url.search;
  }

  function status() {
    const queue = [...writes.values()];
    const waiting = queue.filter((entry) => !entry.error);
    return { online: navigator.onLine, pending: waiting.length,
      waiting: waiting.map(({ id, originalPath, originalBody, at }) => ({ id, path: originalPath, body: structuredClone(originalBody), at })),
      refused: queue.filter((entry) => entry.error).length, failures: queue.filter((entry) => entry.error).map(({ id, originalPath, error }) => ({ id, label: adapter ? adapter.label(originalPath) : owner(), error })),
      error: failure, sendError: !stopped && sendFailure && waiting.some((entry) => entry.id === sendFailure.id) ? sendFailure.message : null, stale: stale.size > 0, saved: reads.size > 0, shellReady, stopped, saving, replaying };
  }
  function emit() { dispatchEvent(new CustomEvent("cockpit:offline-status", { detail: status() })); }
  function announceCleared() {
    if (cleared) return;
    cleared = true;
    const announce = () => dispatchEvent(new CustomEvent("cockpit:offline-cleared", { detail: { user, until, scope } }));
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", announce, { once: true });
    else announce();
  }
  // The registered part's name, for the messages about its data and its replies.
  const owner = () => adapter?.name || "Cockpit";
  function problem(error) { return failed(`saving ${owner()} data on this device`, error); }
  function failed(place, error) {
    failure = error?.message || String(error); failureIsRead = false;
    window.logError?.(place, error instanceof Error ? error : new Error(failure));
    emit();
    return error;
  }
  // The server's reply to a saved edit, apart from this device's storage: the edit stays queued and is sent again.
  function sendProblem(entry, error) {
    sendFailure = { id: entry.id, message: error.message };
    window.logError?.(`sending saved ${owner()} edits`, error);
    emit();
  }
  function requestResult(request) {
    return new Promise((resolve, reject) => { request.onsuccess = () => resolve(request.result); request.onerror = () => reject(request.error); });
  }
  function removeDatabase(name) {
    return new Promise((resolve, reject) => {
      const request = indexedDB.deleteDatabase(name);
      request.onsuccess = () => resolve(); request.onerror = () => reject(request.error);
      // The deletion stays pending until the other tab closes its connection, and the copy stays on the device until
      // then, so this request settles only once the browser reports the deletion done or failed.
      request.onblocked = () => {
        window.logError?.("clearing old offline storage", new Error("Another Cockpit tab must close its old storage before deletion can finish"));
      };
    });
  }
  function transaction(stores, run) {
    return new Promise((resolve, reject) => {
      const tx = database.transaction(stores, "readwrite");
      tx.oncomplete = () => resolve(); tx.onerror = tx.onabort = () => reject(tx.error || new Error("Offline storage did not save"));
      try { run(tx); } catch (error) { tx.abort(); reject(error); }
    });
  }
  function ordered() { return [...writes.values()].sort((a, b) => a.order - b.order); }
  function projected() {
    if (materialized) return materialized;
    // The adapter clones only the records it changes; peek and events clone at the caller boundary.
    const view = new Map([...reads].map(([path, entry]) => [path, entry.data]));
    if (adapter) for (const entry of ordered()) {
      try {
        const result = adapter.prepare(entry.originalPath, structuredClone(entry.originalBody), view, entry.at);
        if (result) for (const [path, data] of result.reads) view.set(path, data);
      } catch (error) {
        // A fresh read in any tab can drop the record an edit needs while the server decides whether to accept it.
        if (!entry.error && error?.offlineEditUnavailable !== true) problem(error);
      }
    }
    materialized = view;
    return view;
  }
  function changed(paths) {
    materialized = null;
    for (const path of paths) changedPaths.add(path);
    if (changeTimer !== null) return;
    changeTimer = setTimeout(() => {
      changeTimer = null;
      const paths = [...changedPaths]; changedPaths.clear();
      if (stopped) return;
      const view = projected();
      // A path's copy is made only when a listener reads `data`, so a poll copies just the paths that listeners read.
      for (const path of paths) if (view.has(path)) {
        let copy;
        const detail = { path, savedAt: reads.get(path)?.savedAt || Date.now(), cached: writes.size > 0 || stale.has(path),
          get data() { if (copy === undefined) copy = structuredClone(view.get(path)); return copy; } };
        dispatchEvent(new CustomEvent("cockpit:offline-update", { detail }));
      }
      document.dispatchEvent(new CustomEvent("cockpit:offline-changed", { detail: { paths } }));
      emit();
    }, 0);
  }
  function sanitize(data) {
    const clean = structuredClone(data);
    // Sign-in codes, approval payloads and remote tool arguments never become an offline snapshot.
    for (const name of ["claude_sign_ins", "codex_sign_ins", "permission_requests", "checker_refusals", "codex_requests", "moved_past", "part_warnings"]) clean[name] = [];
    clean.hub = null;
    for (const name of ["timer", "away", "input"]) clean[name] = null;
    const strip = (value) => {
      if (!value || typeof value !== "object") return;
      if (Array.isArray(value)) { for (const each of value) strip(each); return; }
      for (const name of ["signin", "permission", "command", "tool_input", "tool_use", "access_token", "refresh_token", "device_code", "user_code", "authorization", "token", "secret", "cookie"]) {
        if (name in value) value[name] = null;
      }
      for (const each of Object.values(value)) strip(each);
    };
    strip(clean);
    return clean;
  }
  async function workerMessage(message) {
    const registration = await navigator.serviceWorker.ready;
    const worker = registration.active;
    if (!worker) throw new Error("Offline shell is not ready");
    return new Promise((resolve, reject) => {
      const pipe = new MessageChannel();
      let timeout;
      const finish = (error, data) => {
        clearTimeout(timeout); pipe.port1.close();
        error ? reject(error) : resolve(data);
      };
      const waiting = () => {
        clearTimeout(timeout);
        timeout = setTimeout(() => finish(new Error("Offline shell did not finish saving")), 30000);
      };
      pipe.port1.onmessage = ({ data }) => {
        if (data.progress) { waiting(); return; }
        if (!data.error) { finish(null, data); return; }
        // Older workers omit the connection failure flag, and the earliest also omit the download flag.
        const downloadMessage = /^(?:Could not download the offline page|Could not save offline file [^:]+): (.+)$/.exec(data.error);
        const connectionFailure = data.connectionFailure ?? ["Failed to fetch", "Load failed", "NetworkError when attempting to fetch resource."]
          .includes(downloadMessage?.[1]);
        const download = data.download ?? connectionFailure;
        finish(Object.assign(new Error(data.error), { download, connectionFailure, version: data.version }), data);
      };
      waiting();
      try { worker.postMessage(message, [pipe.port2]); }
      catch (error) { finish(error); }
    });
  }
  async function outdatedShellPage() {
    if (window.pageOutdated?.()) return true;
    if (!version) return false;
    // The session check is cheap and can see a deploy before the board's first state poll comes back.
    try {
      const response = await originalFetch("/api/offline/session", {
        credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(5000),
      });
      const running = response.ok && response.headers.get("X-Cockpit-Version");
      return Boolean(running && running !== version) || Boolean(window.pageOutdated?.());
    } catch {
      return Boolean(window.pageOutdated?.());
    }
  }
  async function canPrepareShell() {
    if (stopped || !navigator.onLine || await outdatedShellPage()) return false;
    return !stopped && navigator.onLine;
  }
  function waitForShellRetry(delay) {
    return new Promise((resolve) => {
      wakeShellRetry = () => { clearTimeout(timer); wakeShellRetry = null; resolve(); };
      const timer = setTimeout(wakeShellRetry, delay);
    });
  }
  async function prepareShell() {
    if (stopped || window.pageOutdated?.() || !("serviceWorker" in navigator)) return;
    if (shellPreparation) return shellPreparation;
    shellPreparation = (async () => {
      try {
        if (!await canPrepareShell()) return;
        await navigator.serviceWorker.register("/offline-worker.js", { scope: "/", updateViaCache: "none" });
        await navigator.serviceWorker.ready;
        if (stopped || !navigator.onLine || window.pageOutdated?.()) return;
        const message = { cockpitOffline: "prepare", user, until, version, supportsProgress: true };
        const differentVersion = (result) => version && result.version && version !== result.version;
        let retriedVersion = false, retryDelay = FIRST_SHELL_RETRY_MS;
        for (;;) {
          let result;
          try { result = await workerMessage(message); }
          catch (error) {
            if (!error.download || (!error.connectionFailure && (retriedVersion || !differentVersion(error)))) throw error;
            result = error;
          }
          if (stopped) return;
          if (result.connectionFailure) {
            if (!await canPrepareShell()) return;
            if (retryDelay === FIRST_SHELL_RETRY_MS) console.warn("Retrying the offline download after a connection failure", result);
            await waitForShellRetry(retryDelay);
            if (!await canPrepareShell()) return;
            retryDelay = Math.min(retryDelay * 2, MAX_SHELL_RETRY_MS);
            continue;
          }
          if (!differentVersion(result)) {
            if (!result.skipped) {
              shellReady = true;
              if (failure === shellFailure) failure = null;
              shellFailure = null;
              emit();
            }
            return;
          }
          if (retriedVersion || !await canPrepareShell()) return;
          retriedVersion = true;
        }
      } catch (error) {
        // The server could have changed while the worker was downloading.
        if (stopped || !navigator.onLine) return;
        if (error.download && await outdatedShellPage()) return;
        if (!stopped && navigator.onLine) { problem(error); shellFailure = failure; }
      }
    })().finally(() => { shellPreparation = null; });
    return shellPreparation;
  }

  // Opens this sign-in's storage and takes what it holds. A store stopped meanwhile, by the start-up deadline or a
  // sign-out, keeps no connection and takes nothing.
  async function openStorage() {
    const opening = indexedDB.open(PREFIX + scope, 1);
    opening.onupgradeneeded = () => { opening.result.createObjectStore("reads", { keyPath: "path" }); opening.result.createObjectStore("writes", { keyPath: "id" }); };
    const opened = await requestResult(opening);
    if (stopped) { opened.close(); return; }
    database = opened;
    database.onversionchange = () => {
      database?.close(); database = null; stopped = true; reads.clear(); writes.clear(); materialized = null;
      announceCleared(); emit();
    };
    const savedReads = await requestResult(opened.transaction("reads").objectStore("reads").getAll());
    if (stopped) return;
    const savedWrites = await requestResult(opened.transaction("writes").objectStore("writes").getAll());
    if (stopped) return;
    for (const entry of savedReads) reads.set(entry.path, entry);
    for (const entry of savedWrites) writes.set(entry.id, entry);
  }
  const ready = (async () => {
    if (stopped) return;
    try {
      const old = localStorage.getItem(OWNER);
      if (old && old !== scope) {
        if (!navigator.onLine) { stopped = true; announceCleared(); emit(); return; }
        const attempt = new AbortController(), timeout = setTimeout(() => attempt.abort(), 5000);
        try {
          const response = await fetch("/api/offline/session", { credentials: "same-origin", cache: "no-store", signal: attempt.signal });
          const current = response.ok ? await response.json() : null;
          if (!current || current.user !== user || current.until !== until || current.until * 1000 <= Date.now()) {
            stopped = true; announceCleared(); emit(); return;
          }
        } finally { clearTimeout(timeout); }
        if (localStorage.getItem(OWNER) !== old) { stopped = true; announceCleared(); emit(); return; }
      }
      if (old && old !== scope) post({ user, until, scope, kind: "switch" });
      if (old && old !== scope) removeDatabase(PREFIX + old).catch(problem);
      localStorage.setItem(OWNER, scope);
      owned = true;
      let deadline;
      const late = new Promise((resolve, reject) => {
        deadline = setTimeout(() => reject(new Error(`The browser's storage did not open within ${STORAGE_START_MS / 1000} seconds`)), STORAGE_START_MS);
      });
      try { await Promise.race([openStorage(), late]); } finally { clearTimeout(deadline); }
      if (stopped) return;
      if (localStorage.getItem(signedOut)) { await finishSignOut(); return; }
      emit();
    } catch (error) {
      stopped = true;
      if (database) { database.close(); database = null; }
      problem(error);
      // A Sign out pressed offline is still owed to the server when this visit's storage fails as well. A browser
      // that refuses localStorage itself has no such marker, and the start-up failure above is already logged.
      let owed = false;
      try { owed = Boolean(localStorage.getItem(signedOut)); } catch { /* See above. */ }
      if (owed) await finishSignOut();
    }
  })();
  // Finishes a Sign out the server has not confirmed: deletes this sign-in's copy, then sends the sign-out when online.
  async function finishSignOut() {
    await forget(false);
    if (navigator.onLine) {
      try { await sendSignOut(); }
      catch { /* Keep the local sign-out marker until the server can clear the cookie. */ }
    }
    location.replace("/");
  }
  async function sendSignOut() {
    const credential = localStorage.getItem("cockpit.local-secret");
    const response = await fetch("/auth/sign-out", { method: "POST", credentials: "same-origin" });
    if (response.ok) {
      localStorage.removeItem(signedOut);
      if (localStorage.getItem("cockpit.local-secret") === credential) localStorage.removeItem("cockpit.local-secret");
    }
  }
  // A 401 or 403 can be one route's refusal, such as a write without Cockpit's own origin, while the sign-in still
  // holds. Only Cockpit's answer about the sign-in itself deletes this device's copy and the edits waiting in it.
  async function signInEnded() {
    const response = await originalFetch("/api/offline/session", { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(5000) });
    if (response.status === 401 || response.status === 403) return true;
    if (!response.ok) throw new Error(`Cockpit did not confirm this sign-in (${response.status})`);
    const current = await response.json();
    return current.user !== user || current.until !== until || current.until * 1000 <= Date.now();
  }
  async function forgetIfSignedOut() {
    if (forgetting) return;
    try { if (await signInEnded()) await forget(); }
    catch (error) { window.logError?.("checking this device's sign-in after a refusal", error); }
  }

  async function peek(path) {
    await ready;
    const normalized = key(path);
    if (expired()) { await forget(); return null; }
    if (stopped || !normalized || !reads.has(normalized)) return null;
    const entry = reads.get(normalized);
    return { data: structuredClone(projected().get(normalized)), savedAt: entry.savedAt };
  }
  // `readAt` is when the data came from Cockpit; for a read, when it was sent, since its answer may lack changes made
  // while it was on its way. The page saves its board up to 30 seconds later (UI-94), so another
  // tab may have stored a newer copy meanwhile; the check and the write share one transaction so no tab rolls it back,
  // and this tab takes that newer copy as its own. A copy dated after the device's clock was saved before the clock
  // moved back, so it is older, not newer.
  async function save(path, data, readAt) {
    await ready;
    const normalized = key(path);
    if (stopped || !normalized) return;
    try {
      if (normalized === "/api/state" && ("changes" in data || "removed" in data)) throw new Error("Offline state needs a complete snapshot");
      const entry = { path: normalized, data: normalized === "/api/state" ? sanitize(data) : structuredClone(data), savedAt: readAt };
      let newer = null;
      await transaction(["reads"], (tx) => {
        const store = tx.objectStore("reads");
        store.get(normalized).onsuccess = (event) => {
          const stored = event.target.result;
          if (stored?.savedAt > readAt && stored.savedAt <= Date.now()) newer = stored;
          else store.put(entry);
        };
      });
      if (stopped) return;
      reads.set(normalized, newer || entry); stale.delete(normalized); failure = null;
      changed([normalized]);
      if (!newer) post({ user, until, scope, kind: "changed" });
    } catch (error) { throw failed(normalized === "/api/state" ? "saving the offline board" : `saving ${owner()} data on this device`, error); }
  }
  function revalidate(path, networkFn, force) {
    const normalized = key(path);
    if (!force && inflight.has(normalized)) return inflight.get(normalized);
    const generation = (readGenerations.get(normalized) || 0) + 1;
    readGenerations.set(normalized, generation);
    const mutation = mutations.get(normalized) || 0;
    const sentAt = Date.now();
    const request = Promise.resolve().then(networkFn).then(async (data) => {
      if (stopped) throw new Error("Sign in again before reopening saved data");
      if (readGenerations.get(normalized) === generation && (mutations.get(normalized) || 0) === mutation) {
        await save(path, data, sentAt);
      } else if (force) {
        const newer = inflight.get(normalized);
        return newer && newer !== request ? newer : revalidate(path, networkFn, true);
      } else if (readGenerations.get(normalized) === generation && navigator.onLine) {
        setTimeout(() => readFresh(path, networkFn).catch(() => { stale.add(normalized); emit(); }), 0);
      }
      return (await peek(path))?.data ?? data;
    }).finally(() => { if (inflight.get(normalized) === request) inflight.delete(normalized); });
    inflight.set(normalized, request);
    return request;
  }
  async function readFresh(path, networkFn) {
    await ready;
    if (!key(path) || stopped) return networkFn();
    return revalidate(path, networkFn, true);
  }
  async function read(path, networkFn) {
    const normalized = key(path);
    const missing = () => Object.assign(new Error("Connect to Cockpit to open this view; it has not been saved on this device"), { offline: true });
    const online = () => { if (!navigator.onLine) throw missing(); return networkFn(); };
    if (!normalized || stopped) return online();
    const cached = await peek(path);
    // The store can stop while this read waits for its start-up; the read then goes to Cockpit like any later one.
    if (stopped) return online();
    if (cached) {
      stale.add(normalized); emit();
      if (navigator.onLine) revalidate(path, networkFn, false).catch((error) => { if (error.status === 401 || error.status === 403) forgetIfSignedOut(); else { stale.add(normalized); emit(); } });
      return cached.data;
    }
    if (!navigator.onLine) throw missing();
    return revalidate(path, networkFn, false);
  }
  async function write(path, body) {
    // Any other save goes to Cockpit as it is, without a wait for this device's storage.
    if (!owns(path)) return null;
    const at = Date.now();
    await ready;
    if (stopped) return null;
    saving++; emit();
    let receipt;
    const queued = serial.then(async () => {
      const id = crypto.randomUUID();
      if (stopped || at >= until * 1000) throw new Error("Sign in again before saving an offline edit");
      const result = adapter.prepare(path, structuredClone(body), projected(), at);
      if (!result) return null;
      if (result.path !== adapter.send) throw new Error("This edit requires a connection");
      const entry = { id, at, originalPath: path, originalBody: structuredClone(body), path: result.path, body: result.body, error: null };
      await transaction(["writes"], (tx) => {
        const store = tx.objectStore("writes"), request = store.getAll();
        request.onsuccess = () => { entry.order = Math.max(0, ...request.result.map((each) => each.order || 0)) + 1; store.add(entry); };
      });
      if (stopped) throw new Error("The sign-in changed before this edit finished saving");
      writes.set(id, entry); touched(result.reads.keys()); failure = null; changed([...result.reads.keys()]);
      post({ user, until, scope, kind: "changed" });
      receipt = { queued: true, action: id, at };
      return receipt;
    });
    serial = queued.catch(() => {});
    try { const result = await queued; if (result) replay(); return result; }
    catch (error) { throw problem(error); }
    finally { saving--; emit(); }
  }
  async function replay() {
    await ready;
    if (replaying) { replayAgain = true; return; }
    if (stopped || !navigator.onLine) return;
    const run = async () => {
      replaying = true;
      const abort = new AbortController();
      replayAbort = abort;
      try {
        await serial;
        let principal;
        try { principal = await fetch("/api/offline/session", { cache: "no-store", credentials: "same-origin", signal: AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]) }); }
        catch { return; }
        if (principal.status === 401 || principal.status === 403) { await forget(); return; }
        if (!principal.ok) return;
        const session = await principal.json();
        if (session.user !== user || session.until !== until || session.until * 1000 <= Date.now() || until * 1000 <= Date.now()) { await forget(); return; }
        // Counting the queue keeps an idle retry from reading the whole saved board; another tab's edit still counts.
        if (!writes.size && database && !await requestResult(database.transaction(["writes"], "readonly").objectStore("writes").count())) return;
        await reloadStorage();
        for (const entry of ordered()) {
          if (stopped || !navigator.onLine) break;
          if (entry.error) break;
          let response;
          try {
            response = await fetch(entry.path, { method: "POST", headers: { "Content-Type": "application/json", "x-cockpit-action": entry.id },
              body: JSON.stringify(entry.body), credentials: "same-origin", signal: AbortSignal.any([abort.signal, AbortSignal.timeout(30000)]) });
          } catch { break; }
          if (stopped) break;
          // A refusal that leaves the sign-in standing marks this edit refused below, like any other refusal.
          if ((response.status === 401 || response.status === 403) && await signInEnded()) { await forget(); break; }
          if (stopped) break;
          if (response.status >= 500 || [408, 424, 429].includes(response.status)) break;
          let result;
          try { result = await response.json(); }
          catch (error) {
            if (error.name === "AbortError" || error.name === "TimeoutError") break;
            if (response.ok) { sendProblem(entry, new Error(`${owner()}'s reply was incomplete; the saved edit will be checked again`, { cause: error })); break; }
            result = {};
          }
          if (response.ok && result?.ok !== true) { sendProblem(entry, new Error(`${owner()} did not confirm the saved edit; it will be checked again`)); break; }
          sendFailure = null;
          if (!response.ok) {
            entry.error = result.detail || `${owner()} refused this edit (${response.status})`;
            await transaction(["writes"], (tx) => tx.objectStore("writes").put(entry));
            writes.set(entry.id, entry); emit();
            dispatchEvent(new CustomEvent("cockpit:offline-refused", { detail: { id: entry.id, path: entry.originalPath, body: structuredClone(entry.originalBody), error: entry.error } }));
            post({ user, until, scope, kind: "changed" });
            break;
          }
          // Keep the accepted local projection until an authenticated read replaces it.
          const view = new Map([...reads].map(([path, saved]) => [path, saved.data]));
          // A newer read can lack the record the server accepted, so there may be nothing to project.
          let affected;
          try { affected = adapter?.prepare(entry.originalPath, entry.originalBody, view, entry.at)?.reads; }
          catch (error) { if (error?.offlineEditUnavailable !== true) problem(error); }
          affected ??= new Map();
          touched(affected.keys());
          await transaction(["reads", "writes"], (tx) => {
            for (const [path, data] of affected) tx.objectStore("reads").put({ path, data, savedAt: Date.now() });
            tx.objectStore("writes").delete(entry.id);
          });
          if (stopped) break;
          for (const [path, data] of affected) reads.set(path, { path, data, savedAt: Date.now() });
          writes.delete(entry.id); changed([...affected.keys()]);
          const detail = { id: entry.id, path: entry.originalPath, body: structuredClone(entry.originalBody), at: entry.at, result };
          dispatchEvent(new CustomEvent("cockpit:offline-sent", { detail }));
          post({ user, until, scope, kind: "changed", sent: detail });
        }
      } catch (error) { if (!stopped && error.name !== "AbortError" && error.name !== "TimeoutError") problem(error); }
      finally {
        if (replayAbort === abort) replayAbort = null;
        replaying = false; emit();
        if (replayAgain) { replayAgain = false; setTimeout(replay, 0); }
      }
    };
    if (navigator.locks) await navigator.locks.request(`cockpit-offline-${user}`, { ifAvailable: true }, (lock) => lock && run());
    else await run();
  }
  async function reloadStorage() {
    if (!database || stopped) return;
    await serial;
    await readStorage();
  }
  async function readStorage() {
    if (!database || stopped) return;
    const tx = database.transaction(["reads", "writes"], "readonly");
    const [savedReads, savedWrites] = await Promise.all([
      requestResult(tx.objectStore("reads").getAll()), requestResult(tx.objectStore("writes").getAll()),
    ]);
    if (stopped) return;
    reads.clear(); writes.clear();
    for (const entry of savedReads) reads.set(entry.path, entry);
    for (const entry of savedWrites) writes.set(entry.id, entry);
    materialized = null;
  }
  async function forget(broadcast = true) {
    // A storage that failed to start holds nothing in this page, but this sign-in's copy may still be on the device.
    if (forgetting || (stopped && !database && !reads.size && !writes.size && localStorage.getItem(OWNER) !== scope)) { announceCleared(); return; }
    forgetting = true;
    stopped = true; reads.clear(); writes.clear(); inflight.clear(); stale.clear(); shellReady = false;
    wakeShellRetry?.();
    replayAbort?.abort();
    materialized = null; changedPaths.clear();
    announceCleared();
    if (database) { database.close(); database = null; }
    // A full localStorage refuses the mark; the storage on the device is deleted all the same.
    try { localStorage.setItem(ENDED, scope); } catch (error) { problem(error); }
    try {
      if (user) {
        let deadline;
        const late = new Promise((resolve, reject) => {
          deadline = setTimeout(() => reject(new Error(`The browser did not delete this device's storage within ${STORAGE_DELETE_MS / 1000} seconds`)), STORAGE_DELETE_MS);
        });
        try { await Promise.race([removeDatabase(PREFIX + scope), late]); } finally { clearTimeout(deadline); }
      }
      if ("serviceWorker" in navigator && navigator.serviceWorker.controller) await workerMessage({ cockpitOffline: "forget", scope });
      if (localStorage.getItem(OWNER) === scope) localStorage.removeItem(OWNER);
    } catch (error) { problem(error); }
    if (broadcast) post({ user, until, scope, kind: "forget" });
    emit();
  }
  async function retry(id) {
    await ready;
    const entry = writes.get(id);
    if (!entry) return;
    entry.error = null;
    await transaction(["writes"], (tx) => tx.objectStore("writes").put(entry));
    emit(); replay();
  }
  async function discard(id) {
    await ready;
    await transaction(["writes"], (tx) => tx.objectStore("writes").delete(id));
    writes.delete(id); changed([...reads.keys()]); post({ user, until, scope, kind: "changed" }); replay();
  }
  // A hidden tab reads another tab's saves once it is shown, and one read covers every save made meanwhile: a tab that
  // thaws with many queued notices would otherwise start a whole-store read for each, and while frozen with those reads
  // open it blocks other tabs' saves until the browser aborts them.
  // Only one tab sends the shared queue, so each other tab learns from it which entries Cockpit took, such as an edit an
  // open view shows, once its read covers them. A refusal stays in the sending tab: its listeners act on that tab's
  // own presses.
  let otherTabChanged = false, followingOtherTab = null, sentElsewhere = [];
  function followOtherTab(sent) {
    otherTabChanged = true;
    if (sent) sentElsewhere.push(sent);
    if (document.hidden || followingOtherTab) return;
    followingOtherTab = (async () => {
      let taken = [];
      try {
        await ready;
        while (otherTabChanged) {
          // An edit being saved holds the read back, and the tab may be hidden by the time it finishes; the read
          // starts in the same step as this check.
          await serial;
          if (document.hidden) return;
          otherTabChanged = false;
          taken = sentElsewhere; sentElsewhere = [];
          await readStorage();
          if (stopped) { sentElsewhere = []; return; }
          if (failureIsRead) { failure = null; failureIsRead = false; }
          changed([...reads.keys()]);
          for (const detail of taken) dispatchEvent(new CustomEvent("cockpit:offline-sent", { detail }));
          taken = [];
        }
      } catch (error) {
        otherTabChanged = true;
        sentElsewhere = [...taken, ...sentElsewhere];
        failed("reading data another tab saved on this device", error);
        failureIsRead = true;
      } finally { followingOtherTab = null; }
    })();
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden && otherTabChanged) followOtherTab(); });
  function listen() {
    if (!("BroadcastChannel" in window)) return;
    channel = new BroadcastChannel(CHANNEL);
    channel.onmessage = async ({ data }) => {
      if (data?.kind === "switch" && data.scope !== scope) { await forget(false); return; }
      if (data?.scope !== scope) return;
      if (data?.kind === "forget") { await forget(false); return; }
      if (data?.kind === "changed") followOtherTab(data.sent);
    };
  }
  listen();
  addEventListener("pagehide", (event) => { if (event.persisted && channel) { channel.close(); channel = null; } });
  // Back from the cache: another sign-in or a sign-out meanwhile took this sign-in's place as the device's owner, which
  // also holds for a page whose storage failed after it took the device, and another tab's saves are read once.
  addEventListener("pageshow", (event) => {
    if (!event.persisted || channel) return;
    listen();
    ready.then(() => {
      if ((owned && localStorage.getItem(OWNER) !== scope) || localStorage.getItem(ENDED) === scope) return forget(false);
      if (!stopped) followOtherTab();
    }).catch(problem);
  });
  navigator.serviceWorker?.addEventListener("message", ({ data }) => { if (data?.cockpitOffline === "forgotten") forget(); });
  const originalFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const response = await originalFetch(...args);
    const url = new URL(args[0] instanceof Request ? args[0].url : args[0], location.href);
    if (url.origin === location.origin && url.pathname.startsWith("/api/")) {
      const found = response.headers.get("X-Cockpit-Offline-User");
      const lease = response.headers.get("X-Cockpit-Offline-Until");
      if ((found && found !== user) || (lease && Number(lease) !== until)) { await forget(); throw new Error("The sign-in changed. Reload Cockpit."); }
      if (response.status === 401 || response.status === 403) await forgetIfSignedOut();
    }
    return response;
  };
  addEventListener("submit", (event) => {
    if (!user || event.target.getAttribute?.("action") !== "/auth/sign-out") return;
    event.preventDefault(); event.stopImmediatePropagation();
    // A full localStorage can refuse the mark, and forget() makes room for it by removing the owner mark.
    const mark = () => { try { localStorage.setItem(signedOut, "1"); return true; } catch (error) { problem(error); return false; } };
    const marked = mark();
    forget().then(async () => {
      if (!marked) mark();
      try { await sendSignOut(); }
      catch { /* The local copy is gone; finish the cookie sign-out once connected. */ }
      location.assign("/");
    });
  }, true);
  addEventListener("online", () => { replayAbort?.abort(); replay(); prepareShell(); emit(); });
  addEventListener("offline", () => { wakeShellRetry?.(); emit(); });
  document.addEventListener("visibilitychange", () => { if (shellFailure && document.visibilityState === "visible") prepareShell(); });
  (window.leaveLoses ??= []).push(() => saving > 0);
  addEventListener("beforeunload", (event) => {
    if (saving > 0) { event.preventDefault(); event.returnValue = ""; }
  });
  addEventListener("DOMContentLoaded", () => { ready.then(() => { prepareShell(); replay(); }); });
  setInterval(() => { if (expired()) forget(); else replay(); }, 15000);
  ready.catch(problem);
  // A part of this install keeps its reads and edits on the device by registering itself before the page's first
  // read: `name` names it in messages, `label(path)` names the kind of record an edit to `path` changes, the GETs under
  // `root` are its reads, `saves(pathname)` says which of them this device keeps, `send` is the route that takes its
  // queued edits, and `prepare(path, body, reads, at)` turns an edit into `{ path: send, body, reads }`, with the reads
  // the edit changes, or into null for an edit that goes online. Expected local validation errors have
  // offlineEditUnavailable set to true. They reject new edits; already queued edits wait for the server's decision.
  function register(part) { adapter = part; ready.then(() => { changed([...reads.keys()]); replay(); }); }
  // Whether a GET is the registered part's read, which goes through read().
  const owns = (path) => Boolean(adapter && path.startsWith(adapter.root));
  return { user, until, scope, ready, read, readFresh, save, peek, cached: peek, write, replay, forget, retry, discard, status,
    register, owns };
})();
