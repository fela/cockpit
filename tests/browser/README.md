# Browser tests

The fixtures describe Tasks, a made-up to-do app with lists, reminders, sharing and
exports. The servers build synthetic records in temporary databases and use fake
agent sessions. `serve_preview.py` uses the same data without write delays.

## Which checks run where

`polling_load.cjs` holds board responses on a synthetic page to check that slow periodic reads pause,
explicit refreshes keep one immediate follow-up, and an old prefetched history refreshes when opened.
`polling_load_state.cjs` also checks cache aging, failed-prefetch recovery and background-tab polling without a browser.

`uv run --extra test pytest tests/test_browser_checks.py` runs these files:

- every `*_state.cjs` check in this folder.
  They run page code with simulated browser state and need no browser or server. Pytest runs them with `bun` from
  `PATH`, else `~/.bun/bin/bun`, else `node`, and skips them when it finds neither. With `node` they need Node 19
  or later: two of them use the global `CustomEvent`, which Node 18 lacks.
- `control_use_errors.cjs`, `offline_shell_deadline.cjs`, `sidebar_startup.cjs` and `timer_overlay_recovery.cjs`
  when `PLAYWRIGHT_MODULE` is set.

The other checks run by hand from the checkout, one at a time: `node tests/browser/<name>.cjs`. Each needs
Node 20 or later, Playwright and Chromium (the setup is under Keyboard navigation; every check loads Playwright
through `playwright.cjs`, and every check except `state_sync.cjs` reads `BROWSER_EXECUTABLE`).

- `icon_warming.cjs`, `local_login.cjs`, `reviewed_fixes.cjs`, `usage_tables.cjs` and `usage_day_tip.cjs` start no
  server and need nothing more.
- The others start this checkout's Cockpit on a synthetic database themselves, through `serve_preview.py`,
  `serve_keyboard.py` or `serve_slow.py`, so they also need the test virtualenv (`uv sync --extra test`).
- `feedback_waits.cjs` (Back to a page kept in the back-forward cache) and `installed_app.cjs` (installing the app)
  need the full Chromium build, which `playwright install chromium` installs beside the headless shell. They pick it
  themselves; a `BROWSER_EXECUTABLE` for them names that build (`chromium-*/chrome-linux64/chrome`), as the headless
  shell (`chromium_headless_shell-*`) has neither feature. On it `feedback_waits.cjs` stops and says so.

`shots.cjs` takes screenshots of a preview you start yourself. `work.cjs` and `machine_fixture.cjs` are helpers the
checks load.

## Work folders

Each test makes its work folder with `workFolder(prefix)` from `work.cjs`, under `$TMPDIR` (or `/tmp`). When the
test ends, after a pass, a failure, Ctrl-C or SIGTERM, everything in it goes except the screenshots (`*.png`), and the
folder goes too when it held none. The servers (`serve_slow.py`, `serve_preview.py`, `serve_keyboard.py`) stop
within a second of the process that started them ending (`parent_watch.py`), and clear what they wrote after it.
`serve_slow.py` removes its temporary database whenever it stops. A server needs its work
folder to exist when it starts, and a preview started by hand runs as long as the command that started it. A new
test uses `workFolder` too, so repeated runs leave only their screenshots.

## Reopening a finished task by message

`reopen_by_message.cjs` sends a message on a task in Finished this week at desktop light, desktop dark and phone
width, on a synthetic database through `serve_preview.py` (nothing reaches a real session), and checks the box's
hint, Busy's lit heading and rolled count, Finished's count, the notice, the row's place in Busy and the server's
state. At desktop light it also checks that a refused Send leaves the task finished with the words back in the box, and
that a Send behind a finish still on its way reaches the server after it (SPEC CONTROL-28).

## Reopen on a finished task

`reopen_control.cjs` turns on the `reopen` feature in its server's setup (`extra-setup.toml`), seeds its own finished
tasks on a synthetic database through `serve_preview.py`, and presses Reopen at desktop light, desktop dark and phone
width (SPEC CONTROL-34). It checks the key's place before Close, the notice, the server's Busy and the fixed message to
the task's session; at desktop light also an open task without the key and a task with no session landing in Waiting.

## Quotes in the reply box and in sent messages

`quote_display.cjs` checks that a quote made with Comment reads as a quote, never as ">" lines (SPEC NEXT-63), at
desktop light, desktop dark and phone width on a synthetic database through `serve_preview.py`. A sent message with a
quote must show it in the card's fold, opened by Show all and in the history without a ">". After Comment and typing,
the reply box's own letters must be transparent over a copy whose quote line has its bar, holding exactly the box's
words and wrapping to the same height. It saves screenshots of both in its work folder.

## Drafts between devices

`draft_sync.cjs` opens a laptop (1280 px, light) and a phone (390 px, dark) on a synthetic database through
`serve_preview.py`, each with its own storage, and checks that a reply box's unsent words cross between them through
Cockpit (SPEC NEXT-67). The box the user types in keeps its words; words both devices changed join, the first to reach
Cockpit first; emptying crosses; words typed offline join on reconnect; a device opened afresh shows the draft. It
takes about a minute and saves a screenshot of each device in its work folder.

## Time zone question and picker

`zone_ask.cjs` sets Cockpit to Jakarta and runs the browser in Tokyo, seen there for seven hours, on a synthetic
database through `serve_preview.py` (SPEC CONTROL-32). At desktop light it checks the question card and that Keep
removes it; at phone dark it switches through the brand menu's picker and checks the work folder's setup file. It
saves screenshots of the card and the picker.

## Vim prompt editor

`vim_editor.cjs` uses the same isolated fixture as `keyboard.cjs`, with no live data or real
agents. It covers opt-in settings, existing draft preservation, Vim motions/operators/Visual
mode, insert/normal transitions, undo/redo, search, cursor and mode preservation across
action/poll redraws, command-menu focus, Tab escape, reload and cross-tab preferences,
IME-safe sending, and dark/light/mobile layout without CSP violations or page errors.

Use the Playwright setup below, then run:

```bash
node tests/browser/vim_editor.cjs
```

`BROWSER_EXECUTABLE` also works here. The checked-in editor bundle is ready to test; after
editing its source, run `npm ci && npm run build` in `frontend/` first.

## Page review races and recovery

`reviewed_defects_state.cjs` checks pending comment deletions before Send and Add as new item, repeated Delete,
Delete retries and 404 responses, Run/Allow ordering with Take back, and retrying a failed closed-work search.
It runs without a server or account files: `node tests/browser/reviewed_defects_state.cjs`. An optional static
source directory argument runs the same checks against an earlier copy of the JavaScript.

`draft_twin_boxes_state.cjs` checks that a task's two reply boxes, in Next up and in Search, show the same draft
while one is typed in: `node tests/browser/draft_twin_boxes_state.cjs`.

`page_sharing_state.cjs` checks that two quick Add or Remove changes in a page's Share menu both keep their
effect: `node tests/browser/page_sharing_state.cjs`.

`page_review.cjs` uses the isolated keyboard fixture for these behavior cases:

- P1: queued finishes guard leaving and send the latest words.
- P2: answers wait for comment deletion and stop when deletion is refused.
- P3: warning snoozes persist (covered by `warning_snooze.cjs`).
- P4: Add more typing guards leaving until cancellation or completion.
- P5: coalesced page choices guard leaving until the latest value saves.
- P6: Take back restores unsent words in Pages after reload.
- P7: Take back uses the server's words and explains an already delivered answer.
- P8: Narrower terminates for detached selections and equal-size ancestors.
- P9: overlapping briefing loads preserve the latest article and navigation.

```bash
node tests/browser/page_review.cjs
node tests/browser/page_review_state.cjs
```

The companion state script executes the page's functions with controlled requests and DOM/storage substitutes,
so queue and recovery checks also run where the sandbox blocks Chromium. An optional static-source directory
argument runs those checks against an earlier copy of the JavaScript. The browser script accepts a case id
(for example `P6`) to run that check alone and supports `BROWSER_EXECUTABLE` as the keyboard check does.

## Keyboard navigation

`keyboard.cjs` starts its own fixture with a temporary database and fake sessions. It does
not copy live data or send messages to real agents. It checks command search, page jumps,
J/K and arrow navigation, opening/replying to rows, focus restoration, typing and IME guards,
modal isolation, invalid chords and navigation from every page.

It needs this checkout's test virtualenv and Playwright. `scripts/install-playwright.sh` installs the Playwright
version pinned in `shared-playwright/package-lock.json`, with its Chromium, once per machine in
`~/.local/share/cockpit-playwright`, where `playwright.cjs` loads it for every check. Set `PLAYWRIGHT_MODULE` to
load another Playwright instead.

```bash
scripts/install-playwright.sh
node tests/browser/keyboard.cjs
```

Set `BROWSER_EXECUTABLE` to use an existing Chromium-compatible browser instead of downloading
Chromium. Tests launch it with a separate temporary profile. On failure, the test prints focus
diagnostics and the path of a screenshot.

## State synchronization and performance

`state_sync.cjs` checks incremental state reads, missing-checkpoint recovery,
isolation from local edits, that a slow read dates its saved board by when it was sent, and enabling Vim while its bundle loads or browser
storage is blocked. `render_work_state.cjs` checks folded row construction,
usage redraw counts, clock updates and when a card's quote of the latest message goes, without a browser. `performance.cjs`
compares this checkout with a supplied baseline on the same synthetic board:
`node tests/browser/performance.cjs BASELINE_CHECKOUT OUTPUT_JSON`. It alternates
five cold loads per version and records compressed bytes, redraws and polls.

## Instant update: every control changes the page at once

`instant_update.cjs` checks that each control the user presses on the main page shows its effect before the
server answers. It starts `serve_slow.py`, which serves this checkout's Cockpit with every non-GET
`/api/` request held for 2 s, then presses each control in a headless Chromium. A control passes when
the change it should make is on the page within 1000 ms of the click: the step leaves the queue, Next
up changes, the toast appears, Update shows busy, and so on. A change that waits for the server comes
after about 2000 ms and fails. A change after 300 ms passes and its line says slow: the page's redraw on
the synthetic data takes about that long on a loaded host.

Run it from the checkout:

```
node tests/browser/instant_update.cjs
```

It prints one line per control as it goes, then a table with each control's result, the time until
the expected change showed, and the time until the first DOM change of any kind. It exits 0 when every
control passed and 1 when one failed or could not be pressed. A run takes about three minutes.

Times are wall-clock in the browser. On a busy machine (load average above about 10) a few
controls that pass at 60–200 ms can take 300–800 ms; run it again when the machine is quieter
before reading one slow control as a regression. A control that waits for the server shows
about 2000 ms whatever the load.

### What it needs

- The checkout's virtualenv (`uv sync --extra test`), which `serve_slow.py` runs in as `.venv/bin/python`.
- Node 20 or later, which the pinned Playwright needs.
- Playwright and Chromium installed as described under Keyboard navigation. Every check
  uses `BROWSER_EXECUTABLE` when it is set, and Playwright's downloaded browser otherwise.
- The harness builds a temporary database, settings, account records and rate limits
  from synthetic fixtures. Transcripts come only from the temporary work folder.
  `FakeRunner` handles delivery; the sessions on the page are fakes.

The work dir is a new `cockpit-instant-*` folder under `$TMPDIR` (or `/tmp`); the run prints its path. Only its
screenshots stay after the run (see Work folders).

### What it presses

Each run snoozes the fixture database's open steps and seeds its own items, steps and permission
requests through the agent API, so it does not depend on the initial fixture records. Its first
step starts with its timer running, as a step the user is on. The run presses:

- Resorted on that step, once an agent lowered its item's priority (the step keeps Next up until then);
- the step timer's play and pause on the card, and the
  header chip's pause;
- the priority tag;
- a one-click answer; its hand-off waits for the working fake session's turn, so Interrupt and send under
  "Agents on it"; then Take back there;
- Send from a step's reply box, then the toast's Take back while the hand-off is still on its way;
  then a check that the server has the step back within 8 s, since Take back's request goes once
  the hand-off was answered;
- Archive, then Reopen under Closed;
- Archive, then the toast's Undo while the archive is still on its way, with the same server check;
- Dismiss;
- Snooze (the first time in the menu); then, once the server has answered, a check that the step
  shows under Snoozed within 6 s (it is an error when it does not; the test then redraws the page
  itself); then Unsnooze;
- feedback on a step;
- Run on a step's command (`true`, in the work dir) and Allow on a step's permission;
- Run and Deny on a permission dialog's card;
- Add (opening the box and submitting a to-do);
- feedback mode (the button, picking a part, Send);
- Priorities: Send and Drop;
- Update board, from the command menu.

## Usage colours

`usage_colours.cjs` checks the usage display's pace colours (SPEC UI-12, UI-37, UI-57, UI-73). It starts
`serve_preview.py` (the same harness with no delay, needing the same things as above) and, in a headless
Chromium, in both themes, from the harness's `rate-limits.json`: fresh reports with the 7-day window
"under" and then "near", then a report 40 minutes old with it "over":

- each Claude account's bar is drawn in the pace's colour (`--lamp-green`, `--lamp-orange-fill`, `--lamp-red`);
- each colour meets 3:1 on the ground behind the lane (the test prints the figures);
- each family's mark sits within 6 px of its first bar, with a hairline between Claude and Codex;
- the orange fill is at least 0.085 in OKLab from the amber and from the red;
- the old report keeps its colours with the bars at 40 % strength;
- no bar changes width between the reports (UI-16);
- no page errors.

This check and `machine_lamp.cjs` use fixed machine readings for host layout. A separate
unavailable-readings case checks that the usage page renders with the host indicator absent.

```
node tests/browser/usage_colours.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## Usage page with Codex

`usage_codex.cjs` checks the Usage page with Codex beside Claude (SPEC SESSION-10). It starts `serve_preview.py`
and opens `/usage` at 1280 and 390 px in both themes, once Cockpit has counted synthetic transcripts:

- Codex's weekly meter, its chart in the last 30 days, its readout and its list under "Where it went";
- the "Of its week" column in the Codex table;
- lists padded at most 8 px and rank bars at most 3 px high;
- nothing wider than the window;
- no page errors.

```
node tests/browser/usage_codex.cjs
```

It prints one line per check and exits 0 when all passed. The test seeds two Codex session transcripts and weekly readings before startup;
it uses no installed account files.

`usage_day_tip.cjs` serves synthetic API responses and this checkout's static files through Playwright routes.
At 1280 and 390 px in both themes it checks the page order, unboxed totals, compact ranked rows, the shared
30-day time axis, hover and keyboard day figures, Left/Right/Home/End navigation, focus after redraw,
keyboard/click/touch pinning, a tooltip that stays inside the viewport, and each ranked list's All button
opening its table. It saves four page screenshots in its temporary work folder. `usage_tables.cjs` checks
the deferred tables and the Sessions list's All button.

```
node tests/browser/usage_day_tip.cjs
node tests/browser/usage_tables.cjs
```

## A weekly limit for one model

`usage_model_limits.cjs` checks a Claude account's weekly limit that counts one model's use alone, beside the week all
models share (SPEC UI-12, SESSION-10), on local accounts. It starts `serve_preview.py` and opens `/`
at 1440 px in both themes, then `/usage` at 1280 and 390 px:

- the usage display's spoken words give both figures, "personal 62% (Fable 38%)";
- the hover card names both weeks, "All models" and the model, each with its own bar and its use and reset;
- an account without such a limit keeps its one "7d" bar;
- the Usage page has one meter named for the model, after its account's own;
- nothing wider than the window;
- no page errors.

```
node tests/browser/usage_model_limits.cjs
```

It prints one line per check and exits 0 when all passed. The hover card and the Usage page's meters are saved as
`card.png`, `limits.png` and `limits-phone.png` in the work folder. It writes `model-limits.json` there once the
harness is up, since the harness empties the folder at startup.

## The hub's checks

The checks below run Cockpit with a `[hub]` table in its setup (`serve_hub.py`), whose stand-in hub (`tests/fake_hub.py`)
answers on a local port with the accounts and figures a check gives it in `hub.json`, and whose sign-ins, restarts and
tunnel check are harmless stand-in commands.

### The hub's weekly limits

`usage_hub_limits.cjs` checks the weekly limits of the CLIProxyAPI hub's accounts (SPEC UI-84). It starts
`serve_hub.py` with its stand-in hub, holding two Claude accounts with figures, a Claude account without and a
Codex account. It opens `/usage` alone at 1280 px in both themes and at 390 px, then `/` at 1440 px in both themes:

- the Usage page fits the window at each width;
- the foot shows Claude's week for all models and Codex's week, one bar per account with a figure, and none of the
  machine's own signed-in accounts;
- the foot is a link to the Usage page whose spoken words give each figure;
- the hover card names each limit once, Claude's week for all models first, then Fable's limit, Opus's week after
  Fable's allowance and Codex's week, with one line per account under it, in
  at most 250 characters, with each account's short name and plan, and inside its box;
- the page tabs have Usage and no Hub tab;
- a press opens the Usage page in the centre, whose Accounts section takes the place of the machine's own weekly
  limits and holds one row per account: its limits, or a line saying why it has none; active limits have shared column
  headings, with the explanation of Opus after Fable on its heading;
- the rows have their controls: Add account, and a ⋯ menu on each row;
- the Usage page's menu has Usage and no Hub entry;
- once the stand-in hub refuses Cockpit's key, the foot keeps its figures and gains a red sign, and the hover card
  says the hub is unreachable in one line;
- a failed refresh of the Usage page keeps the rows and says so in the hub's red line above the page, which the next
  good refresh removes;
- no page errors.

```bash
node tests/browser/usage_hub_limits.cjs
```

It prints one line per check and exits 0 when all passed. A run takes up to four minutes, since Cockpit reads the hub
again at most once a minute. The Usage page, the foot, the hover card and the foot with the hub down are saved as
`usage-1280.png`, `usage-1280-dark.png`, `usage-390.png`, `foot-*.png`, `card-*.png` and `down.png` in the work
folder.

### The hub on the Usage page

`hub_page.cjs` checks the hub's part of the Usage page (SPEC UI-85), which shows the CLIProxyAPI hub and controls it.
It starts `serve_hub.py` with a stand-in hub on a local port that holds four accounts (one working, one with a
weekly limit for one model, one resting after a limit, one turned off) and five failed requests, and opens `/usage` at
1280 px in both themes and at 390 px, where it opens the "Hub service" fold:

- the hub's status line, allowance graph and Accounts section follow the page's head, and the hub's service is a closed fold
  named "Hub service" after the usage's tables;
- every part is drawn and nothing is wider than the window, and at 390 px the Add account and ⋯ menus open inside it;
- the address `/hub` opens the Usage page;
- the menu has no Hub entry, and marks Usage as the page shown;
- one status line says the hub is up and how the accounts stand, and leads in red with a tunnel that is down or no
  Codex account working;
- each account has one unboxed row: its short name with the address on hover, its provider and plan, a lamp naming its
  working state or words for another state, the limits the provider named, requests in each ten minutes, and a ⋯ menu;
- desktop limit cells align across accounts under shared headings, ordered five hours, week, Fable and Opus after
  Fable; a countdown shows at 80 percent used or more, on a resting account too, and takes a line only then;
- old limits are dimmed and say when they were read on hover; the Opus explanation and $500 plan's Ultrafast access
  appear on their heading and plan hover text; account hover text fits two lines of 80 characters;
- request charts are 24 pixels tall and name their counts on hover and for screen readers, with a visible failed
  count when positive; state keys and ⋯ menus sit at the row's end;
- a row is as tall as its lines, 48 pixels with one, and its name, figures, chart and keys share a middle;
- a resting account says until when, with the hub's reason on hover, and an account turned off that carried no
  request says so with what the hub said;
- Add account in the Accounts head signs in a Claude or a Codex account, and a Codex code stays on its card;
- the hub service says how requests are shared, the version beside the newer release, the client keys, and has the
  restarts;
- the failed requests show the time, how many times, the answer, the method and the path, a repeated request as one
  line, and nothing of the caller's key or of what it asked reaches the page; without failed requests the part is gone;
- choosing another way to share requests changes the hub, and so do Turn off, Turn on, End the rest and, once
  confirmed in the page's dialog, Sign out and a restart; Cancel and Escape change nothing and give the focus back;
- an open ⋯ menu or dialog stays through a poll that brings a change;
- with the hub not answering, the rows of Cockpit's last read show without their controls, under a line saying from
  when; with no accounts read either, the status line says why and only the restarts stay;
- on a machine without a hub no part of the hub shows, and the machine's own weekly limits do;
- no page errors.

```bash
node tests/browser/hub_page.cjs
```

It prints one line per check and exits 0 when all passed. The page with its Hub service fold open is saved as
`hub-1280.png`, `hub-1280-dark.png` and `hub-390.png` in the work folder, the open menus as `hub-390-menu.png` and
`hub-menu.png`, the question dialog as `hub-confirm.png` and `hub-confirm-dark.png`, and the page on a machine without
a hub as `no-hub.png`. It writes `hub.json` there before it starts the harness, which reads the file at startup.

### Sign in again only where the setup signs in

`hub_sign_in_again.cjs` checks that a signed-out account offers Sign in again only when the setup gives its provider a
sign-in command (SPEC UI-85). It starts `serve_hub.py` with a Codex sign-in alone and a stand-in hub holding a
signed-out Codex account and a signed-out Claude account, and opens `/usage` at 1280 px:

- the Codex account has Sign in again, and the Claude account has no key;
- Add account lists Codex alone;
- Sign in again starts the Codex sign-in, with no 404 and no page errors.
- the Inbox then shows the Codex sign-in warning with no page errors, though the setup has no Claude sign-in.

```bash
node tests/browser/hub_sign_in_again.cjs
```

It prints one line per check and exits 0 when all passed. The page is saved as `sign-in-again.png` in the work folder.

### The allowance left on the Usage page

`usage_hub_left.cjs` checks the graph above Accounts (SPEC UI-87), which shows how much of each provider's weekly
allowance is left. It starts `serve_hub.py` with a stand-in hub on a local port and opens `/usage` at 1280 px in
both themes and at 390 px:

- the graph is the page's first section, headed "Allowance left", with one legend that names its three lines;
- there is one row for each provider's week, and one for Claude's Fable week: its name, the share left now and what
  comes next (the next reset, when the recent pace uses it up, or until when it is used up), beside a plot from seven
  days back to seven days ahead;
- each plot draws the line so far and two lines ahead: what is left when nothing more is used, which the resets lift,
  and what is left at the recent pace; the labels share one edge and the plots another, over one time scale whose
  "Now" stands under the rule at now;
- the pointer over a plot, a tap, or the arrow keys on the focused rows read every row at one time: a rule and a dot
  in every plot, and one tooltip with the time, its distance from now, each row's share by each line, and the
  accounts of the row being read with their next resets; up and down change that row, Home and End read the ends,
  and Escape, the pointer leaving or the focus leaving take the reading away; a screen reader hears it;
- the tooltip stays inside the rows beside the rule, or under the rows' dates where a phone has no room beside it,
  and takes its place again when the page changes width; the rows keep the share left now while another time is read;
- "All the tables" holds the same figures as a table;
- a load that fails keeps the rows under a line that says since when they are old, and the next load that works
  takes the line away; a redraw under the keys keeps the focus and the reading;
- nothing is wider than the window, and at 390 px each row's words stand over its plot;
- on a machine without a hub neither the graph nor its table shows;
- no page errors.

```bash
node tests/browser/usage_hub_left.cjs
```

It prints one line per check and exits 0 when all passed. The graph is saved as `left-1280.png`, `left-1280-read.png`,
`left-1280-dark.png` and `left-390.png` in the work folder.

## Page errors: every error reaches the log, and a loop stays cheap

`page_errors.cjs` checks the pages' error log (SPEC CODE-2). It starts `serve_preview.py` (needing the same
things as above) and, in a headless Chromium:

- the main page, Spec, Briefing, Usage and Skills load without logging an error;
- an uncaught error and an unhandled rejection on the main page each reach `/api/page-errors`;
- `logError` called 500 times with one error sends one report at once and, a minute later, one report
  carrying the other 499, so the row counts 500;
- an error whose cause is Cockpit's refusal (a 409) stays off the log, and Cockpit's failure (a 500)
  goes on it;
- a poll while Cockpit restarts (three 502s in a row, then three refused connections) waits it out with no
  error;
- 40 s with the browser offline, and 40 s of refused connections while the page is hidden, are no error,
  and the poll goes on once the page is back;
- a 502 that lasts 40 s, and refused connections for 40 s, each show on the page and are logged once;
- a poll whose answer breaks off while the page reads its body (twice in a row) tries again with no error,
  and a success whose body is not JSON shows on the page and is logged;
- 40 different errors send only what is left of the page's 30 reports an hour.

```
node tests/browser/page_errors.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about five minutes.

`control_use_errors.cjs` fails a real control-use batch and checks the original error through
`/api/page-errors` and SQLite. With `PLAYWRIGHT_MODULE` set, pytest also runs it through
`tests/test_browser_checks.py`.

## A page older than the running Cockpit

`stale_page.cjs` checks error logging and the Reload prompt on a page left open across a deploy
(SPEC CODE-2 and UI-13). It starts `serve_preview.py`, loads the main page, then serves fixture state
with `details` removed from the queue steps. With the page's own version, the error is logged as an error
of the running code. When the served state reports a newer version, the page shows Reload and says it is older
and to press Reload. The error log's `place` field includes ", on a page older than the running Cockpit".
Once the full fixture state is restored, the page displays the queue again.

```
node tests/browser/stale_page.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about two minutes.

## Cockpit installed as an app

`installed_app.cjs` installs Cockpit in Chromium, opens it in its own window and takes it through an update
(SPEC UI-13 and UI-79). It needs the same things as above. Two copies of the checkout, the second with one changed stylesheet,
take turns behind one address, so a real restart stands in for a deploy.

- Chromium accepts the manifest, and the files installing needs are open without a sign-in;
- the installed window opens at the start address and reports the `standalone` display mode;
- the main page, the installed window and the spec, briefing, usage and pages pages all show Reload after the
  restart, and none reloads by itself;
- a page whose first answer already comes from the new build still shows Reload, because each page knows which
  Cockpit sent it;
- Reload goes away if Cockpit goes back to the page's version, and returns when the new version runs again;
- pressing Reload brings the new files, and the installed window is still an app afterwards;
- writing nobody sent survives Reload: a spec edit and comment come back open, an edit of a part that changed comes
  back in a banner with the newer text left alone, team words on the briefing come back, and a comment placed on a
  shared page's words comes back and still lands on those words;
- Reload on the spec leaves the part you were reading in view, and Reload on the usage page comes back to the same place.

```
node tests/browser/installed_app.cjs
```

It prints one line per check, keeps its screenshots in a temporary folder it names, and exits 0 when all passed.
The run is headless, so it cannot check the system's own install prompt or a Google sign-in inside the window.

## A device storage that never opens

A browser can leave the open of the page's storage on the device unanswered for a whole visit: no success, no
error. Every press on the page then waits for it and never reaches Cockpit.

`offline_hung_storage_state.cjs` runs `offline.js` with simulated browser state and a registered part
(`node tests/browser/offline_hung_storage_state.cjs`):

- with the open unanswered, a save of anything outside the part, such as a step's action, is told at once to go to
  Cockpit, while the part's own edit and read wait for the storage;
- once the start-up deadline of ten seconds passes, the store stops with one logged error, and the waiting edit and
  read go to Cockpit;
- a storage that opens after the deadline is closed again, and nothing is read from it;
- a storage that opens in time starts as before, and logs nothing when the deadline time comes;
- the Sign out button deletes the sign-in's storage on the device and signs out of Cockpit also when `localStorage` is
  full. Pressed offline, it still keeps the mark that finishes the sign-out on the next visit.

`offline_hung_storage.cjs` checks the step's action on the main page in Chromium, against `serve_keyboard.py`
(needing the same things as above). It calls Cockpit's Done route through `api()`, the page's save call that asks
the device store first. With the open unanswered, Done reaches Cockpit within five seconds, the board shows while
the store still waits, and the store stops at its deadline with one logged error. With a storage that answers, Done
reaches Cockpit, the store runs and the page logs nothing. The part's own edits and reads are checked only by the
simulated run above.

```
node tests/browser/offline_hung_storage.cjs
```

It prints one PASS line and exits 0. A run takes about half a minute.

## A press stuck before its request goes

`press_stuck_before_send.cjs` checks, on the main page in Chromium against `serve_keyboard.py` (needing the same
things as above), presses the page holds up before their request goes. A step's Done waits for a device store that
never answers, and a typed message waits behind it in the page's queue of finishes, as one sent after Task done
does. At 1440 and at 390 px:

- leaving or reloading the page asks first from the moment of the presses;
- 15 s after them, and not before, the page says "2 waiting to send", on a phone in the item screen's top bar;
- each is logged once, with its path and the browser, however long it stays stuck;
- once the store answers, both reach Cockpit, and the note and the ask on leaving go.

It saves `stuck-1440.png` and `stuck-390.png` (the phone's item screen, with its note in the top bar) in its work folder.

```
node tests/browser/press_stuck_before_send.cjs
```

It prints one PASS line and exits 0. A run takes about a minute.

## Timer presses: a press goes through a connection that is not back yet

`timer_retry.cjs` checks the timer's play and pause on the main page at phone width, against
`serve_preview.py` (needing the same things as above):

A play is tried twice at most, and only online; a pause waits until Cockpit has it.

- a play whose first request fails to connect shows at once, reaches Cockpit on the second and shows no failure;
- a play pressed offline fails at once with "Timer not started", goes back on the page, is not sent once online and
  is not logged;
- a play Cockpit never receives shows "Timer start not confirmed" after its two tries, goes back on the page, and is
  logged;
- a pause still offline a minute after it was made shows as waiting, reaches Cockpit once online and stops the timer
  when it was pressed; a play made just after it, which waits behind it for over a minute, is given up unsent and
  shows "Timer not started" with a Start now button, which starts the timer;
- a pause Cockpit refuses shows "Timer not paused" with a Pause button, which pauses it;
- a pause held offline while another page paused and started the step again ends the span that ran at the press and
  leaves the new timer running.

```
node tests/browser/timer_retry.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about two minutes.

## Timer start during a press: the press still lands

`timer_start_press.cjs` checks the timer the page starts on its own on Next up's card (UI-19, TRACK-2) against
`serve_preview.py` (needing the same things as above), with the mouse at desktop width and a touch at phone width.
Each round starts with the page quiet, so the press is the input that lets the page start the timer:

- a press on the card's answer, held while the page starts the timer, still sends the answer;
- the start goes to Cockpit during the press;
- a press held on the card's heading, which presses nothing, shows the running timer once it ends;
- with no press, the timer shows running within two seconds of the user's input;
- the page throws no errors.

Before the fix, the mouse round lost the press: the start redrew the card while the button was down, and the
release landed on a new button. A touch landed either way, since the browser picks a tap's target at the release.

```
node tests/browser/timer_start_press.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## Page links: a step card lists its item's pages

`page_links.cjs` checks the list behind a step card's "Other" chip (SPEC API-3) against `serve_preview.py` (needing
the same things as above), at phone and desktop width, for the step in Next up and a step opened in the queue:
each of the item's pages is listed once, with the page icon, though the step's text and the item's links name it
too, and a GitHub link the step's text already holds stays out of the list.

```
node tests/browser/page_links.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## Core links: the links a step is about, and Other

`core_links.cjs` checks the row of links under a step's text against `serve_preview.py` (needing the same things as
above), at 1440 and 390 px, light and dark. It puts three tasks in the queue:

- one whose step names two core links (a GitHub PR and the task's shared page), whose earlier step (closed) links a
  design doc and a Slack thread, and to whose session the user wrote a message with a link;
- one whose step names no core links, with one link on the task;
- one with no links at all.

It checks that the chips sit after the step's text and above its answers, with the right addresses (the page opening
for the step); that "Other N" counts the rest, under "On this task" and "Mentioned earlier", without the core links;
that the ⋯ menu holds no link; that the step without core links shows only Other and the step without links shows no
row; that the shared page's link in a sentence of the text has the page icon; that Tab reaches Other from the last
chip, Enter opens it and Escape closes it; and that at 390 px the open list stays inside the window. It saves a
screenshot per width and scheme in the work folder.

```
node tests/browser/core_links.cjs
```

It prints one line per check and exits 0 when all passed.

## Public pages: the Share menu and its link

`public_pages.cjs` checks sharing a page (SPEC API-5, API-7, API-8) against `serve_preview.py` (needing the same
things as above), at desktop light and phone dark. The test server's public address is `localhost` on the port that
Cockpit's `127.0.0.1` address uses. A page starts shared with nobody. Its Share menu sits over the page itself, fits
the screen and works from the keyboard. A phone's list row opens an unshared page rather than sharing it.

Anyone with the link asks first: cancelling leaves the page unshared, and accepting hands over the link (the
clipboard, or a phone's share sheet) and marks the page in the list. Sessions see who can open the page, but not its
link or its people. The `1 shared` button narrows the list. A second browser with no cookies then opens the link:
the page's script runs and can ask `confirm`, but it can't read cookies, save, open a window, start a download or
load anything from another website. The public address answers 404 for unshared pages and for Cockpit itself.

Specific people opens an address box. The first address shares the page with that person alone, and a visitor who
isn't signed in meets a sign-in page that doesn't name the page. A visitor signed in with an address that isn't
on the list is told so, and Sign out removes their cookie. Removing the last person shares it with nobody.
Sharing again brings back the same link and says so; Only me ends it without asking. New link ends the old link for
good. A session can stop the sharing but can't start it. Neither the Pages tab nor the public page breaks the page's
security policy. Google sign-in itself is covered by `tests/test_api.py`, with Google's answers faked.

```
node tests/browser/public_pages.cjs
```

It prints one line per check and exits 0 when all passed.

## The morning briefing opens in the layer

`briefing_overlay.cjs` checks a link to the morning briefing on a step card (SPEC NEXT-47) against `serve_preview.py`
(needing the same things as above), on `/` at desktop width and at phone width. The fixture stores
yesterday's briefing and has Cockpit ask for today's, which the test then posts:

- the briefing's read step does not load the briefing ahead, so it stays unread until the user opens it;
- a click on the link opens the briefing in the layer over the whole window, without Cockpit's header and tabs, with
  no new tab and the main page's address kept;
- opening it marks the briefing read and completes its read step;
- the X, Escape and the browser's Back each close the layer;
- a day in the list of earlier briefings opens in the layer, and one Back still closes it;
- a click with Ctrl leaves the main page as it is;
- a click on a task the briefing mentions closes the layer and opens that task on the main page, with the layer's
  history entry gone;
- a mention of a task closed long ago, which the page lists nowhere, opens the main page's search of closed work for
  it, and the search's address stays after the layer's Back;
- the page throws no errors and breaks no Content Security Policy rule.

Before the fix, the link opened the briefing in a new tab, with Cockpit's full header and tabs; neither Escape nor
Back closed that tab.

```
node tests/browser/briefing_overlay.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about a minute.

## A Save that cannot be pressed yet looks it

`briefing_team_save.cjs` checks the team's Save on the Briefing page (SPEC CONTROL-36) against `serve_preview.py`, at
desktop width in light and phone width in dark. Save starts grey with nothing beside it, lights amber once the box
changes, shows the save's outcome beside it, and greys again when the box goes back to the saved team. On the main page it checks that any disabled main key is grey too. Before the fix,
`look.css` repainted every main key amber, disabled or not, so this Save looked pressable and did nothing.

```
node tests/browser/briefing_team_save.cjs
```

## Step images: the step's own inline, the rest closed

`step_images.cjs` checks a step card's images (SPEC NEXT-17) against `serve_preview.py`, at
phone and desktop width, for the step in Next up. The image the body places shows in the body and not in the
strip, and the user's own image shows in the strip. The two agent images the text does not place sit under a
closed "Other images on this task (2)", after the step's details. Opened, it shows them, and it stays open
through a redraw. It saves a screenshot of the step per width.

```
node tests/browser/step_images.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## A task's picture across the top of its card

`card_cover.cjs` checks the banner across the top of the step in Next up (SPEC NEXT-68, app.js `liftCover`) against
`serve_preview.py`, at phone width and at desktop width light and dark. An item's picture shows edge to edge and not
again in the image strip. A step whose body starts with an image, captioned or not, keeps it in the body, once, under
the item's picture; on an item with no picture no banner shows. Hide picture on the ⋯ takes the banner away and leaves
Show picture, which brings it back. A new picture for the item replaces the shown one on the open card at once, while a picture that
arrives for a pictureless card waits until the card opens again. It saves a screenshot of each card.

```
node tests/browser/card_cover.cjs
```

## Add: images from files

`add_image_key.cjs` checks the Add dialog's image key (SPEC CONTROL-8) against `serve_preview.py`,
at phone and desktop width. The key shows in the dialog's foot and opens a file picker that takes several
files. Two images picked through it wait in the dialog as thumbnails, and focus stays on the key. Add makes the
item with both images on it. It saves a screenshot of the dialog per width.

```
node tests/browser/add_image_key.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## Files with any message

`attach_images.cjs` checks images and other files sent with a message (SPEC MSG-18) against `serve_preview.py`, on a
step's card at desktop width in the light scheme and on the item's row at phone width in the dark one. Attach files
shows in the menu of the arrow beside Send. Two images picked through it wait above the box, and Remove takes one away.
Send puts the one left on the task, the message carries its id, and the box is empty of images afterwards. On another
step, a zip picked with an image waits as a tile with its name and size; Send uploads it as a file, the hand-off
carries its id, and Take back puts the tile back. It saves screenshots of the open menu, of the box with its images and
of the box with the zip.

```
node tests/browser/attach_images.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about a minute.

## An unsent draft is marked

`draft_marker.cjs` checks the "Unsent draft" marker, blue reply box and corner triangle for a step with
unsent reply text (SPEC NEXT-39) against `serve_preview.py`. It runs at phone and desktop width in the light theme
and at desktop width in the dark. With the box empty no mark and no triangle show. Typing in Next up's reply box shows
"Unsent draft" in the card's head at once, clear of the Next up label, as a chip in the box's blue: the same fill,
a visible frame and blue words at 4.5:1 or more. The box has no "Not sent yet" line and, as
the step has a session, no picker of where the words go; Send goes to the step's session. Beside Updated and a
running timer the mark overlaps nothing and stays in the card. While typing and away from the box, the whole box
is light blue, clearly unlike the card and an empty box, and its words keep the text colour and weight. The card
carries a small blue triangle in its top right corner, as painted on screen and covering none of its controls,
also with the window so short that the reply box is out of view. After a reload the mark is there again. A
collapsed queue row whose step holds a draft shows "Draft", in the same blue, and the blue triangle; opened, its box is marked the
same. Emptying the box takes the mark, the colour and the triangle away. It saves a screenshot of the Next up card
per run.

```
node tests/browser/draft_marker.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about half a minute.

## Closing: a solid plum key, the tear, and the Closed! notice

`close_seal.cjs` checks every way to close (SPEC CONTROL-17) against `serve_preview.py` (needing the same
things as above): a closing answer, Task done and Close item on a card in Next up, and Close on an item's row
in All work on the Board. For each it checks that the key is solid plum, a ring leaves the key, the card
breaks into many pieces (at least four) with no checkmark, the notice reads
"Closed! (N in the last 24h)" with N counting up, the notice is plum with Undo, and the server's count
agrees; for the row, that Undo brings it back, and that closing the row of an item Task done completed
leaves the count as it was, also after Undo. It saves screenshots of the keys and the notice, and prints
their folder.

```
node tests/browser/close_seal.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about a minute.

## Adding time to a running timer

`add_time.cjs` checks adding time to a running timer by hand (TRACK-7), at laptop and phone width, against
`serve_preview.py`:

- the running header chip shows Pause and no + , and the header fits the page;
- in the clock's "Correct the time", "+20m" offers "Add 20m" and adds 20 minutes on Cockpit while the timer
  runs on, with no question about time counted while away;
- "Correct the time" takes a higher total as well as a lower one.

```
node tests/browser/add_time.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes under a minute.

## Writing in the step's reply box keeps its timer running

`reply_keeps_timer.cjs` checks that working inside the step on the clock, or elsewhere on the page, keeps its
timer running (TRACK-6), at laptop width, against `serve_preview.py`:

- typing in the step's reply box leaves the timer running, with no "Paused: you left the step" toast;
- selecting words in the step and pressing Comment, which floats outside the card and quotes them into
  the reply box, leaves it running too, and typing on at once goes into the box;
- the command menu opened from the reply box, a redraw of the step while it is open, and Escape put the
  cursor back in the new reply box, so typing on keeps the timer running;
- focus in a field outside the step (the Add box, opened with `a`) and a click outside it leave it running
  too, with no toast.

```
node tests/browser/reply_keeps_timer.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes under a minute.

## Take back after Send

`take_back.cjs` checks Take back on the notice after Send (MSG-8), at laptop and phone width,
against `serve_preview.py`:

- Send on Next up hands the step off, and the notice offers Take back;
- Take back brings the step back with its reply box open, holding the words that were not sent, and the notice
  says so;
- no failed receipt stays under the box, and on Cockpit the message is set aside unsent;
- Send from the box again hands the step off with the added words.

```
node tests/browser/take_back.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes under a minute.

`take_back_model.cjs` checks, at laptop and phone width against `serve_preview.py`, that a Take back of a reply
that changed only the effort leaves the reply box naming the session's own model, one Cockpit no longer offers.
It saves a screenshot per width in `SHOTS`, or its temporary work folder.

```
node tests/browser/take_back_model.cjs
```

## Session dots while offline

`offline_dot_words.cjs` checks, at laptop and phone width against `serve_preview.py`, that the dot in a Search
row's reply box and the dot on a session in the Ctrl+K list say "last seen working at HH:MM" while the browser is
offline (UI-93), and "working" once Cockpit answers again. It saves a screenshot per width in `SHOTS`, or its
temporary work folder.

```
node tests/browser/offline_dot_words.cjs
```

## Play on a snoozed step

`snooze_play.cjs` checks play on a snoozed step, at laptop and phone width, against `serve_preview.py`:

- a snoozed step's row opens under Snoozed with its content covered and a play reading "Unsnooze and start";
- the play brings the step back into the queue, starts its timer and shows the content;
- two seconds later the timer still runs.

```
node tests/browser/snooze_play.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes under a minute.

## A session's reply on the step card

`history_refresh.cjs` checks that a reply reaches a returned step's card with no other change to the page,
against `serve_preview.py`. The harness confirms no delivery and reads no transcripts, so the
test writes the sent message and the turn into the fixture database itself:

- an idle page refetches the shown history within 20 s, and an unchanged history asks for no redraw;
- the reply, written as a turn meanwhile, shows on the card within 20 s, whole, not as a summary;
- at 390 px the whole reply wraps with no sideways scroll.

```
node tests/browser/history_refresh.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes about a minute.

## A step the user opened keeps its place

`held_step.cjs` starts `serve_preview.py` on a synthetic database, snoozes the seeded steps and
puts four steps, each on a new item of its own (an item shows one card at a time). It presses Next up's ask
without starting the timer, checks that J moves the highlight without holding a step and that O opens a row
and holds it, and types in the second step's reply box, then puts four urgent steps, each on an urgent item
of its own (SPEC NEXT-16). It checks that the answered step, the one the user is on, keeps its place
on the server and stays Next up, that the pressed step the user left gives way along with the untouched
steps, that Next up shows the accent Resorted key whose tooltip names an urgent item, that nothing on
Next up runs past its edge at 390 px, that a press on Resorted brings the urgent step to Next up while the
answered step stays in the queue for its unsent reply, and that the answered step's opened row shows
Resorted too and its press takes the waiting urgent step. It saves `resorted-light.png`, `resorted-dark.png` and
`resorted-phone.png` in its work folder and prints the folder.

```bash
node tests/browser/held_step.cjs
```

## Take it: a ready-next step to the top

`take_step.cjs` checks taking a ready-next step to the top of the queue (NEXT-36), at laptop and phone width,
against `serve_preview.py`:

- every ready-next row shows "Take it", and the page has no sideways scroll;
- pressing it makes the step first on Cockpit and Next up on the page, and the weakest queue step waits in
  Ready next;
- T on a highlighted ready-next row does the same.

```
node tests/browser/take_step.cjs [screenshot folder]
```

It prints one line per check and exits 0 when all passed. A run takes under a minute.

## Queue order: the user's takes, then the sweeper's score

`queue_order.cjs` checks the queue order of RANK-18 on `serve_preview.py`:

- the page lists the steps the user took first, then the rest by score;
- a step at score 5 on a new high-priority item, and a new finish step, get no place of their own;
- once the sweep's put scores the high-priority step 100, it leads the steps the user did not take.

```
node tests/browser/queue_order.cjs
```

It prints one line per check and exits 0 when all passed.

## Next up's marks on a phone

`next_strip.cjs` checks Next up's marks on a phone on `serve_preview.py` (UI-32), at 390 and 360 px unless
said otherwise:

- with its usual marks, they sit at the card's right above the item's line, with no label before it;
- with every mark showing (Updated, the size bar, a timer running over an hour, the check and the info
  mark), running, paused or held, none covers the label or the item's line, they stay in the card, their
  44 px tap areas (read from the page's `::after` boxes) reach no higher than its top and stay apart and
  clear of the priority's and the chips', and the item's line starts below them;
- at every 8 px from 320 to 640, the ask stays put across those states (UI-16), and the rules above hold.

```
node tests/browser/next_strip.cjs
```

It prints one line per check, exits 0 when all passed, and saves a screenshot of the card's top per width.

## The Cockpit tag on Cockpit's own work

`cockpit_tag.cjs` checks on `serve_preview.py` that an item whose project is Cockpit, and its steps, carry the
Cockpit tag (UI-43), at 320, 390 and 1280 px in the light and the dark theme: a put of "Cockpit" stores
`cockpit`; the tag shows, its key and words visible and not clipped, in Next up's head, on a collapsed queue row,
on the item's row in the work list, in Pinned, under You handed these, in the steps closed in the last day and
Finished this week (opened), in the status lights' plate, in the search menu, and in the Pages tab's list and, on a
wide screen, its reader; a phone's one-line rows (handed and closed rows, the lights) keep the key alone; a step an
agent closes while the user has it open keeps its tag and its whole close button, open and collapsed; beside the
tag a handed step's ask loses no more than the key's room; other work carries none; the tag's amber key stands out
from the card; the page does not scroll sideways, and has no page errors.

```
node tests/browser/cockpit_tag.cjs
```

It prints one line per check, exits 0 when all passed, and saves a screenshot of the page's top per width and theme.

## A closed step gives way to its task's open step

`left_step_same_task.cjs` (SPEC NEXT-70) checks on `serve_preview.py`, at 1280 and 390 px, that a step an agent
closes while the user has a draft and a file in its box shows on Next up as "Left your queue"; that once the session
asks the task's next question, the card shows that open step with the draft and file moved into its box, and Send
goes to it; and that when the step closes while the user is still typing in its box, Send there sends nothing, shows
the task's open step with the words, and the next Send goes to that step. It saves `left-*.png` and `open-*.png`.
`left_step_same_task_state.cjs` checks the same rules without a server, including a card showing another task and a box
holding only files.

```
node tests/browser/left_step_same_task.cjs
```

## Screenshots

`shots.cjs` shoots a page served by `serve_preview.py`, for working on the look; its header lists the
options.

## A dialog that closed in its session

`settled_card.cjs` checks the card of a dialog that closed in its session without the user's answer (PERM-23), at
laptop and phone width, on the keyboard fixture's isolated database:

- a dialog shows at once as a card with Run and counts in Blocked;
- once the hook settles it, the card stays in place, marked closed, with nothing to press, out of the count;
- a minute after it closed, it has gone;
- nothing is wider than the window, and the page logs no error.

```bash
node tests/browser/settled_card.cjs
```

## Cards that went within a minute

`flashes.cjs` checks the recorder of cards that leave the page soon after showing (PERM-24), on the main page,
on the keyboard fixture's isolated database:

- a refusal that shows and is withdrawn by its session within a minute is noted, with what took it away, and so
  is one already there when the page loaded, since it came into view then;
- one the user pressed in before it went is not, and neither are the cards "Show fewer" folds away;
- a step that takes a queue place and is withdrawn by an agent within a minute is noted;
- the page logs no error.

```bash
node tests/browser/flashes.cjs
```

`flash_hand_off.cjs` checks that a step the user's own send took off the page is not reported, though Cockpit has
not yet heard of the send (a regression check), on the main page, on `serve_preview.py`'s
synthetic database:

- a queued step whose hand-off is held back before its request leaves the page, and the page sends no report for it,
  neither then nor once the hand-off went;
- a queued step an agent withdraws within a minute is still reported;
- the page logs no error.

```bash
node tests/browser/flash_hand_off.cjs
```

## Blocked calls the session got past

`moved_past.cjs` checks how Blocked and waiting holds back and folds refusals (PERM-18), at laptop and phone width,
on the keyboard fixture's isolated database:

- a refusal under a minute old stays off the page;
- a refusal the session still needs shows as a card and counts in Blocked;
- a refusal the session got past folds under one line at the end, out of the count, and opens to its card, which
  says first how the session got past it;
- nothing is wider than the window, and the page logs no error.

```bash
node tests/browser/moved_past.cjs
```

It prints one line per width and the folder of its screenshots, and exits 0 when all passed.

## A blocked command in parts

`command_parts.cjs` checks how a blocked Bash call's card shows its command (PERM-22). It first checks
`shell.js` alone on a few commands, then, on the keyboard fixture's isolated database, at laptop and phone width
in light and dark:

- the command shows one part per line, split after `&&`, `|` and `;`, and its text is the command's own;
- the command words, the joins and the quoted text each have their own colour;
- with Tool rule picked, the call's other commands show one per line, a commit message cut to its first line with
  the whole command in its tooltip;
- nothing is wider than the window, and the page logs no error.

```bash
node tests/browser/command_parts.cjs
```

It prints one line per width and look, and the folder of its screenshots, and exits 0 when all passed.

## Allow is final

`allow_final.cjs` checks a step's Allow (NEXT-41) on the keyboard fixture's isolated database. It presses Allow on a
step that asks for a tool rule, has the session return the step, and then checks at laptop and phone width, in light
and dark:

- the returned step says the user allowed it, with its rule and no Allow button;
- nothing is wider than the window, and the page logs no error.

```bash
node tests/browser/allow_final.cjs
```

It prints one line per width and look and the folder of its screenshots, and exits 0 when all passed.

## Codex sign-in

`codex_sign_in.cjs` presses the Codex sign-in (SPEC UI-77) at desktop light and phone dark: on scratch folders named in `codex-homes.json`, which `serve_slow.py` reads before it clears its work folder, with `tests/fake_codex.py` as the command. Without that file the server's sign-in command is `/bin/false`, as a real `codex login` deletes a folder's sign-in. Run it with `node tests/browser/codex_sign_in.cjs`.

## A message on a warning

`warning_message.cjs` checks the message box on an Inbox warning (SPEC UI-82) at 1280 px light and 390 px dark,
against `serve_preview.py` with a signed-out Codex account added to each state answer and the send answered in the
browser. It checks that the fix button stays, Send is off until the box has words, a refused send keeps the warning
in Inbox and puts the words back, Ctrl+Enter sends the warning's key and the words with its title and explanation
attached, the toast offers Open, the warning leaves Inbox and the card moves on, a poll keeps it out, and it is back
once the state no longer hands it to the to-do. It saves each width's card as `warning-message-<width>.png`, and the
page after the send as `warning-message-sent-<width>.png`, in its work folder.

```bash
node tests/browser/warning_message.cjs
```

## A part's warning in Inbox

`part_warning.cjs` checks a warning that an install's part gives (the state's `part_warnings`, `src/cockpit/parts.py`)
as an Inbox warning at 1280 px light and 390 px dark, against `serve_preview.py`, which has no parts, with a made-up
part's warning added to each state answer. It checks that the row has the part's words, the opened card says what the
part said more, its one answer has the part's words and opens the part's page, nothing is wider than the window, and
the page raises no errors. It saves each width's Inbox as `part-warning-<width>.png` and the opened card as
`part-warning-card-<width>.png` in its work folder.

```bash
node tests/browser/part_warning.cjs
```

## Isolated regression checks

`reviewed_fixes.cjs` runs the shipped save, permission-rule and machine-rack functions in Chromium with mocked
requests. It holds a rule Add while Remove and Change back wait, checks the save's leave warning through a
refused spec or skill save, and checks that an unavailable machine reading leaves out the rack.

`local_login.cjs` runs the shipped local sign-in and fetch scripts with mocked HTTP responses. It checks storage
of the page secret, reuse in another page, separation between ports, and return to sign-in when the secret is
missing. Both checks use test data only and start no server.

```bash
node tests/browser/reviewed_fixes.cjs
node tests/browser/local_login.cjs
```

## Answering a Codex request

`codex_request_card.cjs` adds one Codex command request to the page's state on a synthetic database through
`serve_preview.py` (no Codex runs) and holds the answer endpoint for two seconds, at 1280 px light and 390 px dark. It
checks that Run takes the card and its Inbox row off before the server answers and that they stay off, and that a
refused Deny brings the card back with the server's reason on it (SPEC PERM-30). The page logs when the card goes off,
so a slow machine cannot blur the order; leaving-animation copies do not count as the card.

## Answering an agent's question

`question_card.cjs` adds two question requests to the page's state through `serve_preview.py` (no agent runs) and
holds their answers, at 1280 px light and 390 px dark (SPEC SESSION-30). On Gemini's one pick-one question, the
options show as answer keys with no text box and no Send answer, and a press sends that option. On Codex's two
questions, a press picks an option and shows it picked, a second press moves the pick, nothing goes until Send
answer, and Send answer carries the pick and the written answer together.

## A handed step's card while the agent works

`working_step.cjs` checks the card of a step the user handed to an agent, picked in Busy, at laptop width in light
and dark and at phone width, against `serve_preview.py`:

- the card is the handed step as it was: its title, ask, body, details and core links, with no answers, keys or menu;
- the user's words with the step head the card once, as their latest message;
- the card ends in the working panel: the agent's name, what it is doing and where the task stands, then Take back;
- the card starts no timer, and the page has no errors;
- Take back brings the step back to the queue with its answers.

```
node tests/browser/working_step.cjs
```

It prints one line per check and exits 0 when all passed. A run takes about a minute.

## A skill's reference files

`skill_references.cjs` writes a made-up skill with two files in its `references/` folder and one in
`references/teams/` into the harness's skills checkout (`serve_preview.py`), at 1440 px and 390 px (SPEC SKILLS-1):

- the skill's page lists its files, SKILL.md first and marked open;
- a link in the text (`references/steps.md#second-part`) opens that file's page at the section;
- the open file's links point at the other files' pages, and the file row leads back to SKILL.md;
- a link to `references/teams/README.md` opens that file, whose `../steps.md` and `../../SKILL.md` links lead to
  those files' pages;
- a path out of `references/` gets 404, from the folder or from below it, and the pages log no error.

```
node tests/browser/skill_references.cjs
```

It prints one line per check and saves a screenshot of the reference page at each width in its work folder.

## Flashcards between the steps

`flashcards.cjs` (SPEC FLASH) starts `serve_flashcards.py`, the keyboard fixture with the flashcards part reading a
cards repo of three made-up cards it makes in its work folder: two new cards and one confirmed card. It checks that the
most overdue new card shows in Next up marked new, that the confirmed card's confirmation is recorded as its first
review, that Inbox lists the card as its own picked row named Flashcard, with the due count in Inbox's heading
and the next due card as a lighter row after the pace's 3 steps, and that the row brings the card back ahead of a step
the user opened. It checks that picking the lower card row shows the best card with that row picked and leaves both
rows in place, that a redraw keeps the focus on that row, that Forward after Back picks it again, that Back from the
upper row picks the lower one again, and that opening a
step or a warning puts the picked card back, so it stays away once the step leaves the card, and that after a rating a card row brings the board's first card to Next up, that Back then leaves it
and Forward brings it back. It checks that Space shows the back with each rating's interval and Good focused, and that C opens the box to ask for a
change. It checks that D drops the card in its file and Undo in the toast brings it back ahead of a step opened meanwhile, also while an older board without the card is still on its way, that More and Fewer move the
pace and Cockpit keeps it, that the card's ⋯ offers Snooze with a step's times, Snooze all cards and Drop card, that Z
snoozes the card into Waiting, whose row brings it back, that the toast's Undo of a snooze at a fixed time names no
typed snooze's read, so it never ends a newer snooze another tab typed, and that snoozing all cards hides the card and its Inbox row and
lists All flashcards in Waiting. On a phone it checks the ⋯ opens as a sheet that fits the screen with 44 px entries, the page does
not scroll sideways, the card's buttons are 44 px tall and the list of items holds the card's row. For the typed answer
(SPEC FLASH-18) it checks that an empty answer box shows under the question with W beside it and adds nothing to the back,
that an answer typed before a snooze is back after Undo, that the box uses 16 px type on a phone, that W puts the cursor
in the box, that Shift+Enter makes a new line and the box grows, that a new board while typing leaves the box alone and
redraws the card once Escape leaves it, with the text kept, that Enter shows the answer below "You wrote" with Good
focused, that the rating saves the typed answer (read back through `/api/flashcards/answers`) and that a rating with the
box left empty sends no answer. For the step-like features (SPEC FLASH-16) it checks that the ⋯ also
offers the card's deck and its tags, that snoozing a tag keeps the cards under it out and the others in until Undo, that
Other time… asks for the time in words under the card's front, snoozes the card while Cockpit reads them with Reading in
Waiting, then says until when, that words Cockpit can't read say why, in a notice with Other time… and on the card itself, and that E rates Good, X drops
and R opens Ask for a change.
Then 3 confirms the new card in its file, leaves Next up
to the first step and waits for 3 finished steps before the next card, whose Inbox row brings a card up at once, and the page raises no errors. It saves
`flashcard-front.png`, `flashcard-back.png`, `flashcard-back-dark.png`, `flashcard-ask.png`, `flashcard-menu.png`,
`flashcard-menu-dark.png`, `flashcard-waiting.png`, `flashcard-waiting-dark.png`, `flashcard-page.png`, `flashcard-inbox.png`,
`flashcard-inbox-dark.png`, the typed answer's `flashcard-answer.png` (typed, before the answer shows),
`flashcard-answer-back.png` and `flashcard-answer-back-dark.png`, `flashcard-menu-tag.png`, `flashcard-other-time.png`,
`flashcard-reading.png`, `flashcard-unread.png`, `flashcard-unread-card.png`, and the phone's `flashcard-menu-tag-phone.png`,
`flashcard-other-time-phone.png`, `flashcard-reading-phone.png`, `flashcard-unread-phone.png`, `flashcard-front-phone.png`,
`flashcard-menu-phone.png`, `flashcard-back-phone.png`, `flashcard-inbox-phone.png`, `flashcard-answer-phone.png` and
`flashcard-answer-back-phone.png` in its work folder.

```bash
node tests/browser/flashcards.cjs
```

`flashcards_order_state.cjs` (SPEC FLASH-17) runs without a browser. It loads `comesNow` and `inboxCards` from
`flashcards.js` and checks that a card comes once the pace's steps are done, a short-term card too, that
after a rating made on the page the count starts again unless cards come back to back, and that each step still saving
on the page counts toward the pace. It checks that a Send still saving leaves the card rows after the same steps, that the rows keep their keys when
the board reorders its cards, that the row behind a card that leaves moves up, and that each row is named Flashcard.
It checks that a newly due card takes the row of a card that left, keeping every row's key, and that a card rated here
takes its row along, with the next card on a new row at the end. It checks that a card that comes due while
the user is on the first step gets its row right below that step, while a row above the step when the user took it stays
above, that picking a card row moves no row, and that once the picked card is rated, the next card mid-session waits for
the pace. It checks that a card rated Again that comes due while another card
shows leaves the card on screen on the first row, with the card that came due on the next row, and that a card picked
from a lower row keeps that row.

```bash
node tests/browser/flashcards_order_state.cjs
```

`flashcards_more.cjs` (SPEC FLASH-26) starts `serve_flashcards.py` with `more`, a Spanish deck of twelve new cards with one
new card a day, and rates the first at 390 px (dark). It checks that the next card asks "Today's 1 new card is done"
with 5 more, 10 more, All 11 and Enough for today, at 390 px and again at 1280 px (light), and that neither page scrolls
sideways or raises errors. At 1280 px it then checks that D, Drop's key, leaves the question, that X hides it and the toast's Undo brings it back, and
that 5 more shows the next card at once and lets six new cards through today, also when that card is rated before Cockpit's slow answer to 5 more arrives. It runs the phone first because X lets
the fixture's step start in Next up, and a started step keeps Next up on a page opened after it. It saves
`flashcard-more-390.png` and `flashcard-more-1280.png`.

```bash
node tests/browser/flashcards_more.cjs
```

`flashcard_selected_rate.cjs` (SPEC FLASH-20) starts `serve_flashcards.py` with `more` and sets cards back
to back. At 1280 px it reveals the day's new card, selects its question and clicks Again. It checks that the card leaves
Next up at once for the question about more new cards, that the press cleared the selection, and that the page logs no
error. Before the fix the browser kept the selection through the click and Cockpit held the redraw until it ended, so
the rated card stayed. It saves `flashcard-selected-rate.png`.

```bash
node tests/browser/flashcard_selected_rate.cjs
```

`flashcard_reload.cjs` (SPEC FLASH-8, UI-91) starts `serve_flashcards.py` at 1434 px with the most overdue card in
Next up, and reloads the page as Reload does, with Cockpit's state 2 s late and a script after app.js 1 s late, so the
saved copy draws before the page finished loading. It checks that the copy drew that early, that Next up shows the card
from its first drawing on with no step before it, and that the page logs no error. Before the fix the flashcard
scheduler was taken only once the page finished loading, so the copy drew the queue's first step and the card
replaced it a moment later.

```bash
node tests/browser/flashcard_reload.cjs
```

`flashcard_scheduler_missing.cjs` (SPEC FLASH-17, UI-13) starts `serve_flashcards.py` at 1434 px, picks the lower card
row in Inbox, then fails every request for `fsrs.js` and reloads the page, which reloads itself once more for the
missing script. It checks that no uncaught error reaches the page (the failed load is still logged by `errors.js`),
that the flashcard part registers every hook, that after the reload the part still holds the card as picked on the
lower row (`cockpitPart.pickedRow`, in memory; without the scheduler no card row is drawn) and the page's history entry
still names it, and that the page says once that the scheduler's script did not load. Before the fix the flashcard
script stopped at the missing scheduler, so no hook registered and no notice showed.

```bash
node tests/browser/flashcard_scheduler_missing.cjs
```

`flashcard_long_top.cjs` (SPEC UI-64) starts `serve_flashcards.py` with `long`, a card whose back scrolls the page
before the three short cards in the same deck, sets cards back to back and opens the page at 390 x 844 on a phone, once
for each of six presses. It shows the long card's answer and scrolls to its grade buttons, then taps Good or Drop, or
picks from the card's menu by script, so the page stays scrolled down, a snooze of the card, its own tag, its deck or
all cards, recording every frame for a second. For each press it checks that the top of what replaces the card in Next
up (the next card, or a step once no card is left) is on screen from its first frame, that the page does not scroll
after that, and that no uncaught error reaches the page. Before the fix for Good, the redraw held the page at the long
card's scroll: the first frame was blank under the header and the next card slid down into view over 200 ms as the old
card's height shrank. Before the fix for a snooze of the tag, the deck or all cards, the page stayed at the long card's
scroll for one to three frames with the new top above the screen, then scrolled up to it over about 15 frames. It saves
`flashcard-long-top.png` for each press.

```bash
node tests/browser/flashcard_long_top.cjs
```

`flashcard_pace_once.cjs` (SPEC FLASH-8) starts `serve_flashcards.py` and opens the page at 1434 x 911. Once the due
count has settled, it clicks More under the card in Next up and counts every time Next up draws the card's pace row over
the next 9 seconds, past the poll that confirms the saved pace. It checks that the pace shown changed, that the card was
drawn once, and that the page logs no error. Before the fix, the poll that confirmed the pace drew the card a second
time with nothing changed, because the saved time of the chosen pace was part of what the card depends on. It saves
`flashcard-pace-once.png`.

```bash
node tests/browser/flashcard_pace_once.cjs
```

`cards.cjs` (SPEC FLASH-22 to FLASH-27) starts `serve_flashcards.py`, adds two made-up Spanish cards and one Italian
card to its cards repo, and opens the Cards page at 1280 px. It checks that the decks show by name and that only the
first deck starts open. Less often on the Spanish deck shows on at once, Cockpit keeps it, the note beside the deck
offers Undo, and a tag in that deck says it comes less often with Spanish; Undo sets Spanish back. Less often on a tag
marks its chip, and its Undo sets it back. Snoozing the Spanish
deck and a picked tag holds their cards until Undo. In a card's ⋯, Pause and its Undo, Drop, Show 1 dropped and Bring
back write the card's file. A refused change shows Couldn't save beside the card with Try again, which then saves it.
Search opens the deck with the match and marks the words. The page raises no errors, and at 390 px (dark) it does not
scroll sideways. It saves `cards-desktop.png`, `cards-less.png` and `cards-phone.png`, and copies them to `SHOTS` when set.

```bash
node tests/browser/cards.cjs
```

## Quick reply edit button

`answer_draft.cjs` checks the "+" edit button attached to each quick-reply answer on a step card against `serve_preview.py` (SPEC NEXT-71) at 320 px, 390 px, 641 px, 1001 px and 1280 px in light and dark themes, plus Vim mode. It verifies that ordinary and closing quick replies render `.answer-split` with `.answer-draft` while `Task done` and move/action answers stay plain; that `1`–`9` shortcuts skip `+`; that clicking `+` inserts, appends, focuses at the end without sending, and reveals `Task done + send` on closing replies; that clicking the main closing and ordinary buttons still sends or closes directly with Undo restoring the card; that the closing answer keeps the task open while the reply box holds edited words (CONTROL-31); and that every action control stays within the card without overlap or horizontal overflow.

```
node tests/browser/answer_draft.cjs
```

It prints one line per check and saves screenshots in its work folder.
