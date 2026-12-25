"use strict";

// The flashcards part's first script (Part.first_scripts), which every Cockpit page runs before its own: the Cards
// page's place in the command menu with its G F key (keyboard.js), its link after Pages in the brand
// menu and the page tabs, and the flashcard writes that wait in the offline outbox until Cockpit takes them
// (errors.js), in one order, since a rating's state builds on the one before it.
window.cockpitPartPages = [...(window.cockpitPartPages || []),
  { path: "/cards", title: "Cards", key: "f", words: "flashcards decks review", mark: "stack",
    about: "Every flashcard by deck, and which come less often", click: "Cards tab" }];
window.cockpitPartActions = [...(window.cockpitPartActions || []),
  { method: "POST", path: /^\/api\/flashcards\/(?:review|change|undo-review|seed|drop|status|snooze|snooze-deck|snooze-tag|no-mic|end-hold)$/, resource: () => "flashcards" },
  { method: "PUT", path: /^\/api\/flashcards\/(?:settings|less)$/, resource: () => "flashcards" }];

// Once the page is parsed and before its deferred scripts run, so they find the links as if the page had them.
document.addEventListener("readystatechange", () => {
  if (document.readyState !== "interactive") return;
  for (const list of document.querySelectorAll(".brand-menu .menu-list, .page-tabs")) {
    const after = list.querySelector(':scope > a[href="/pages"]');
    if (!after || list.querySelector(':scope > a[href="/cards"]')) continue;
    const link = document.createElement("a");
    if (after.className) link.className = after.className;
    link.href = "/cards";
    if (list.matches(".menu-list")) {
      const label = document.createElement("span");
      label.className = "menu-label";
      label.append(Icons.icon("stack"), "Cards");
      link.append(label);
    } else {
      link.textContent = "Cards";
    }
    after.after(link);
  }
});
