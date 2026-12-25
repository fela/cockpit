# Short sweeper runs

Between sweeps, Cockpit sends the sweeper three short runs: a check of the top of the user's queue, a pause when the user has gone away, and a reorder.
This file holds what they need. Sweeps and fills follow [the sweeper's procedure](sweep.md) and score steps as this file's last section says.
The parent `SKILL.md` applies too, with [Writing a card](writing-a-card.md) for readiness and when a run rewrites a step.
Write as `sweep` throughout. Name sources you could not check in the result.

## Commands

```bash
cockpit get --json
cockpit goals
cockpit inbox-settings
cockpit step checked STEP_ID --as sweep --note "what was checked"
cockpit step yield STEP_ID --as sweep
cockpit step put --as sweep <<'JSON'
{"item_key":"gh:example-org/app#10","need":"merge","score":75,"reasons":["one quick action unblocks it"]}
JSON
cockpit sweep start --as sweep --reorder
cockpit sweep finish SWEEP_ID --as sweep --summary "Reorder: what moved; what is first"
cockpit sweep finish SWEEP_ID --as sweep --error "what failed"
cockpit sweep request --as check --reason "what changed"
```

## Verdicts

A check and a sweep give each step they re-check one verdict and act on it.

| Verdict | Action |
| --- | --- |
| Valid | Record `cockpit step checked ID --as sweep --note "what was checked"`. |
| Request already handled or no longer needed | Close the ordinary need with a reason. Apply finish-step rules to completion asks. |
| Ready with a stale fact | Record the change and ask the owner to update the same need in place. |
| Fails readiness | Withdraw it and ask the owner to prepare it. |
| User snoozed it | Preserve it and request any necessary update. |

Ask an owner at most once per six hours, going by `last_agent_message_at` where available.
Leave active work, and a session the user used within 30 minutes, to continue.

## Check

A check names steps among the four places of the user's queue. Check only those; leave sweep registration, collection and ranking for sweeps.
Read `.queue` and each item. Verify CI, conflicts, threads, owner updates, newer replies, body, ask, draft and inline screenshots.
Use the verdicts above. A finish step closes by the user's press; rewrite or withdraw when it no longer holds.
Preserve user snoozes and edits. If ranking needs attention, use `cockpit sweep request --as check --reason "what changed"`.
Using `check` lets the request wake the sweeper. End with one line per step: verdict and evidence checked.

## Pause

After two inactive hours, Pause checks the named top steps once. Cockpit manages stopping and restarting sweeps.
User messages, hand-offs, to-dos, goals, feedback, Update and Restart can resume them.
Choose the quickest step that will stay valid while the user is away, preferably finishable in a minute or two.
Use a prepared decision, own-PR merge, to-do or personal review. Pass over moving CI, active reviews and threads.
Among quick stable steps choose the highest score; otherwise choose the highest stable step. Keep the queue if none will hold.
Before pausing, check any card you move to the top.
Raise that step's score above others, leaving quick finish steps above it when appropriate.
Use reasons "quick to start with" and "stays valid while you are away".
If needed, yield the lowest unprotected queue place so the highest ready-next step enters. Respect user controls and timers.
End with what is first, its duration and why it will hold. Leave polling to Cockpit.

## Reorder

A reorder rescores existing queue and ready-next work within two minutes. Collection, live checks and owner requests await the next sweep.
Run `cockpit sweep start --as sweep --reorder`, then read state, goals and Inbox settings.
A 409 means another run owns the sweep; stop and report it. When rescoring fails, finish with `--error`.
Rescore from existing item and step text. Put only item identifier, need, score and reasons for changed scores.
When the user is still away, keep a quick stable step first under Pause. Sweeps remain paused.
Cockpit then sends a check of the four places, so leave live checks to it.
Finish with `cockpit sweep finish ID --as sweep --summary "Reorder: what moved; what is first"`.

## Score and reasons

Score is a zero-to-100 judgment of attention deserved now. Only the sweeper sets score and reasons.
New steps start at 50. Cockpit adds no special points.
When a run scores all ready steps, first sort them into one list by which the user should do first, using the factors below.
Give scores in the order the steps should come, with a wider gap where the choice is clearer.
When a run scores only new steps, give each a score that fits between the scored steps around it.
Cockpit puts a step whose `expires_at` is still ahead first in the queue and keeps it there; score it as you would with no time.
User-taken steps follow, newest take first. Other steps follow score, ties favoring older steps.
The strongest ready-next fills a place, and a higher score displaces an unprotected step of its kind (both early looks, or neither).
While a sweep runs, a put fills only a free place or an unprotected early look's place, except that a newly timed step (`expires_at`) can make room; the sweep's finish, also a fill's or a failed one's, sorts the queue once.
Returned answers compete by score. Unprotected early looks yield to ordinary waiting steps regardless of score.

The user's Inbox factors replace the usual factors below. Weigh every factor that applies, by its place in their list:
a higher factor counts clearly more than a lower one, and lower factors outweigh it only when several add up to a clear case.
Removed defaults stay removed. The usual factors, for a user who set none, are:

- Urgency: deadlines, serious failures and someone blocked on the user.
- Someone waits: quick Add answers, returned replies, prepared questions and promised results. Bring quick answers forward promptly.
- Morning briefing: judge the day's prepared briefing with other work; its starting score is only a starting point.
- Quick to finish: one-press answers, merges and finish steps. Longer work gains weight when already underway.
- User priorities: work serving a goal that holds now gains the most for the top goal, less for later ones.
  Work outside every goal holding now gains nothing here, also when it serves a goal for other hours.
  Work serves a goal when the goal's words cover what the work is, whatever project or goal link it carries.
- Close to done and fresh in mind: recent user effort and the last action before shipping or closure.
- Not forgotten: older valid work can rise enough to remain visible.

**Warm cache.** Each step in `cockpit get --json` carries `cache`, the prompt cache of the session that gets its answer:
`tokens` it holds, `minutes_left` until it expires, `warm_until`, and `cold_usd`, what answering after it expires costs over answering before.
For a Codex session the lifetime is an estimate and `cold_usd` is null; judge by `tokens`.
Count the cache factor for a step when its cache is warm and a higher place makes it likely the user answers before `warm_until`;
count it more the larger `cold_usd` or `tokens` is.
Compare the minutes left with the time the steps that would stand above it are likely to take the user, going by their sizes.
Name the time in the reason, in the user's zone, such as "cache warm until 14:20, saves $0.50",
and score the step without the factor once `warm_until` has passed.

**Snoozes and stalled time.** Each step also carries `effort`, about its whole task:
`snoozes`, how often the user snoozed its steps (a snooze taken back with Undo is left out), and `last_snoozed_at`;
`user_minutes`, the user's timer minutes on it; `progress`, its latest estimate; and `minutes_since_progress`,
the user's minutes since that estimate last rose, or all their minutes when it never rose.
`cockpit get` prints it under the step when the user snoozed or timed it.
Weigh these as the user's Inbox factors say, and name them in a reason when they decide a score, such as "snoozed 4 times".

Weigh consequences, due dates within two days and assigned work. Keep nearby top scores at least a few points apart.
When a better task outranks work the user is doing, score it clearly higher and explain the proposed switch in its first reason.
Let the user choose Reorder or Take it. Preserve their current place and timer.
Owners set size and progress. Fill only missing estimates on queued or ready-next steps, counting the user's time alone.
Use up to four reasons of at most 60 characters, naming the actual deciding factors. When a goal lifts a step, or a goal for other hours holds it back, say which goal.
Examples: "question for you", "assigned to you", "last action before completion" and "unblocks a teammate".
Prepare the user's action on assigned work. Offer reassignment only when they cannot act, with the ownership and consequence clear.
