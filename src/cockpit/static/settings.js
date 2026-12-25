"use strict";

// The Settings page (SPEC CONTROL-35): the hour the morning briefing comes and, with the weekly digest on, the
// digest's day and hour or no digest (briefing.schedule). Each change sends the whole schedule. One save is in
// flight at a time; a change made meanwhile goes out once it returns, so the page ends on what Cockpit holds after
// the last save.

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

function h(tag, props, ...children) {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "class") el.className = value;
    else if (name === "text") el.textContent = value;
    else el.setAttribute(name, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

async function api(method, path, body) {
  const options = {
    method,
    headers: body === undefined ? {} : { "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  };
  // A read waits through a restart of Cockpit; an action is sent again until Cockpit has it (CODE-5).
  const { response, data } = method === "GET" ? await readThroughRestart(path, options) : await sendAction(path, options, TRY_MS, null);
  if (response.status === 401) {
    location.href = "/auth/google";
    throw Object.assign(new Error("Signed out"), { status: 401 });
  }
  if (!response.ok) throw Object.assign(new Error(data.detail || `Cockpit answered ${response.status}`), { status: response.status });
  return data;
}

function hourPick(label) {
  return h("select", { class: "field settings-pick", "aria-label": label },
    Array.from({ length: 24 }, (_, hour) => h("option", { value: hour, text: `${String(hour).padStart(2, "0")}:00` })));
}

// A setting: what it does at the left, its controls at the right.
function row(title, about, ...controls) {
  return h("div", { class: "settings-row" },
    h("div", { class: "settings-what" }, h("h2", { text: title }), h("p", { class: "note", text: about })),
    h("div", { class: "settings-controls" }, ...controls));
}

function form(data) {
  let held = data.schedule;
  let sending = false;
  let again = false;
  const briefingHour = hourPick("Morning briefing hour");
  const digestDay = h("select", { class: "field settings-pick", "aria-label": "Weekly digest day" },
    DAYS.map((name, index) => h("option", { value: index, text: name })), h("option", { value: "", text: "No digest" }));
  const digestHour = hourPick("Weekly digest hour");
  const said = h("p", { class: "note settings-said", role: "status" });

  const show = (schedule) => {
    briefingHour.value = String(schedule.briefing_hour);
    digestDay.value = schedule.digest_day === null ? "" : String(schedule.digest_day);
    digestHour.value = String(schedule.digest_hour);
    digestHour.disabled = schedule.digest_day === null;
  };
  // With the digest off its controls are not on the page, and the schedule keeps what Cockpit holds for it.
  const chosen = () => ({
    briefing_hour: Number(briefingHour.value),
    digest_day: data.digest ? (digestDay.value === "" ? null : Number(digestDay.value)) : held.digest_day,
    digest_hour: data.digest ? Number(digestHour.value) : held.digest_hour,
  });
  async function save() {
    if (sending) {
      again = true;
      return;
    }
    sending = true;
    said.textContent = "Saving…";
    said.classList.remove("fail");
    let failed = null;
    try {
      held = (await api("PUT", "/api/settings", chosen())).schedule;
    } catch (error) {
      logError("saving the settings", error);
      failed = error;
    }
    sending = false;
    if (again) {
      again = false;
      save();
      return;
    }
    show(held);
    said.textContent = failed ? `Not saved: ${failed.message}` : "Saved";
    said.classList.toggle("fail", failed !== null);
  }

  show(held);
  for (const pick of [briefingHour, digestDay, digestHour]) pick.addEventListener("change", save);
  digestDay.addEventListener("change", () => { digestHour.disabled = digestDay.value === ""; });

  const zone = data.zone.replaceAll("_", " ");
  // The digest's wait is briefing.DIGEST_WAIT_HOURS.
  return [
    row("Morning briefing", `The hour your briefing on the team comes each day, ${zone} time.`, briefingHour),
    data.digest && row("Weekly digest",
      "The day and hour of your catch-up on the week. It waits up to four hours for that day's briefing.",
      digestDay, digestHour),
    said,
  ];
}

// The phone widget's feed (SPEC API-10). Copy prompt makes the secret link on the first press and copies a prompt
// holding it for the Claude app; Turn off ends the link for good, and the next copy makes a new one. The prompt is
// fetched inside the press, as a promise the clipboard waits on, so Safari still counts it as the user's copy. With
// sharing off, Cockpit refuses a new link, so the row offers only Turn off, for a link made before.
function widgetRow(on, sharing) {
  const said = h("p", { class: "note settings-said", role: "status" });
  const copy = h("button", { class: "button", type: "button", text: "Copy prompt" });
  copy.hidden = !sharing;
  const off = h("button", { class: "button ghost", type: "button", text: "Turn off" });
  const show = (isOn, text, failed) => {
    off.hidden = !isOn;
    said.textContent = text;
    said.classList.toggle("fail", failed);
  };
  // After a press that failed, Cockpit may still have made or ended the link (an answer lost on the way), so the row
  // shows what Cockpit holds. Unsure, it keeps Turn off, which ends a link that may work.
  const showHeld = async (text) => {
    try {
      show((await api("GET", "/api/settings")).widget, text, true);
    } catch (error) {
      logError("reading whether the widget link is on", error);
      show(true, `${text}. Cockpit did not say whether the link is on: ${error.message}`, true);
    }
  };
  // One press at a time, so a late copy cannot make a new link after Turn off.
  const busy = (yes) => { copy.disabled = yes; off.disabled = yes; };
  copy.addEventListener("click", async () => {
    busy(true);
    const made = api("POST", "/api/widget-link");
    try {
      const text = made.then(({ prompt }) => new Blob([prompt], { type: "text/plain" }));
      if (window.ClipboardItem && navigator.clipboard?.write) {
        await Promise.all([navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]), text]);
      } else {
        await navigator.clipboard.writeText(await (await text).text());
      }
      show(true, "Copied. Paste it into a new chat in the Claude app on your phone.", false);
    } catch (error) {
      logError("copying the widget prompt", error);
      // The clipboard can refuse before Cockpit answers, so the link's answer is awaited first.
      await made.catch(() => {});
      await showHeld(`Not copied: ${error.message}`);
    } finally {
      busy(false);
    }
  });
  off.addEventListener("click", async () => {
    busy(true);
    try {
      await api("DELETE", "/api/widget-link");
      show(false, "Turned off. The widget's link no longer works.", false);
    } catch (error) {
      logError("turning off the widget link", error);
      await showHeld(`Not turned off: ${error.message}`);
      if (off.hidden) show(false, "Turned off. The widget's link no longer works.", false);
    } finally {
      busy(false);
    }
  });
  show(on, "", false);
  const widget = row("Phone widget",
    "Your queue on your phone's Home Screen, through a Claude app widget. Anyone with its link sees the tasks and asks"
      + " of your first four waiting steps, and the title of every card above your queue, reminders too.",
    copy, off);
  widget.append(said);
  return widget;
}

async function load() {
  const holder = document.getElementById("settings");
  try {
    const data = await api("GET", "/api/settings");
    Loading.settle(holder);
    const widget = (data.sharing || data.widget) && widgetRow(data.widget, data.sharing);
    holder.replaceChildren(...[...form(data), widget].filter(Boolean));
    document.getElementById("banner").replaceChildren();
  } catch (error) {
    logError("loading the settings", error);
    Loading.failed(holder);
    document.getElementById("banner").replaceChildren(
      h("div", { class: "banner fail", text: `Cockpit could not load the settings: ${error.message}` }));
  }
}

load();
