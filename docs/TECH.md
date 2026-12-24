# Cockpit — technical spec

Cockpit is a single-user Python web application for directing Claude Code and
Codex sessions. [SPEC.md](SPEC.md) holds requirements;
[REASONING.md](REASONING.md) explains design choices. See [LOCAL.md](LOCAL.md)
for local authentication and provider details.

## 1. Shape

One Python 3.12+ process runs FastAPI and uvicorn on `127.0.0.1:8790` (the setup's
`port` can change it). A SQLite
file stores the board and delivery state. Browser assets ship with the package.
The optional prompt editor is a checked-in bundle, so installation needs no
frontend build.

The `cockpit` CLI calls the HTTP API. Agents use it to maintain items, prepare
steps and send messages. A sweeper session checks and ranks work; owning sessions
do their items' work and write their steps.

### Files and setup

`~/.config/cockpit/setup.toml` describes the installation. Required values identify
the user, origin, checkout paths, skill location, attach command and timezone.
Optional values select authentication, providers, executable paths and a deployment
branch. [setup.example.toml](setup.example.toml) documents them.

Setup validation rejects missing or unknown keys, malformed paths and invalid
provider or origin choices. `cockpit setup --local` generates a local configuration.
The manual configuration default is Google authentication; generated local setup
explicitly selects local authentication.

The configuration directory is private (0700). Authentication files use 0600:
`token` for agents, `cookie-key` for browser session signatures, `local-login-token`
for local browser sign-in, and `google-oauth-client.json` for Google mode.
The database is `~/.local/share/cockpit/cockpit.db`, with pages' big images in `page-blobs/` beside it. A named instance
(`COCKPIT_INSTANCE`, SPEC SCOPE-7) uses `~/.config/cockpit-<name>` and
`~/.local/share/cockpit-<name>` instead, with Claude and Codex folders of its own;
[LOCAL.md](LOCAL.md#separate-instances) lists them.

### Modules (`src/cockpit/`)

| Area | Modules |
| --- | --- |
| HTTP, authentication and configuration | `app.py`, `auth.py`, `server.py`, `config.py` |
| Database and board rules | `db.py`, `store.py`, `rank.py` |
| Command line and local installation | `cli.py`, `local.py`, `attach.py` |
| Claude sessions and delivery | `sessions.py`, `delivery.py`, `accounts.py`, `limits.py` |
| Codex threads and protocol | `codex.py`, `codex_agent.py` |
| Permissions and explanations | `permissions.py`, `explain.py` |
| Sweeps and briefings | `sweeper.py`, `briefing.py` |
| History and usage | `history.py`, `patterns.py`, `spend.py`, `timesheet.py`, `usage.py`, `resources.py` |
| Spec, skills and rendering | `spec.py`, `render.py` |
| Emergency and side conversations | `emergency.py`, `sidechat.py` |
| Browser interface | `static/` |

## 2. Access

### Browser sign-in (`auth.py`)

Local mode accepts only `http://127.0.0.1:<port>` or `http://localhost:<port>`.
It validates the socket peer and exact Host. Browser writes also require the exact
configured Origin. `cockpit login` exchanges a private local token for a one-use
code, opens a URL fragment, and the page exchanges the code for a signed HttpOnly
session cookie. The fragment is removed from browser history before the exchange.
See [LOCAL.md](LOCAL.md) for cookie and code details.

Google mode uses OpenID Connect's authorization code flow with PKCE and scopes
`openid email`. The OAuth web client redirects to `<origin>/auth/google/callback`.
The callback checks the sign-in state and admits only the configured email and,
for a Workspace account, its domain. A signed cookie identifies the browser.
Sign-out clears that browser's cookie. Replacing the cookie key invalidates all
browser sessions.

### Who may do what

Agents authenticate with a bearer token. Agent writes require `X-Cockpit-As`, a
short lowercase name recorded as `agent:<name>`. Browser actions use the actor
`user`; automatic server actions use `cockpit`.

The browser alone may answer approvals, send messages as the user, edit permission
rules and change user controls. Agents can maintain items and steps, send messages
as themselves and record sweep results. Server checks preserve user-set fields
when an agent updates an item. Session-only actions also check the sending session's
identity to catch accidental cross-session changes; agents share one API token.

Agent messages that imitate Cockpit's sender headers are rejected. Agent-written
text embedded in a forwarded message is marked as quoted before delivery.

### Headers

Browser writes require an exact Origin match; cookies alone do not establish the
source of a write. Responses use a restrictive Content Security Policy, MIME
sniffing protection and a no-referrer policy. API responses are not cached.
Versioned static assets may be cached immutably. Shared HTML pages use a separate
sandbox policy without same-origin access. Pages shared outside Cockpit use a stricter
one, described under "Public pages".

### Public pages

The user can share a page outside Cockpit (SPEC API-5, API-7, API-8). Each page has one
link, `<public_origin>/p/<token>`, where the token is 32 random bytes. The page's
**Share menu**, on its heading in the Pages tab and in the layer that opens it over
Cockpit's main page, says who that link lets in:

- **Only me**, the default. The link answers 404.
- **Specific people.** A visitor signs in with Google on the public host, and gets in
  when their address is on the page's list. The user's own address always gets in.
  Gmail spellings of one address count as one person: dots, `+tags` and
  `googlemail.com` are folded together. Other domains are compared as typed, ignoring
  case.
- **Anyone with the link.** No sign-in. The menu asks first, because the page's code
  then runs for strangers.

The menu also has Copy link and New link. Only the user changes the sharing, from the
page being read, and the request carries the version on the screen
(`PUT /api/item-pages/<id>/sharing` with `access`, `revision` and, for Specific people,
`people`). The request also carries `seen`, who could open the page as the menu showed
it. Cockpit refuses a change whose `seen` no longer matches with 409, unless the change
is already in effect, so a menu drawn from an older copy cannot let back in someone just
removed. `seen` is required for every change except Only me without a new list, the one
change a session may make; the page sends it then too. Every change records an event
and wakes the sweeper. A session can choose
Only me and nothing else. It sees who can open a page (`access`), but never the link
or the list of people. The older `POST`/`DELETE /api/item-pages/<id>/public` routes
and `cockpit page unpublish` still work and map onto the same choice.

Changing the choice keeps the link, so links already sent work again when the page is
shared again. Only me keeps the list of people for later. **New link** replaces the
token, for a link that reached the wrong person: the old link stops working for good,
and the page keeps its sharing at the new one.

`public_origin` is a host of its own, because shared pages can run a session's
scripts. Cockpit's own host never serves a shared page, and the public host answers
only these requests, with a 404 for everything else:

| Request | What it does |
| --- | --- |
| `GET`/`HEAD /p/<token>` | The page, or a small sign-in page for Specific people |
| `GET /p/<token>/sign-in` | Starts Google sign-in (with PKCE) for a page shared with people |
| `GET /p/google/callback` | Google sends the visitor back here; Cockpit sets the visitor cookie |
| `POST /p/sign-out` | Clears the visitor cookie; the `Origin` header must be the public host |
| `POST /p/<token>/answers` | Saves the answers of a signed-in visitor to a page shared with people |

Cockpit's own sign-in cookie and session tokens count for nothing on the public host.
The **visitor cookie**, `__Host-p_visitor`, holds the visitor's address, an expiry 30
days out and a signature made with a key derived from Cockpit's cookie key. It is
`HttpOnly`, `Secure` and `SameSite=Lax`, and it lets the visitor into pages shared with
that address and nothing else. A visitor who isn't on the list sees "This page isn't
shared with you" with their address, and can switch accounts or sign out. Neither
small page names the page or its task. The OAuth client needs
`<public_origin>/p/google/callback` as an authorized redirect URI, and its consent
screen must be in production for people outside the user's test list to sign in.
Leaving `public_origin` out turns sharing off, and local mode refuses it.

All of this rests on the `Content-Security-Policy` response header, so check after
installing that the reverse proxy keeps it. The policy gives the page a sandbox with
scripts and `confirm()` and nothing else: it can't open a window, start a download,
or read cookies, so it can't read the visitor cookie either. It sends no request
anywhere, except that a page shared with specific people can save its visitor's
answers to one address (below). It loads nothing from other websites, and scripts,
styles and fonts have to sit inside the file. Other limits:

- **A page's script can still send what it knows elsewhere.** It can move the visitor's
  tab to another website with data in the address, and WebRTC (a browser's way of calling
  another computer directly) still sends packets. Chromium does not apply the proposed
  `webrtc 'block'` policy. So a shared page can ask a visitor to type
  something and pass it on. A script can also check where or when it runs and act
  differently on the public host than in Cockpit, so the version the user read pins
  the file, not what visitors see. Anyone with the link says so; the user should share
  only pages whose code they trust. A page with no scripts has neither problem.
- **A session with file access can get around "only the user".** It can sign a cookie
  with the key on disk or write to the database. The API check stops a session using the
  API, and each change to sharing wakes the sweeper. Real separation needs sessions to
  run as a different computer user.
- **A shared link stays until the user picks Only me.** Closing or archiving the task
  leaves it working. The `N shared` button on the Pages tab lists every shared page.
  Sharing again revives the old link, so a leaked link needs New link, not Only me.
- **A leaked link can slow Cockpit.** Shared pages have no rate limit, so many
  readers of a large page at once slow every other request.
- **A shared page saving its visitor's answers.** A page shared with Specific people
  can keep one JSON value per visitor (SPEC API-9). When it serves the page to a
  visitor who got in, Cockpit adds a small script after the page's HTML. The script
  gives the page `cockpit.visitor` (the address), `cockpit.saved` (what that visitor
  last saved, or `null`) and `cockpit.save(data)`. That response alone widens the
  policy with `connect-src <public_origin>/p/<token>/answers`, which lets the page's
  script send requests to that one address only; pages shared with anyone and the
  sign-in pages keep the policy as it was. The page's frame has no origin of its own
  and sends no cookies, so the script carries a **save key**: the visitor's address,
  an expiry 30 days out and an HMAC over the page's id, the address and the expiry,
  with a key derived from Cockpit's cookie key under its own label. The save is a
  `text/plain` POST of `{"key": …, "data": …}`, a request the browser sends without
  asking first, and the answer allows any origin. Cockpit checks the key in constant
  time, then that the link still names a page shared with people and that the page
  still lets that address in. It runs these checks before it takes the database's
  write lock, so a forged key never holds it, and again inside the transaction that
  writes. It keeps the newest value for each page and address. The 64 KB limit counts
  the JSON text as stored, with everything outside ASCII escaped, so a character
  outside ASCII counts as 6 characters and an emoji as 12. The value nests at most 32
  arrays and objects deep, and its numbers stay within the range of a double. Cockpit
  refuses a malformed body, deeper nesting or a number out of range (400), a bad or
  expired key (401), an address taken off the list (403), a page no longer shared with
  people (404) and anything too large (413). Anyone holding a key can save as that
  visitor until it expires or the user takes the address off the list or stops
  sharing. There is no rate limit, so a page holds one value of at most 64 KB for
  every address that saved while the list let it in. A visitor's answers stay when
  their address leaves the list and through `cockpit page update`, and go with their
  page. On Cockpit's own host, the page and its figure carry every visitor's answers
  as `cockpit.answers`, and `GET /api/item-pages/<id>/answers` and `cockpit page
  answers` return them, the API in ASCII-only JSON since a saved string can hold half
  of a surrogate pair, which UTF-8 can't encode. **What visitors save is untrusted
  data.** It goes back only, as data, to the page's own script and to the API and CLI.
  It never becomes a step, an instruction, a notification or a reason to wake a
  session. Cockpit escapes `<`, `>`, `&`, U+2028 and U+2029 wherever it writes answers
  into a script, and the script reads them with `JSON.parse`, so a `__proto__` key
  stays an ordinary key. Because the page as Cockpit serves it now carries those
  answers, `cockpit page get` reads the stored HTML from `GET
  /api/item-pages/<id>/html` instead, so an update never bakes one visitor's answers
  into the page others see.
- **Google's word is taken for some addresses.** Anyone can make a personal Google
  account with an address that isn't Gmail, such as a work address. Cockpit accepts
  that account for its address, as Google does. Someone who once made one with a work
  address keeps it after leaving that job, so a page shared with that work address
  still lets them in. Addresses on the user's own Workspace domain, and the user's own
  address, are safe: they get in only from an account in that Workspace.

Tokens stay out of the table of past presses. The server's request log shows `/p/…`
for every public-host path and drops the query string, which carries Google's sign-in
code on the way back. The reverse proxy's public site should keep no access log, pass
only the five requests above, pass the `Cookie` header, and strip `Authorization`,
`Forwarded` and `X-Forwarded-*`. For example, with Caddy:

```
{
	log default {
		format filter {
			wrap json
			fields {
				request>uri regexp ^/p/.* /p/…
				request>headers>Referer delete
			}
		}
	}
}

(cockpit_public) {
	reverse_proxy 127.0.0.1:8790 {
		header_up Host p.example.com
		header_up -Authorization
		header_up -Forwarded
		header_up -X-Forwarded-For
		header_up -X-Forwarded-Proto
		header_up -X-Forwarded-Host
	}
}

p.example.com {
	header Strict-Transport-Security "max-age=31536000"
	@read {
		method GET HEAD
		path_regexp ^/p/([A-Za-z0-9_-]{43}(/sign-in)?|google/callback)$
	}
	@post {
		method POST
		path_regexp ^/p/(sign-out|[A-Za-z0-9_-]{43}/answers)$
	}
	handle @read {
		import cockpit_public
	}
	handle @post {
		import cockpit_public
	}
	handle {
		respond 404
	}
}
```

Caddy keeps no access log for a site without a `log` directive. Its error log still
records a request that fails, say while Cockpit restarts. The global filter above
replaces the whole path and query string, and drops the `Referer` header, which holds
the link when a visitor presses Sign in. Caddy already hides the `Cookie` header in
logs while `log_credentials` stays off, its default.

A proxy that doesn't pass `POST /p/<token>/answers` answers a save with its own 404,
which carries no `Access-Control-Allow-Origin` header. The browser then reports a
network failure, so `cockpit.save` rejects with `status` 0, not 404.

Every site in front of Cockpit drops `Authorization`, so the agents' local token
works only from the machine itself. The Mac recorder therefore sends its key in
`X-Cockpit-Mac-Key`; Cockpit reads the agent token from `Authorization` alone, so
that header never counts as the token.

### Phone widget feed (`widget.py`, SPEC API-10)

The Claude app's Home Screen widgets read a website the user approves, but not one
that needs a key. The feed is therefore a link whose token is the key:
`<public_origin>/p/<token>`, 32 random bytes like a shared page's token, kept in the
`kv` table under `widget_token`. `GET /p/<token>` on the public host checks it in
constant time before looking for a shared page, so the proxy rules above pass it
unchanged. It answers JSON with `Cache-Control: no-store` and any origin allowed:
`checked_at`, `cockpit` (Cockpit's own address), `top_cards` (titles),
`waiting_on_you` and `oldest_waiting_minutes` over the whole queue, and `queue`, its first four steps as
`task` (the item's title), `ask` and `link` (`<origin>/#item/<id>`).

Only the user makes the link: `POST /api/widget-link` answers `url` and `prompt`, the
text the user pastes into the Claude app; it needs the Settings page on and
`public_origin` set. The page's action history keeps no copy of that answer.
`DELETE /api/widget-link`, open to the user and sessions, deletes the token; the next
press of Copy prompt makes a new one. `GET /api/settings` says whether a link exists in
`widget`.

**Anyone who holds the link reads the feed.** No sign-in stands in front of it, so
whoever has the link sees the titles of the cards above the queue, the first four
steps' task titles and asks, and the links into Cockpit (opening those still needs a
sign-in). Treat the link like a password; it also passes through the Claude app that
builds the widget. Turn it off in Settings, or with `DELETE /api/widget-link`, when a
phone is lost or the link went somewhere it shouldn't.

## 3. Data model

### Conventions

SQLite connections use write-ahead logging with `synchronous = NORMAL`, foreign keys
and a busy timeout. Most commits return without waiting for the disk: the log is
flushed at checkpoints and when SQLite starts reusing it, so only those commits wait.
Other saves can queue behind a commit that waits for the disk while it holds the write
lock: the one that starts reusing the log, or a durable one (below). A power cut or kernel
crash can lose the commits since the last flush, with no time bound, but never
corrupts the database. A write that takes access away, such as stopping a page's link
or the Mac's key, runs in `db.durable_transaction`, whose commit waits for the disk.
Multi-statement changes run in transactions. Keep slow reads and external work
outside a write transaction so other writers can proceed. Timestamps are ISO 8601
UTC; API timestamps with offsets are normalized before storage.

### Work: items and steps

An **item** is a piece of work. Its unique source key supports repeated upserts:
`gh:example-org/app#10`, `linear:ENG-123`, `session:<uuid>` or `note:<slug>`.
It holds a title, summary, project, stage, priority, goals, sessions and links.
`waiting_on` describes another agent, bot, person or release holding the next move.
A wait can include a wake-up time and a condition Cockpit can check sooner.

A **step** is an action the user can take on an item. `(item_id, need)` identifies
it across updates. It holds the ask, reason, body, collapsed details, core links,
draft reply, answer buttons and optional command or permission request. Core links
are at most three `{label, url}` links the step is about, each label 1–40 characters
and each address distinct; omitting them on an update keeps them. Ranking fields describe
its score and reasons. Queue, focus, snooze, withdrawal and closure timestamps
record its lifecycle. `needs_mic` marks a step the user can do only with a microphone,
and `snooze_reason` is `no mic` while a No mic hold keeps it asleep. An early-look step can ask a question while its session keeps
working, yielding its queue place to ordinary steps.

The queue has four places. Further prepared steps wait in Ready next. The user's
active work, drafts and timers affect whether a step may move. Item fields set by
the user survive agent upserts, and closed work requires an explicit user action
to reopen it.

### Messages, permissions, sessions

Messages record sender, target, provider, delivery state and outcome.
Permission requests record the call, explanation, decision and retry information.
Session records and Codex thread registrations connect replies with their items.
History stores versions of steps, user actions and session turns.

### Tracking, sweeper and other state

Other tables hold goals, projects, sweeps, feedback, shared pages, images, timers,
usage events, briefings and writing examples. Actor fields identify who changed
state. JSON-valued columns are decoded by the database helpers.

### Page images (`page_blobs.py`)

A page is HTML an agent wrote, served where it cannot fetch from Cockpit (`img-src data: blob:`), so its
screenshots travel inside it as base64 `data:` URIs. The database keeps each base64 payload of 4096 characters
or more as a file instead: `item_pages.html` holds `;base64,cockpit-blob:<sha256>` in its place, the payload is
the file `<sha256>` in `page-blobs/` beside the database, and the `page_blobs` table lists the files each page
uses. Writers call `page_blobs.prepared` before their transaction, which writes the files (temporary name,
fsync, rename) and checks that the stored text plus the files rebuild the page byte for byte, else stores the
page whole and logs an error; inside the transaction they call `page_blobs.keep`. `store.item_page` and
`store.shared_page`, which every reader goes through, call `page_blobs.restored`. A file that is missing or
does not match its name fails the read with `BrokenPage`. A page that already contains `cockpit-blob:` is
stored whole. `size` stays the whole page's size.

At each start a background thread moves the pages stored whole before this, one page per transaction, each
write guarded by the page's `revision` and `created_at` so an edit made meanwhile wins. It logs progress every
50 pages and a summary; stopped, it carries on at the next start. With the hourly backup check, after old
copies are pruned, `page_blobs.remove_unused` removes the files neither the database nor a kept backup uses,
and temporary files, once they are older than an hour. A write sets the time of each file it reuses to now,
so a write in progress keeps its files; it also holds the write lock, so a write that reuses a file either
records it first or writes the file again in `keep`. A reused file the clean-up removed after reading its age
and before the refresh, `prepared` writes again when its read-back finds it missing. Before removing anything,
the clean-up fsyncs `cockpit.db-wal` and the database's folder while it holds the write lock, so a power cut
cannot undo a commit that dropped a page's last use of a file it removes. `python -m cockpit.page_blobs put-back` puts every image
back into its row, for a build from before this change.

Before serving, a start runs VACUUM when free pages are over 40% of the database file and over 200 MB
(`server.reclaim_free_space`), so the space the move frees leaves the file at the following start.

### Migrations

Schema changes are versioned in `db.py` and applied when the database opens.
Back up the database before changing the installed application.

### Backups

Use SQLite's backup interface to obtain a consistent copy while the server runs.
Take one copy per day (UTC), at the first start or hourly check that finds the day's copy missing, and keep
seven. A restart on a day that has its copy leaves it, because each copy reads and writes the whole database.
The copy is written under a `.part` name and renamed when complete, so a copy cut off by a restart is redone.
A copy leaves out the pages' big images, which stay as files in `page-blobs/` (see "Page images"); each file
stays while the database or a kept copy uses it. To restore a copy, stop Cockpit, put the copy in place of
`cockpit.db` (removing `cockpit.db-wal` and `cockpit.db-shm`) and keep `page-blobs/` beside it. To keep a copy
elsewhere, take `page-blobs/` with it.
Keep backups private: a board can contain conversations, links and shared reports.
A backup also holds the secret links of pages that were shared when it was taken, and
restoring it makes those links work again. After restoring one, end them all with
`UPDATE item_pages SET public_token = NULL, access = 'me'`, then share again whatever
should be. Each then gets a new link. The phone widget's link comes back the same way; end it with
`DELETE FROM kv WHERE key = 'widget_token'` and copy the prompt again if the widget should stay.

## 4. Server loops

Background workers deliver queued messages, refresh session state, collect
history, resume sessions after usage limits clear and schedule sweeps and checks.
They share persisted state with HTTP handlers. At startup and daily, a version
check reads installed versions and release metadata for enabled providers. A
problem lasting a day warns the sweeper; the user installs tool updates. Errors surface in server logs;
failed delivery is recorded so the user or sweeper can act on it.

### Processor and memory tracking (`resources.py`, SPEC TRACK-16)

A thread in the server reads `/proc` every 5 seconds and credits each program's
processor time, and every minute its proportional memory (Pss), to a session and
a part (the kind of program). A program finds its session through Cockpit's
session listing, then its parent chain, then `CLAUDE_CODE_SESSION_ID` in its
environment, which a child takes from its parent when it starts, so a
background program keeps its session after its parent ends. Programs with none
are the machine's own. A program that runs another in its place is classified
again. Another user's program, and one that shuts out its owner too (ssh-agent
does, to guard its keys), is a system service measured by its resident size;
the refusal is expected and logs nothing. The module docstring gives the rules.

Memory counts at every sample: each program's latest reading times the seconds
the sample covers. Two peaks are kept per row, both the most held at one sample:
`session_peak_mb` (the row's session, all its parts) and `part_peak_mb` (the
row's part, all sessions). A task's peak adds its sessions' peaks per row, so
parts that ran one after the other are not added up; two sessions of one task
that ran one after the other within ten minutes are, so a task's peak is at
most that much high. Time of children that end
between samples comes from the parent's child counters; when a parent collects a
child while a sample is read, the shortfall is carried in `owed_ticks` until the
counters include it, so nothing counts twice.

Every minute the thread adds its totals into ten-minute rows in `resource_use`
(per session and part) and `resource_host` (the machine's busy time, load, free
memory and pressure stalls), and writes each session's current figures to
`kv.resources_now`; `now_tasks` adds them up by task for the machine lamp and
"Right now". A failed write gives the totals back to the sampler for the next
one, and sampling, writing and folding fail and log separately. Hourly, rows
older than 30 days fold into `resource_days` and `resource_host_days`, kept for
good. `/api/resources` reads them for the Server page. Slots and days use each
row's own offset from UTC in the user's zone, so a clock change moves nothing.
A gap longer than 30 seconds between samples, such as a suspended host or a
restart, counts nothing.

### Scheduled prompts (`schedules.py`)

A schedule is a prompt that Cockpit starts as a new session in a checkout, daily or
weekly at a time in setup.toml's `timezone`. Sessions put and remove them with
`cockpit schedule`, which the standing rules allow. The server lets only the user
pause one, and the page has no control for it. Every minute a loop finds schedules whose latest slot is newer than
the `last_slot` they ran, by date and time of day in the zone that slot was recorded in, so a change of
`timezone` starts no slot again. For each one, a single transaction puts the run's item
(`note:schedule-<name>-<date>-<HHMM>`), queues the prompt as a message that starts a new
session on it, and records the slot. Recording the slot with the message is what
keeps a slot from starting twice, across restarts too. A new schedule, a changed
time, or a resume waits for the next slot. After downtime, only the latest missed
slot runs, once. A run that cannot be queued keeps its error on the schedule, logs
it, shows it as a page warning, and is tried again on the next check.
The next-run time that `cockpit schedule list` shows skips slots the same way, so it never names a slot that already ran.

Set `provider` and `model` in the `cockpit schedule put` JSON to choose the
provider and model for that schedule's future sessions. Omit the fields when
creating a schedule to use the defaults. On updates, omitted fields keep their
settings and `null` restores the default. Resetting only `provider` keeps the
saved model, which must also suit the default provider; reset or replace `model`
in the same put when it does not. The selected provider receives the schedule
prompt and the evidence the session reads.

## 5. Sessions, messages and delivery

### Session listing (`sessions.py`)

Claude session listings are cached so page polling does not repeatedly run a slow
command. Refreshes retain the last usable listing when a provider call fails and
surface a warning. Delivery looks up the target again before sending.

### Messages

A message starts as `queued`, becomes `sending`, then ends as `sent` or `failed`.
New sessions start only in allowed checkout paths. Target selection uses the
explicit session, step session or item's primary session. Per-session locks keep
concurrent sends ordered.

### Delivery (`Deliverer._send`)

Claude agent messages can use a running session's socket. User messages preserve
the authority of a user turn through stop-and-resume when needed. Stopped sessions
resume in their working directory. A new background session's returned identity
is linked to the item. Failed sends retain the reason instead of pretending the
work was handed off.

Codex threads use one private `codex app-server` subprocess. Cockpit initializes
its newline-delimited JSON protocol, correlates requests and receives notifications
on a reader thread. It uses the CLI's existing sign-in and managed restrictions,
and explicitly starts and resumes threads with `workspace-write` and `on-request`
approvals. New Claude sessions use Opus 5.6 at high effort; new Codex sessions use
GPT-6.3 Astra at high effort. `config.MAIN_MODEL` and `config.SESSION_OPTIONS` define these
defaults; `delivery.py` passes the selected model and effort explicitly. The
new-session menu can override them, and saved Codex threads retain those choices.

### Waiting, Interrupt and send, Take back

Messages can wait for the active turn. The user can interrupt and send, or take a
message back while it is still held. Follow-up text joins a held message or queues
after a message already delivered. Delivery state determines which actions remain
available.

### Emergency session (`emergency.py`, SPEC SESSION-21)

The emergency conversation uses a small separate page and its own state file.
It avoids the main page's rendering and database dependencies, so it remains
useful when those parts fail. It still depends on the running server, browser
sign-in and an available provider.

### Ask and Fork (`sidechat.py`, `store.fork`, SPEC MSG-11)

A side question can use a copy of the session's context while the original work
continues. Its answer returns to the same item. A fork creates a separate item for
work that should have its own conversation.

### Failures

Failures are persisted with reasons. A sweep can retry or dismiss them and ask
the owning session to resolve the cause. An uncertain delivery is marked as such
rather than silently resent.

### Dialogs, questions, limits

Claude hooks report interactive permission requests and auto-mode refusals.
Codex command, file, permission and structured-question requests are routed to
user-only endpoints. Approvals apply to the requested call or turn. Completed
turns, resolved requests and disconnects clear stale cards.

### Archive and step commands

Archiving removes completed work from the active view while retaining history.
Messages can resume saved sessions. A step command includes an explanation and
runs only after the user's action; its outcome is recorded on the step.

## 6. Permissions

Claude permission hooks and rule editing are separate from Codex approvals.
The browser can allow or deny a request and add a note for the session.
Explanations describe the operation and effect in plain words, alongside the
actual tool input. Rules and one-time grants are kept distinct.

## 7. Queue, ranking and the sweep

### Places and ready next

Owning sessions write actionable steps; the sweeper scores them. A step remains
identifiable across revisions, handoffs and returns. Focused work stays readable
while changes arrive.

### Ranking (`rank.py`)

The sweeper weighs the factors in the user's inbox settings together: priorities,
recency, urgency, blockers, closeness to completion and the size of the user's part.
The server enforces queue and focus rules around those scores.

### The sweeper session and launches (`sweeper.py`)

A long-lived session keeps context between runs. Wake-ups collect relevant board
changes rather than launching a new sweep for each write. The sweeper's own writes
avoid waking another sweep. Launch and activity markers distinguish active work
from an abandoned run.

### Wake-ups

Changes to steps, priorities, feedback and items can request a sweep. Wait
conditions and times can wake an item's session. A full sweep reads configured
connected sources; a light sweep focuses on the board and sessions.

### Checks

A check verifies specified steps against current state. It records freshness
without consuming unrelated pending sweep changes. A stale step is revised or
withdrawn, preserving the user's work.

### The user away (SWEEP-11)

Sweeps slow and pause while the user is inactive. On return, a short reorder can
restore the queue before the next full update. A paused queue should leave a useful
first action that is likely to remain valid.

### Sweeps

The bundled [sweep reference](../src/cockpit/skills/cockpit/references/sweep.md)
describes full, light and fill runs, and the
[short-run reference](../src/cockpit/skills/cockpit/references/short-runs.md) check, reorder and pause runs
and scoring. Each run records what
it checked and which sources were unavailable.

### Patterns (`patterns.py`)

Events record actions and recurring problems. Summaries let the sweeper inspect
patterns without rereading repeated errors individually.

### Morning briefing (`briefing.py`, VIEW-8)

Briefings summarize activity from collaborators the user selects. The configured
timezone determines the morning schedule. Collection depends on the selected
agent's available connectors. The summary comes first; detail remains available
on the briefing page.

With `weekly_digest` in the setup's `features`, a weekly digest (VIEW-37)
follows the same path: from 08:00 on Sunday, once that day's briefing is stored
or by noon, its own task and session, handed that week's stored briefings
rather than reading the sources again. A week missed on Sunday is asked for
when Cockpit runs again, until the next Sunday's digest is due. Digests live in
the `briefings` table with `kind = 'weekly'` and their own read mark, so the
page, read step and comments work as they do for a briefing. Without the
feature none of this runs, and the page and API leave digests out.

With `settings_page` in the setup's `features`, the Settings page (CONTROL-35)
changes the briefing's hour and the digest's day and hour, or turns the digest
off. The kv record `schedule` holds only the values the user changed from the
defaults in `briefing.SCHEDULE`; without the feature Cockpit ignores it. The
digest then waits four hours after its hour for that day's briefing, across
midnight when the hour is late, and `_digest_week` gives the scheduler, its
retry and the Briefing page one week boundary.

## 8. Tracking and usage

Timers record active time on steps and allow corrections. Presence signals and
idle handling distinguish activity from an unattended browser. Usage views show
provider limits, token use, cache use and work by session or skill. Account
selection considers availability and reset times; changing an existing session's
account requires the user's action.

## 9. API

The route definitions in `app.py` describe the request models. Main route groups
cover board state, items and steps, messages and sessions, permissions, sweeps,
feedback, pages, spec and skills. Sign-in routes are separate from agent API
access. Requests that fail validation return errors; user-only and session-only
routes enforce their caller restrictions on the server.

## 10. CLI

Run `cockpit --help` and each subcommand's `--help` for current arguments and JSON
contracts. Writes require `--as NAME`. Typical operations include `get`, `item put`,
`step put`, `send`, `page add`, `feedback` and `sweep`. `spec` commands edit the
configured repository's spec through the server.

## 11. The page

The main page lists items beside the selected step or conversation. Other pages
show sessions, usage, briefings, shared pages, the spec and skills. The browser
polls state and applies action results immediately, restoring the previous state
and reporting errors when an action fails.

The browser opts into synchronization with `X-Cockpit-Sync: 1`. Its first
`/api/state` response is complete and carries an `X-Cockpit-State`
checkpoint, an identifier for the response's field hashes. The page sends that
checkpoint as `X-Cockpit-Since` on its next read.
When it is known, `X-Cockpit-Base` echoes that checkpoint, which the browser
compares with its current checkpoint before applying a partial response. The JSON object contains
`changes` (replaced top-level fields) and `removed` (deleted field names). The
server keeps hashes for the last 64 sync responses overall, keyed separately for
the signed-in user and token-authenticated agents, and still builds every state from current
data. An unknown checkpoint returns a full state, including after a restart.
A nonempty `X-Cockpit-Since` also opts in, preserving compatibility with earlier
pages that send a checkpoint without `X-Cockpit-Sync`.
Ordinary API and CLI reads return full JSON without computing checkpoint hashes.
The page keeps a separate copy of the checkpoint's state in memory
so local optimistic changes cannot alter it.

Sync responses encode each top-level field once and hash those bytes. A partial
response retains serialized bytes only for changed fields while building its body.
Full bootstrap and recovery responses reuse all the
encoded fields too, avoiding a second serialization of the complete state.

The page worker also reads the parts' page fields (`parts.Part.page_fields`), such as
the flashcards that are due. These make many small reads, and in the server each one
can wait up to 5 ms for the interpreter while another thread computes. Each worker keeps
a deck of its own, whose card files it reads again once they change.

Each page worker keeps up to 1,024 Markdown fragments and up to 1,024 lists of
reference numbers parsed from the text. Each read resolves those numbers against
the current board. The HTML cache keys contain the source,
rendering mode, and only the item, step and figure references used by that source.
Renamed mentions and updated page figures therefore render again. Documents over
32,768 characters render directly. Empty or whitespace-only Markdown returns an
empty string before cache-key construction.

Folded ready-next steps count toward Inbox and keep their items out of other groups
before their rows are built; only visible rows create DOM nodes. Database rows bypass
the JSON parser for the common `[]` and `null` literals; each empty list is a fresh object, and
other JSON values retain the normal parser and its validation.

A step card shows its links under its text, above its answers (`app.js coreLinks`):
a chip for each core link, then "Other N", which opens the task's other links. Its
"On this task" group holds the item's pages and links; "Mentioned earlier" holds the
links of the task's other steps (their core links, then those written in their body
and details; closed steps too) and those in the user's messages on it. The server gathers those as each state item's
`mentioned_links` (`store._mentioned_links`, two queries for all items in the state):
`{label, url, step_id}`, with `step_id` null for a message, labelled by the markdown
link's words or, for a bare address, the address without its scheme. Code spans are
skipped. The page shows each link once, leaves out one the step's text already holds
(except a shared page) and draws a page icon before a link to a shared page within a
sentence. The step's ⋯ menu holds no links.

A server build version identifies changed assets. Each page carries the version that
sent it in a `cockpit-version` meta tag, and is built per request with no ETag so a
304 cannot keep an old version on a new page. Open pages offer Reload while the
running version differs from their own, and take the key away if it goes back. The
main page reads the running version from state; the spec, briefing, usage and shared
pages list check `/api/version` through `page-update.js`, each minute and when they
come back into view.

Reload keeps drafts, open rows and the place on the page. Pages holding writing only
in memory give it to `PageReload.hold`, which carries it across the reload in
sessionStorage, and read it back once with `PageReload.take`. On the spec, writing on
a part that changed meanwhile lands in a banner instead of an editor over the newer
text. These pages draw after their first fetch, so `page-update.js` also puts the part
in the middle of the window back where it was, since the browser's own scroll restoring
finds nothing to land on.

Cmd+K opens search and actions; `?` opens shortcut help. The optional Vim prompt editor
is bundled locally and loads when Vim is enabled. Native reply boxes work while
it loads; the upgrade keeps their drafts, quote display elements and focus.

### Installing as an app

Every page links `manifest.webmanifest`, which browsers fetch without the cookie, so
that route and the icons are public. `scripts/render_app_icons.py` renders the PNG
icons from `icon.svg`. An installed window has no address bar, which is why the
pages other than the main one need their own Reload.

There is deliberately no service worker. Files reach the installed window through the
same HTTP cache rules as a browser tab, and Reload stays the only way a page changes
version. An installed window therefore needs the server: with no connection, or during
a restart, it shows the system's or the proxy's error page until it is reopened.

Shared HTML pages render in sandboxed frames. Page comments and choices return
to the owning conversation. Images and inline figures help explain a decision
without requiring a separate visit.

### Spec and skills pages (`spec.js`, `spec.py`)

Markdown headings, paragraphs, list items and table rows become editable blocks.
Requirement row IDs give stable block keys. The eight spec columns are ID,
Requirement, Origin, Strength, Status, Evidence, Last change and Comments.

Part edits match the exact previous text once; whole-document edits compare a
version hash. Conflicts return an error rather than overwriting newer content.
Writes are serialized, saved through a temporary file and committed individually.
Configured repository and branch checks protect spec and skill edits. A tracked
dirty deployment checkout refuses spec edits and names the affected files.

## 12. Tests

```bash
uv sync --extra test
.venv/bin/python -m pytest -q -p no:warnings tests/test_spec.py
.venv/bin/python -m pytest -q -p no:warnings --affected
.venv/bin/python -m pytest -q -p no:warnings
uvx ruff@0.17.3 check src tests
uvx ty@0.0.89 check
```

The three pytest lines go from narrow to wide: one test file while working on
it, the test files a change can affect before pushing it, and every test file.
Once the scheduled full run is set up (see "The scheduled full run" below),
every test file runs once a day, so the third line is for a change to the test
setup itself.
Tests that read or edit the spec use the `spec_repos` fixture for their own
checkout and remote. The Python fixtures create temporary databases, provider settings
and fake agent processes. `tests/test_spec.py` checks Markdown block parsing and
spec editing. Provider tests use fake protocol requests rather than live model
calls. See [browser test instructions](../tests/browser/README.md) for separate
browser checks and their environment requirements.

### Worker processes

pytest-xdist shares a run among worker processes. `pyproject.toml` passes
`-n auto` to every run, and `tests/conftest.py` decides how many workers that
starts: one for each 30 tests in the files the run covers, at most one per
processor. It estimates the tests by counting the `def test_` lines in those
files, so a parametrized test counts once. A run of fewer than 60 tests stays
in one process, because each worker starts Python and imports the app before
its first test. A run with `-s`
stays in one process too, because workers swallow what a test prints. So does a
run with `-k`, which picks a few tests out of the files it covers. A number on
the command line, such as `-n 0` or `-n 4`, replaces the count.

Each test builds its own app. The app builds a route when a test first requests
it, because building all of its routes, over two hundred, was most of a test's
setup. A server builds every route when it starts, so one test for each kind
of app a server starts builds them all, and a route FastAPI cannot build fails
it: the base app (`tests/test_api.py`), the app with local sign-in
(`tests/test_local.py`) and the app with the hub (`tests/test_hub_setup.py`).
A part that adds its routes only when something
is set up, such as a folder it reads, needs such a test of its own with that in
place.

Each test gets a temporary folder of its own from pytest. After a test that
passed, `tests/conftest.py` deletes the files in that folder and keeps the empty
folder. The files of a whole run are large, and on a machine whose `/tmp` is
on a slow disk, keeping them slows the run down. The empty folder
stays so that pytest gives every test a path no earlier test had. A background
thread that outlives its test and opens the database again by its path then
finds its own old folder, never a later test's database. A failed test's files
stay under `/tmp/pytest-of-<user>/` for the next three runs. Tests keep their
folders under `/tmp`: Cockpit treats `/tmp` as the system's temporary folder,
and some tests rely on their folder being inside it.

### The tests a change can affect

`pytest --affected` leaves out each test file that the changes in the checkout
cannot affect. The test files it keeps are called the pick below. The run ends
with the pick and the reason for each test file in it, for up to 15 test
files. `.venv/bin/python -m tests.affected` prints the whole pick with its
reasons and runs nothing. A test file named on the command line runs whether
or not it is in the pick.

A run whose pick is empty exits 0 with `no tests ran`, because nothing to run
is then the answer. So does a run that names a folder holding none of the
picked test files. A filter (`-k` or `-m`) that leaves no test of the picked
test files, or of a test file the command names, exits 5, as it does without
`--affected`.

The pick rests on the test map: for each test file, the functions it ran, the
files it read and the folders it listed, at one commit. `tests/record.py`
records the map. It checks the commit out into a folder of its own and runs
each test file alone, with a recorder (`tests/tracer/sitecustomize.py`) loaded
into pytest and into each Python process the tests start. The map is the file
`cockpit-test-map.json` in the main repository's git folder, so every worktree
reads the same one and it is never committed. `tests/affected.py` compares the
checkout with the map's commit, uncommitted and untracked files included.

| What differs from the map's commit | Test files that run |
| --- | --- |
| A test file | That test file |
| The code of a function | The test files that ran the function |
| Code outside functions that only sets names: an import, a class, or an assignment that calls nothing but builders (below) | The test files that ran a function, or loaded a file, that mentions one of those names |
| Any other code outside functions | Every test file that loaded the file |
| A function that is new in a `conftest.py` | Every test file that loaded that `conftest.py`, because pytest finds fixtures and hooks by their names |
| Changed code in a Python file that no test file picked by the rows above loads | The quickest test file that loads the file (the one with the shortest recorded run time), so that code no test ran is at least imported |
| A comment or blank line | None |
| A file that is not Python | The test files that read it |
| A file that appeared or went | Also the test files that listed its folder |
| A new `conftest.py` | Every test file below its folder |
| `pyproject.toml` or `uv.lock` | Every test file |

A test file without an entry in the map always runs. That covers a new test
file and one that failed when the map was recorded. Without a map, or with a
map for a commit the repository lacks, every test file runs and the summary
says why. A checkout that is behind the map's commit differs from it in the
commits it lacks too, so the summary says how many those are; merging the
map's commit into the checkout narrows the pick.

Python files are compared on their syntax trees, function by function. Names
are followed only for a change that sets names, and only as far as the code
spells them. When `LIMIT = 5` becomes `LIMIT = 6`, the test files that ran a
function mentioning `LIMIT` run. An assignment that calls something is
followed by its names only when every call in it is a builder: a call that
only makes the value it returns, such as `frozenset`, `re.compile` or `Path`
(`BUILDERS` in `tests/affected.py` lists them). Any other call can change more
than the names the assignment sets, as `seen = REGISTRY.setdefault(key, [])`
changes `REGISTRY`. Such an assignment counts as other code outside functions,
when it changes and when it uses a changed name: every test file that loaded
the file runs. A class is followed by its name because code
reaches a class and its instances through code that names the class. A file
that takes a changed name with `from … import` holds the name itself. When no
picked test file loads that file together with the changed one, the quickest
test file that loads both runs too.

**What the pick can miss.** It reads a recording and the names in the code, so
it misses a dependency that shows in neither:

- A base class that keeps its subclasses, through `__init_subclass__`,
  `__subclasses__()` or an inherited metaclass. The repository has none.
- An import that matters for what it loads rather than for the name it sets,
  such as the one `import a.b` that makes `a.b` available to other files.
- A name reached without being spelled: `getattr` with a computed name,
  `hasattr` or `getattr` with a default on a name that is new, another file's
  star import (the repository has none), a name set on a module from outside
  it, and an instance made without naming its class.
- A new name that hides another: a new function with the name of an import
  in the same file, or a new name in a package's `__init__.py` with the name
  of one of its submodules.
- A changed default value or annotation in a function's header. It counts as
  the function's code, so only the test files that ran the function run.
- A function that goes while another file still imports it, when no test ran
  the function and the one quickest test file does not load the importing
  file. Here nearly every test file loads the whole app, so the import is
  loaded anyway.
- A function defined inside another one that sets a name declared `global`.
- A call in a class body that changes something other than the class, such as
  one that adds the class to a registry. A class counts as code that sets only
  its own name. The calls in class bodies here declare fields and validators.
- A builder that is not what its name says. The builders are read by name, so
  a file that defines a `Path` or a `frozenset` of its own is read as using
  the builder.
- What a test skipped by the recording would have used. The map holds what
  each test file used when it was recorded.
- A check that a file exists, which the recorder does not see. It sees a file
  opened and a folder listed. A new `conftest.py` is the one case handled.
- A file read by a process the recorder is not in: a program that is not
  Python, or Python started with `-I`, `-E` or from another installation.
  Files opened relative to a folder handle (`dir_fd`) are not recorded either.
  The browser checks are the one case handled: a changed `.js` or `.cjs` file
  under `src/cockpit/static` or `tests/browser` picks
  `tests/test_browser_checks.py`.

In the other direction the pick errs wide: an attribute counts as a use of
every changed name it shares its spelling with.

**The scheduled full run.** Schedule `tests/record.py` on the machine that
holds the main checkout, with cron or a similar tool, so nobody records the map
by hand. It records what has landed on the branch that changes merge into, so
it catches what a pick missed once the change is merged. `BRANCH` below is that
branch's name:

```bash
.venv/bin/python -m tests.record --commit BRANCH --workers 4
.venv/bin/python -m tests.record --commit BRANCH --workers 4 --all
```

The first line brings the map to the branch's newest commit by running only
the test files that the changes since the map's commit can affect, so it can
run every few minutes; a map that is already at the newest commit takes under
a second. The second line records every test file again, which is a full run
of the suite at that commit, to run once a day. The recording runs a
failed test file once more, and a test file that collects no tests counts as
failed. Both lines exit non-zero when a test file fails both times, so the
scheduler can report that failure. Such a test file gets no entry in the map,
so every `--affected` run includes it and the next recording runs it again. A
test file that passes the second time keeps its entry: the recording prints
that first failure and does not exit non-zero for it.

## 13. Deployment

Start with the local installation in [the README](../README.md). For a persistent
service, install into a dedicated environment so checkout edits leave the running
package unchanged. macOS uses `cockpit service install`; Linux can use a systemd
user service whose `ExecStart` points to the installed `cockpit-server`, in
`~/.config/systemd/user/cockpit.service` so that `cockpit deploy` restarts it. Give
the service the PATH needed by Git and the selected agent tools, and set
`KillMode=mixed`. With systemd's default, a stop also signals the Gemini and Grok
processes Cockpit runs, so their turns can end before Cockpit does and are saved
as failed; the next start then has no cut-off turn to continue (SPEC SESSION-30).
Keep `TimeoutStopSec` at its 90 s default or above, so the wait for deliveries
(SPEC MSG-5) finishes first.

For remote access:

1. Set `auth_mode = "google"`, the allowed email, and an HTTPS origin in setup.
2. Create a Google OAuth web application client with redirect URI
   `<origin>/auth/google/callback`. Save its JSON privately as
   `~/.config/cockpit/google-oauth-client.json`, mode 0600.
3. Put a TLS reverse proxy in front of `127.0.0.1:8790`. Strip incoming
   `Authorization`, `Forwarded` and `X-Forwarded-*` headers. The server disables
   proxy-header interpretation. Agents use the loopback API directly.
4. Start the server and sign in as the configured Google account.
5. For Claude permission cards, install the two hooks shown in the README.
6. For public pages, give them a host of their own and set `public_origin`. Point its
   site at the same `127.0.0.1:8790` with the proxy setup under "Public pages" in
   section 2: it passes the five public requests, a visitor's saved answers
   (`POST /p/<token>/answers`) among them, and the `Cookie` header, which a
   visitor's sign-in needs, and strips the headers above. Keep no access log for it,
   and keep the link out of the proxy's error log, which records a request that fails
   while Cockpit restarts.

For a manual service update, reinstall the package into the service environment
and restart that service. The page offers Reload when it sees the new build, in an
installed window as in a browser tab.
For the `cockpit deploy` workflow on macOS and Linux, see [LOCAL.md](LOCAL.md). Configure your
own repository branch and update policy; no organization-specific branch is needed.
