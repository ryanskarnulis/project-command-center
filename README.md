# Project Command Center

A local-first project and task management web app: projects, tasks (subtasks,
dependencies, recurrence), Focus, search, trash, dashboard — plus a local
agent (llama.cpp + tools + MCP + retrieval) that operates the app through its
service layer.

## Core principle

**The app owns the logic. The service layer is the only write path.**

The UI, the API, and the agent are all peers that mutate state through
the same service layer — validation, soft deletes, activity events, and rollups
apply identically no matter who is calling. An agent tool that bypasses the
service layer is the same bug as a route handler that writes raw SQL.

## Stack

```
Frontend:      React + Vite + TypeScript (lucide-react icons)
Backend:       FastAPI
Database:      SQLite
ORM:           SQLAlchemy 2.0 (typed syntax)
Migrations:    Alembic
Validation:    Pydantic v2
Logging:       structlog (with request IDs)
Backups:       scripts/backup_db.sh (stdlib sqlite3 online backup) + cron;
               Litestream continuous WAL replication (docker sidecar)
```

## Repo layout

```
backend/app/
  main.py, config.py, logging_config.py
  api/          route modules (routes_*.py), guards, rate limiting
  db/           models.py, session.py
  schemas/      Pydantic v2 request/response schemas, one module per feature
  alembic/      migrations
  services/     one responsibility per module (tasks, projects, trash, focus,
                recurrence, dependencies, …)
  jobs/         in-process background jobs started from the lifespan
                (trash retention)
  tools/        transport-agnostic agent tool registry + per-call runtime
  mcp/          PCC MCP server (stdio): the tool registry over MCP
  ai/           llama.cpp provider layer (llama-swap runtime) + agent loop

frontend/src/
  api/          all HTTP calls (components consume hooks; hooks call this layer)
  features/     feature folders: dashboard, projects, tasks, focus, search,
                trash, agent, errors
  components/   shared primitives (Button, Card, Badge, Modal, AppShell, …)
  routes/, types/

data/           app.db + backups/
scripts/        backup_db.sh, refresh_design_kit.sh
main.sh         dev bootstrap + run
test.sh         full quality gate
```

## Database schema

Tables: `projects`, `tasks`, `task_dependencies`, `focus_plan_entries`, `focus_sessions`,
`activity_events`, `conversations`, `conversation_messages`.

Key decisions:

- **Soft deletes everywhere** via `deleted_at`; queries filter it by default
  through a service-layer helper. The only true deletes are a user-triggered
  purge from `/trash` and the scheduled trash retention purge (below), and
  both only touch already-soft-deleted rows. Exception:
  `activity_events` is an append-only log with no `deleted_at`. Its nullable
  `actor` column attributes each event: `NULL` is the user; agents stamp an
  identifier (the MCP server writes `agent:mcp`, the in-app agent loop
  `agent:loop`, a conductor-delegated run `agent:conductor`), and the trash
  retention job stamps `retention`.
- **Trash retention** (#321): trash is kept for `TRASH_RETENTION_DAYS`
  (default **30**) after `deleted_at`, then permanently deleted. `0` disables
  it — trash is kept forever. An in-process asyncio task
  (`app/jobs/trash_retention.py`, started in the FastAPI lifespan; no
  scheduler dependency, single uvicorn worker) runs a pass 60 s after startup
  and every 6 hours after that. A pass picks the trash *roots* the `/trash`
  page shows as rows — trashed projects and standalone trashed tasks — whose
  own `deleted_at` is past the window, and hands them to the same
  `purge_selected` cascade as **Delete forever**: an expired project takes
  every trashed task it owns, an expired task its trashed subtree, whatever
  their own timestamps (the root's age decides; a subtask cascaded under a
  younger root waits for it). The protected General project is never purged.
  Each pass runs in one `BEGIN IMMEDIATE` transaction and writes the usual
  per-row `purged` activity events under the `retention` actor; a failed pass
  is logged and the next one runs on schedule. No agent or MCP tool can reach
  it — the agent still never hard-deletes. `GET /api/trash/count` reports the
  window as `retention_days` for the trash page's countdown copy.
- Task progress lives in `workflow_status` (`open | in_progress | done`). The
  AI-era `review_status`/`confidence`/`assignee_hint` columns are dropped;
  every task is user-facing and always filed in a project: `project_id` is
  **NOT NULL**, and no project on create/update means General (an explicit
  `null` on either is a request to file there, not a 422).
- **Subtasks** nest via nullable `parent_task_id` (a tree — cycles refused with
  `409`). Deleting a parent cascade-soft-deletes the subtree; restore is
  per-task. A parent's estimate and status **roll up from its subtasks**
  (derived in `services/tasks.compute_rollups`, never stored): the estimate is
  the subtree sum and read-only; the status is `done` only once every subtask
  is, `in_progress` as soon as any subtask moves, and otherwise the parent's
  own — a parent can be started (`open` → `in_progress`) before any subtask
  is. A direct `done` on a parent with an unfinished subtask, or an
  `open`/`in_progress` its subtasks already override, returns `409`; a `done`
  once every subtask is done is a quiet no-op (it already reads done; still
  `409` if a dependency holds it). The read model carries `subtask_status`
  (what the subtasks alone say) so the UI can mirror that guard. A subtask
  may be filed in a different
  project than its parent; membership (`project_id`), not hierarchy, decides
  what a project deletion takes (below). A live task whose parent is soft-deleted
  is an **orphan** and is treated as *effective top-level*
  (`services/tasks.is_effective_top_level`) — scheduled and listed rather than
  hidden.
- **Actual minutes**: nullable `tasks.actual_minutes` is what a *timed*
  completion took (0–1440). It is written only by `services/tasks.mark_done`,
  from the optional `{"actual_minutes": n}` body of `POST /api/tasks/{id}/done`
  — today only the mobile Focus clock sends it; desktop, the agent tools and
  MCP complete without one rather than invent a value. Null means never timed.
  It is kept across a reopen, overwritten by the next timed completion, never
  rolled up from subtasks, and never copied onto a recurrence's successor. The
  `completed` activity event reads `… completed in n min` when it is set.
- **Stored day plan** (#319, design in
  [`docs/focus-day-plan.md`](docs/focus-day-plan.md)): `focus_plan_entries`
  holds the user's decisions for one day, which the otherwise derived Focus
  plan honours. There are five kinds:
  - a **floating pin**: the task joins the day ahead of the ranked work and
    never lands in "Didn't fit";
  - a **timed pin**: a fixed block at `start_minute`;
  - a **commitment**: a fixed block with a title and a duration that is not a
    task, e.g. a 14:00 meeting. With `repeat_interval` (the task cadence
    shape, plus an optional weekly `days` set such as Mon-Fri, #427) it is a
    **series** that repeats from its `plan_date` on (#376):
    one row, its occurrences worked out per day on read, never stored ahead.
    A `stop_date` (#428) ends it from that day on; earlier days keep it;
  - a **skip** (`series_id` set, nothing else): that series' occurrence on
    `plan_date` doesn't happen. Removing the skip brings it back. The plan
    lists a day's skipped occurrences in `skipped_commitments` (#429), apart
    from the live ones, so the Focus page can show them and un-skip one;
  - an **override** (#428, `series_id` plus a full title, start and length):
    that series' occurrence on `plan_date` happens as the override says.
    Removing it restores the usual occurrence.

  Tasks are first-fit packed into the gaps around the fixed blocks. A pin
  whose task is done, trashed, deferred or blocked is ignored, never deleted.
  Writes go through `services/focus_plan.py` (activity `entity_type`
  `focus_entry`). Removing an entry is a soft delete, undone by restoring it.
  A task purge takes its pins with it.

  Routes:
  - `POST /api/focus/pins`
  - `PUT /api/focus/pins/order` (reorder floating pins, #375)
  - `POST /api/focus/commitments`
  - `PATCH` and `DELETE /api/focus/entries/{id}` (on a series: every day)
  - `POST /api/focus/entries/{id}/restore`
  - `POST /api/focus/entries/{id}/skip` (one day of a series, #376)
  - `POST /api/focus/entries/{id}/occurrence` (edit one day of a series, #428)
  - `PUT /api/focus/entries/{id}/stop` (end a series from a day on, #428)

  Agent tools: `pin_focus_task`, `reorder_focus_pins`,
  `add_focus_commitment` (optionally repeating), `skip_focus_occurrence`,
  `edit_focus_occurrence`, `stop_focus_series`, `remove_focus_entry` and
  `restore_focus_entry`.
- **Focus session** (#374, same doc): `focus_sessions` holds what the mobile
  Focus day has cost, so a reload or a second device sees the same day. One
  table, two kinds of row:
  - the one live **clock** (`finished_at` null; a partial unique expression
    index allows a single live clock in the whole table). Running while
    `leg_started_at` is set, paused otherwise; `accumulated_ms` is banked time;
  - a **finished block** per task per day (`minutes` booked,
    `planned_minutes` estimate).

  Writes go through `services/focus_sessions.py` (activity `entity_type`
  `focus_session`) on `BEGIN IMMEDIATE`; clearing a clock or taking a block
  back out is a soft delete. Starting a block clears any other live clock;
  finishing a block stops its own. A task purge takes its rows with it. No
  agent tool.

  Routes:
  - `GET /api/focus/sessions?plan_date=`
  - `PUT` and `DELETE /api/focus/sessions/{plan_date}/tasks/{task_id}`
  - `GET`, `PUT` and `DELETE /api/focus/clock` (`DELETE` takes optional
    `task_id`/`plan_date` filters)
- **Dependencies** are `A depends_on B` edges in `task_dependencies` (B must be
  done before A starts). "Blocked" is never stored — `is_blocked`,
  `is_blocking`, and `blocked_task_count` are derived in Python from the active
  edge graph. The service layer refuses cycle-creating edges, counting a parent
  as waiting on its subtasks: a subtask can't depend on its own ancestor, and a
  task can't be moved under one it already waits on (`409`, #354).
- **Recurrence** via a shared `recurrence_id` string across a series;
  scheduling math lives in `services/task_recurrence.py`. Successors are spawned
  by `task_recurrence.reconcile`, called after every mutation that can move a
  task into *effective* completion (its own status, its last subtask, its last
  blocking dependency) — not just on a stored `open -> done` write. A series
  holds at most one **live** occurrence per due date, enforced by the partial
  unique index `uq_tasks_active_occurrence`; restoring a trashed occurrence whose
  date a replacement has taken returns 409 rather than duplicating the series.
  Restoring a *skipped* occurrence (`skipped_at`) whose series already has a
  live successor un-skips instead: the successor is rewound onto the skipped
  date, and the original row and the checklist its skip took along (the rows
  the successor holds clones of, in whatever project) stay soft-deleted, marked
  `superseded_at` — out of the Tasks trash, and a restore of one returns 409.
  Nothing is hard-deleted (#457); only that un-skip's Undo clears the marker.
- **Project deletion cascade**: deleting a project soft-deletes exactly its own
  tasks (by `project_id`, not by walking the subtree across projects), each
  stamped with `deleted_with_project_id` so restore can offer to bring them back
  together. A subtask filed under a *different, still-active* project stays
  active. Restoring the project **with** tasks brings the stamped set back (one
  audit event per task); restoring **without** tasks clears the marker so those
  tasks fall into the standalone Tasks trash instead of being stranded. A
  protected `General` project is seeded (system key `general`).
- **Task deletion cascade**: trashing a task soft-deletes its whole subtask
  subtree, each descendant stamped with `deleted_with_task_id` naming the root
  that was actually trashed. Restoring is per-task by default (the trash page);
  `POST /api/tasks/{id}/restore?restore_subtasks=true` — the agent's Undo for
  `trash_task` — restores exactly the stamped set, one audit event per task, so
  it reverses that one delete and nothing else. Subtasks trashed independently
  beforehand carry no marker and stay in the trash. The marker clears on any
  restore, and is a plain integer, not an FK: purges destroy rows and a stale
  marker must stay inert.
- **Agent conversations** persist as `conversations` (soft-deletable,
  auto-titled from the first user message) and immutable
  `conversation_messages`. The assistant turn stores the loop's tool
  calls/results as JSON plus a `stop_reason` — the chat trajectory lives
  here (the audit log records only mutations and can't reconstruct it), while
  `activity_events` remains the audit source of truth for what changed. A
  user turn may carry the delegate's `idempotency_key` (indexed with its
  conversation), and a v1.2 caller's `context` and `mode` for audit. An
  assistant turn may carry a delegate read's `answer`. A conversation a
  delegate opened is `delegated` (#582); threads from before that column are
  marked when they hold a keyed user turn or a delegate handoff.
- **`tasks` read-path indexes** back the hot list/read queries: `deleted_at`
  (active-task list, search, and the trash `deleted_at IS NOT NULL` scan) plus
  single `project_id`, `parent_task_id`, `recurrence_id`, plus the partial unique
  `uq_tasks_active_occurrence` on `(recurrence_id, due_date)` where the row is
  live. `workflow_status` is deliberately not indexed (effective status rolls up
  in Python; it is never a SQL filter).
- **Word search** (#444): FTS5 virtual tables `tasks_fts(title, description)`
  and `projects_fts(name, description)` index their base tables as external
  content (porter stemmer), kept in sync by insert/update/delete triggers and
  built by `app/db/fts.py` for `create_all` and by migration for real
  databases. Search matches a query's text (`LIKE`) or its words (any order,
  stop-words dropped, inflections folded), ranked exact > prefix > substring
  > all words > some words; soft-deleted rows stay indexed and are filtered by
  the service. A migration that rebuilds `tasks`/`projects` in batch mode
  drops their triggers and must recreate them (`fts.CREATE_STATEMENTS`).

## Dashboard workflow

The dashboard is a project-swimlane board built for moving work. Each active
project has an Open / In progress lane with its open count, a progress bar
(`done_task_count` / total, both from `GET /api/dashboard`) and a derived status
tone. Task cards use the same dependency guards and recurrence-safe done/reopen
paths as the project boards. Completed tasks are fetched lazily behind each
lane's **Show done** toggle — at the foot of the lane body — instead of
occupying a permanent column.

Creating is lane-scoped: each lane header carries its own **Add task**, which
opens the task dialog already filed to that project, so the board has no
global create button. **New project** is the `+` beside the page title.
Projects with no tasks at all collapse into a single expandable summary row at
the end of the board rather than spending a header row each; lanes that a
signal filter empties stay lanes, auto-collapsed.

A slim signal strip above the lanes counts overdue, blocking, and due-today
root tasks. Selecting a signal filters every project lane; selecting it again
returns to the full board. The strip stays three-up at every width.

Below the topbar's collapse point (820px) the shell swaps its in-bar nav for a
fixed bottom bar (Home / Agent) and the topbar becomes a single row of
gateway mark, search and trash. Tasks is in neither nav: there is no
cross-project task list, only a project's own Tasks tab
(`/projects/:id/tasks`), reached from its lane on the board. Focus is not in the bottom bar — it is a mode
rather than a destination, so it sits in the dashboard's title row, which makes
it two taps from any other route.

## Mobile project tasks

At 720px and below, `/projects/:id/tasks` uses the M02f/M03f handoff:
the project name and progress lead a grouped task list, with lane-scoped
**Add task**, inline expandable subtasks, **Show done**, and **Activity**.
Task titles open the peek panel over the list, where Add subtask and Delete
live; Back closes it without leaving the project.
Subtask expansion persists per project for the browser session.

The filter button opens a bottom sheet. Search, status, multiple priorities,
sort, and date toggles remain pending until **Show n tasks**; Reset edits the
pending selection, while dismissal discards it. Applied filters and sorting
persist in the URL and appear as removable chips. Mobile always renders the
grouped list, including links with `view=board`; desktop retains List/Board.
The completed archive also supplies the mobile header's done count and the
sheet's live result count. Progress counts all filed tasks, including subtasks,
using the same denominator as the dashboard.

## Mobile project overview

At 720px and below, `/projects/:id` uses the M06f handoff: the route is the
project's brief, not a second task list. The title row carries the name, a
progress bar and one meta line — the status word, then `n open · n subtasks ·
n done` from the same root-only derivation the Tasks tab and the dashboard
lane use, zero items omitted. Name and description render as text and become
fields on tap: Enter or blur commits, Escape reverts the name, and a failed
write reopens the field with its error. Save state (**Saving…**, **Saved**,
**Not saved**) joins the meta line and clears after two seconds.

The `⋯` control opens a bottom sheet with Close/Reopen project and Delete
project — the same confirm and trash behaviour as before; a protected project
gets no control. The breadcrumb is gone: Home in the bottom bar is the way
back. Activity stays collapsed under a foot row. Desktop keeps its layout,
task list included; only its open count changed, to root tasks with subtasks
called out beside them.

## Mobile focus

At 720px and below, `/focus` uses the M05i handoff: a vertical timeline in
which **duration is height**. A row's min-height is linear in its estimate
(30m ≈ 67px, 2h ≈ 124px, capped at 184px), the gutter prints one clock time per
hairline — a row's end is the next row's start — and a dashed tail at the
bottom is the capacity not yet spent. Above it, a 4px three-segment bar (spent,
still scheduled, past capacity) and two facts: when the day ends and how much
is left.

The current block is a tinted band **inside** the timeline, not a card above
it, and it carries no action buttons. Ending it is a swipe: drag a row right
past 88px to mark it done, left to defer it, with the gutter pinned so only the
content column moves. Every gesture posts a five-second undo bar that issues
the inverse write (reopen, or clear the deferral) and restores the clock.
Starting and pausing is a tap on the remaining-time readout itself — the same
control the `⋯` sheet spells out as Start / Pause / Resume, since a chip that
reads as a status line is not a discoverable button. Nothing destructive is
reachable by gesture: **Skip occurrence** stays behind `⋯` and its confirm.

Three things the design assumes are stored, and how they behave here:

- **Elapsed time** is the one live clock in `focus_sessions` (#374), keyed by
  task and day, so a reload or another device picks up the running block. The
  readout is always recomputed from wall-clock time rather than accumulated —
  a backgrounded tab comes back with the right number — and the page re-reads
  the server when the tab becomes visible again. A write that can't reach the
  server (lost signal) waits in an in-memory outbox and is resent in order;
  see `docs/focus-day-plan.md`. Completing
  a timed block records its actual minutes in the same session log **and**
  sends them with the completion (`POST /api/tasks/{id}/done` body
  `{"actual_minutes": n}`), which stores them on the task. An untimed block
  sends none: its estimate is not an actual.
- **Finished blocks** leave the plan (`get_focus_plan` ranks open work only),
  so the timeline's finished rows — collapsed to 44px receipts — come from that
  session log too. It also shifts the next request's window: the plan is asked
  to fill what is *left* of the day, not to re-plan a full one on top of the
  part already spent.
- **Deferring** writes `deferred_until`, the same verb desktop uses, so a
  deferred block leaves the day rather than landing in "Didn't fit". The
  task's pin is ignored, not deleted.
- **Scheduling** an item from "Didn't fit" pins it into the day (the stored
  day plan, #319). Only that item enters, and the capacity is left alone. The
  undo bar unpins it.
- **Commitments** are fixed rows. The current block's overrun pushes only
  flexible rows, and a flexible row that would collide with a commitment
  jumps past it. The push notice names a commitment the overrun runs into.
  Open time before a fixed row shows as a dashed `… open` spacer. A
  commitment has no swipe: Move and Remove live behind `⋯`, and Add
  commitment lives in the session sheet. A repeating commitment's `⋯` adds
  Skip this day, Move this day, Stop from this day on and (on an edited day)
  Reset this day; Move every day and Remove act on the whole series.

Desktop keeps its controls, its four-column rows and its now-marker. Its
timeline interleaves commitments, with Move and Remove (and, on a repeating
one, Move this day or every day, Skip day, Stop from here and Reset day). Scheduled rows offer
Pin, optionally at a time, and Unpin. "Didn't fit" rows offer Schedule.

## Mobile trash

At 720px and below, `/trash` uses the M08f handoff: the recovery route in the
vocabulary the other three mobile routes already ship. The title row carries
the page name, one fact (`n items`) and a 38px filter control; Search and Type
move into a pending bottom sheet whose Apply reads **Show n items**, and the
list is never filtered without a removable chips row above it. The two section
heads — with their Select all and Restore all — become mono group labels with
the true count beside them. Rows are M01f rows: a 19px ring, a 13.5px title and
one meta line of **at most two facts** — `Deleted n days ago`, then either
`n tasks restore with it` (projects) or the project's name (tasks whose project
is also in the trash). Status, priority, due date, estimate and repeat are
gone: nothing on a deleted item is being triaged.

The ring restores in one tap, and so does a right swipe past 88px; a left swipe
is inert, because the only thing it could mean on this route is purge and undo
cannot bring back a row that is gone from the database. Every single restore
posts a five-second undo bar, and that is what lets the restore paths drop
their confirms. Undo is **not** a delete of the restored id: a delete cascades
through children restored on their own beforehand (#307), and un-skipping a
recurring occurrence hands back its rewound successor under a different id
(#306). Instead the restore (`POST /api/trash/tasks/{id}/restore`, or the
project restore route) returns an `undo` receipt of exactly what it changed,
and `POST /api/trash/{tasks,projects}/undo-restore` replays it backwards: only
the restored rows go back to trash (with their cascade markers), an un-skip
moves the series back to its later date and makes the original row the skipped
occurrence again,
and a project re-archives its tasks under it. The server answers 409, writing
nothing, if those rows moved on inside the five seconds. A task receipt is
bound to its own restore by that restore's `restored` activity event
(`restore_event_id`): any later activity on a restored row (an edit, a
completion) makes it stale, and so does a newer restore of the same task, so
an old receipt never revives after a delete/restore cycle (#313). A project
receipt is just the project id and its `restored` event: it names no tasks,
because a project can own any number of them, so the server recomputes the
rows that restore brought back or moved to the Tasks trash from the task
events it logged (#314). `⋯` opens a sheet with
Restore, **Restore without its tasks** (projects with archived tasks; plain
Restore brings them back) and **Delete forever**, which keeps
its confirm and names the full purge scope. **Select** (a foot row, or a 500ms
hold on any row) enters a selection mode that spans both kinds: checkboxes
replace the rings, one action bar offers Restore and Delete forever, a purge
goes to the server as one call, and a half-failed restore says so
(`Restored 3 of 4 items`). **Empty trash · n** is the last foot row, so the
page reads top to bottom as what you have → what you can do about it → burn it.

The handoff's retention countdown follows the server's window
(`retention_days` from `/api/trash/count`, see Trash retention above): the
sub-line reads `n items · removed after 30 days`, and a row inside its last
week adds a third, warning-colored fact — `n days left` (a part day counts as a
day), or `Removed today` once it has expired and is waiting for the job's next
pass. Earlier than that the row stays quiet: the sub-line already says it, and
a meta line carries exceptions only. A task whose project is also in the trash
counts down from whichever was deleted first, because an expired project's
purge takes every trashed task it owns. With `TRASH_RETENTION_DAYS=0` all of
this copy drops.

Desktop `/trash` follows the same design (#323), driven by the same page
hook: rows, group labels, chips row, foot rows, undo-backed restore and
selection mode. The swipe and the `⋯` sheet become row actions shown on hover
or keyboard focus (Restore without its tasks, Delete forever); Ctrl/⌘-click on
a row enters selection mode with it checked and Escape leaves it; the filter
sheet becomes a pending panel anchored to the Filter control (Enter applies,
Escape or an outside click discards); the undo and selection bars stick to the
bottom of the viewport instead of floating over a bottom nav. The retention
copy is the same on both. The old
per-section Restore all is gone with the section heads: Select → Select all →
Restore covers it.

## Mobile agent

At 720px and below, `/agent` uses the M07f handoff: the thread owns the
viewport. The 240px rail is gone from the route — a 44px title row names the
current conversation, its chevron opens the conversation list as a bottom
sheet, and `⋯` opens an actions sheet (Rename, Spoken replies, Delete). Under
that row everything is thread and composer, and the thread is the only scroll
region on the page.

The agent's reply is not a bubble: a label line (mark, `Agent · n min ago`),
then the trajectory, then the body across the full column at 14px. The user
keeps the inset bubble. Every successful read the loop made collapses into one
`Read n things` row that expands on tap; mutations keep a row each with a 44px
`Undo` (the same `undoFor` inverse as desktop, so undo is audited); failed
calls stay visible, struck through, with their error. While a run is in
flight the pending tail is the user's bubble plus one status block with an
elapsed `m:ss` clock with a 44px `Stop` beside it, and past five seconds a
note that a cold model load is slow — the run is synchronous and nothing
streams, so elapsed time is the only honest signal. The composer is one field and one 44px slot: the mic while the
draft is empty, send once there is one. Spoken replies moved to the actions
sheet as the device preference it always was.

Deleting a conversation has a touch path and no `window.confirm`: swipe a row
left past 88px in the conversations sheet, or pick Delete from `⋯` (a 500ms
hold on any row opens that row's `⋯`). The delete is the existing soft delete
and lands immediately; a five-second undo bar calls
`POST /api/agent/conversations/{id}/restore`, which 404s unless the thread is
actually in the trash. Deleting the active conversation navigates to `/agent`,
and undo navigates back. Deleting from inside the sheet closes it, because the
sheet is a native modal `<dialog>` whose top layer would sit over the undo bar.
Rename is `PATCH /api/agent/conversations/{id}` and does not touch the
conversation's recency.

Desktop follows the same thread design and keeps its 240px rail (#327). The
reply is the label line, trajectory and full-column body (held to a ~72ch
measure); the trajectory collapses reads into `Read n things` and keeps a row
per mutation with its full undo label (`Undo (reopen)`, `Reopen (keeps next
occurrence)`) as a blue word; the pending block shows the `m:ss` clock with
`Stop` beside it and the cold-load note. Desktop and phone share the grouping
and undo (`useTrajectory`) and the clock (`useElapsedSeconds`), so they can't
drift. What stays desktop-only is the rail: rename happens in place on a row
(the pencil beside delete — Enter or leaving the field saves, Escape cancels,
a failed save keeps the field open with the reason), delete is the same
five-second undo with the bar at the foot of the rail, and the spoken-replies
toggle stays in the composer. Swipe, long-press and the sheets are phone-only.
The command bar's inline ask renders the same turn and pending components, so
it picks up the label line and the clock too.

`Stop` (beside the clock on both layouts) calls `POST /api/agent/conversations/{id}/cancel`.
The run stops at its next model/tool boundary — never mid-tool, and a model
call already generating finishes first — so the button reads `Stopping…` until
the turn lands. That turn is the truthful partial one: the tool calls that ran
keep their `Undo`, any the model had proposed are listed as not run, and a
note says you stopped it. The command bar's inline ask has no Stop.

Not built: the mobile `Load older …` buttons are 44px text buttons in the
obvious places without a design pass of their own.

## MCP server (agent access)

The service layer is exposed as ~30 agent tools (task CRUD + complete,
project CRUD, search, focus plan + pins/commitments, trash/restore, activity log, dependencies,
recurrence skip/stop). The tools live in a transport-agnostic registry
(`app/tools/registry.py`) consumed by two peers: the in-app agent loop
(below) and a
stdio server: `python -m app.mcp.server`, run from `backend/`. Design and
guardrails: [`docs/agent-design.md`](docs/agent-design.md). In short: writes
go through the same service layer as the UI, arguments are Pydantic-validated
at the boundary, every mutation lands in `activity_events` as `agent:mcp`,
and no hard-delete tool exists — agent deletes are always restorable from the
trash.

The repo ships a project-scoped [`.mcp.json`](.mcp.json), so Claude Code
started in this directory picks the `pcc` server up automatically (after the
backend venv exists — run `./main.sh` once first). Any other MCP client
connects with the same command:

```json
{
  "mcpServers": {
    "pcc": { "command": "bash", "args": ["-c", "cd backend && exec .venv/bin/python -m app.mcp.server"] }
  }
}
```

The server opens `data/app.db` directly (WAL mode), so it can run alongside
the dev or docker backend.

## Model runtime & provider (agent)

The model (gemma-4-12b on llama.cpp) is served by the workspace-level
`../llama-swap/` stack on port 8200 — one proxy owning the GPU, shared with
the chess app; server flags live in that repo's `config.yaml`, not here. PCC's
side is `app/ai/providers/llamacpp.py`: OpenAI wire format over `httpx`, tool
calling plus `json_schema` structured outputs, every response
Pydantic-validated at the boundary. Configure with `LLAMACPP_BASE_URL` /
`LLAMACPP_MODEL` / `LLAMACPP_TIMEOUT_SECONDS` (defaults in `app/config.py`;
the model's sampling and token caps come from its profile in
`app/ai/profiles/<model>.toml`, see `docs/agent-design.md`;
the docker deployment reaches the host proxy via `host.docker.internal`).
On top of the provider sits the agent loop (`app/ai/loop.py`): a bounded
plan → tool-call → observe cycle over the shared tool registry, with Pydantic
argument validation on every dispatch and bounded self-correction turns when
the model emits an invalid call. Its writes are stamped `agent:loop` in
`activity_events` and every delete is a restorable soft delete.

Before the first model call the loop gathers likely matches for the user's
words (`app/ai/gather.py`). FTS5 keywords and, when `EMBEDDINGS_BASE_URL`
points at the shared embeddings service (`../embeddings`, port 8600;
`http://host.docker.internal:8600/v1` in docker), EmbeddingGemma vectors find
the top tasks and Focus commitments, which go to the model as candidates on which nothing was done.
The service is optional: unset, down or slower than 0.3 s means keywords
alone. Vectors are cached in-process and in `EMBEDDINGS_CACHE_PATH` (docker:
`/data/embeddings_cache.json`; safe to delete) and re-embedded off the write
path when a task's text changes.

The loop is driven over REST (`app/api/routes_agent.py`): create/list/fetch/
rename/delete/restore conversations under `/api/agent/conversations`,
`POST /api/agent/conversations/{id}/messages` — the one model-calling
endpoint — which stores the user turn, runs the loop synchronously, and
returns the exchange with the full tool-call trajectory, and
`POST /api/agent/conversations/{id}/cancel`, which asks that conversation's
in-flight run to stop (`{"cancel_requested": true}`; `false` when nothing is
running; 404 for a missing or deleted thread). The conversation detail carries
`run_in_flight` / `run_started_at`, so a page reloaded mid-run (or another
tab) shows the run, offers Stop, and polls until it lands. It is rate-limited
per client IP (`AGENT_MESSAGES_PER_MIN`, default 10; must be a positive
integer — the limiter cannot be disabled).

It speaks the workspace delegate contract v1.1
(`../agent-standard/delegate-api.md`, #502). Every assistant turn carries a
typed `record` built by code from its tool calls (`app/ai/receipts.py`): an
outcome per call, the rows it touched as `{app, kind, id, title}` refs, and an
undo handle for each write. A 502/504/500 body keeps `detail` and adds the
failed run's partial `record`, `stop_reason` and `assistant_message_id`. An
`Idempotency-Key` header is stored on the user turn. A retry under it on the
same thread replays the stored answer and never runs the loop again; an
exchange that never finished is a 409, and different words under the key are
a 422.

It also takes v1.2 (#527, `app/ai/delegate_context.py`; `agent.context: true`
in `app.yaml`). A message may carry `context` (up to 20 entity refs and 5
saved facts), which the planner reads after the words as quoted data: PCC's
own refs with their ids, another app's by name, outside titles marked.
`mode: "read"` stops every call the registry doesn't mark read-only before the
service layer (`not_run`, "not run: read mode"), and the run answers from its
reads; a `Confirm-Token` on such a message is a 422. A landed `ask_user` in a
run that did nothing is `assistant_message.needs_input {question,
candidates}`, built by code. A retry under an `Idempotency-Key` must match the
words, `context` and `mode`.

And v1.3 (conductor#241, `narration.answer`): a completed delegate run whose
record is all look-ups also carries `assistant_message.answer {text, spoken,
untrusted}`, the narrator's own words for the caller to pass on to the
person. `content` stays the handoff. A run that wrote, was refused or asked
gets none.

Destructive delegate writes are confirmed structurally (#503,
`app/ai/confirmation.py`). On a delegate run, `trash_task` and `trash_project`
never run unasked. The run stops `confirm_required` with a code-built question
("Trash project "Kitchen" and its 12 tasks?") and
`assistant_message.confirm_required {token, tool, question, preview,
expires_at}`. Only a follow-up carrying `Confirm-Token` runs that call, once,
with no model turn (#551): the caller sends it when the person taps the
question's card, and no words approve. The token is single-use, lives as long
as the card (3 hours), and is bound to the thread, the call and the row's
state; anything else is a 409 naming why. A row changed, finished or trashed
since it was asked about is `stale`, and `detail` says which. Other messages
leave a question open; a run that re-issues the call asks again, and the new
question replaces the old. Several gated calls in one turn each get their own
question and token (`assistant_message.confirms_required`), answered one by
one in any order. A turn that trashes several tasks never asks about the done
ones (recorded `not_run`) unless the words say done, finished or completed
(#550, `app/ai/done_guard.py`). Tokens live in the process, so a restart
means asking again. PCC's own chat is never gated, so it has nothing to
approve: there, trash is the undo.

A thread a delegate opens (`POST …/conversations` with a recognized
`X-Agent-Actor`) is `delegated` (#582). PCC's conversation list leaves it out,
and a post to it from anyone but a delegate is a 409 whose `detail` is for the
person, refused before a key replays or a token is redeemed. Otherwise PCC's
chat, given the thread's URL, would run a waiting question's call ungated.
It still reads by id, and delete, restore, rename and cancel work as on any
thread.

Runs on one conversation are serialized: a second message that arrives mid-run
waits for the first to finish (so it sees the reply in history) or gets a 409.
Deleting a conversation takes the same lock and is rejected with a 409 while a
run is in flight, rather than waiting one out — so a run can never commit its
reply and tool-call trajectory into a thread that was deleted mid-run. The Agent
page disables that conversation's delete control while a send is pending.
Each request is bounded by `AGENT_RUN_BUDGET_SECONDS` (default 240; must be a
positive, finite number — it cannot be disabled) — the loop
stops once it passes, caps each provider call at the time left, and refuses to
start any further tool call, so nothing is ever started past the deadline. A
synchronous tool already in flight isn't interrupted, so a run can overshoot by
at most one tool call (in-process SQLite work — milliseconds, not minutes); the
60 s gap to nginx below is that headroom. That budget is the tightest ceiling on the agent path
and stays below nginx's `proxy_read_timeout` (300 s), which stays below the
frontend abort (330 s), so the backend always returns a clean error first. When
a run fails or times out, the endpoint still persists a truthful assistant turn
recording exactly which tool calls ran (with a `provider_error`/`timed_out` stop
reason) and returns 502/504 — the tool mutations that committed remain, undoable
via the trash, and the conversation never hides what happened.

Cancel is cooperative and in-process: each run registers a fresh cancel event
inside the conversation's run lock, and the loop checks it at the same two
boundaries as the deadline (before every provider call and every tool
dispatch). A stopped run is **not** an error — the messages POST returns 200
with a `cancelled` assistant turn recording what ran and what was skipped,
like a `max_iterations` stop. Because the event belongs to one run, a Stop
that lands after a run finished (or before the next one takes the lock) is a
no-op that says so, and can never cancel a later run.

## Voice (STT/TTS)

Voice rides the same agent pipeline: the vendored `app/ai/speech_client.py`
(canonical in `../speech/client/python/`, driven by `app/ai/speech.py`'s
vocabulary and settings) speaks the OpenAI audio wire format over `httpx` to
the shared workspace `../speech/` service
per the fleet contract (`../agent-standard/voice.md`), and
`app/api/routes_voice.py` proxies it — `POST /api/voice/transcribe` (audio →
text, biased toward PCC's task/project vocabulary) and `POST /api/voice/speak`
(text → mp3, the fleet house voice). Both are rate-limited per client IP
(`VOICE_REQUESTS_PER_MIN`, default 30; must be a positive integer).
`GET /api/voice/status` (always 200, outside that limit) says whether voice can
listen and speak right now, and the mic greys with the reason when not.

Both also carry explicit payload limits, because a request cap counts requests,
not bytes. `/api/voice/transcribe` bounds the request body at **8 MiB**
(`MAX_AUDIO_BYTES`) — 262 s of the 16 kHz mono 16-bit WAV the hands-free VAD
records (32,000 bytes/s), better than 2× the longest utterance worth
supporting; the body is counted as it streams and cut off at the ceiling, so
oversized input is never buffered whole and never reaches the speech service.
Over the limit is a stable JSON **413**, whether or not the upload declares a
`Content-Length`. `/api/voice/speak` bounds `text` at **2,000 characters**
(`MAX_SPEAK_TEXT_LENGTH`, ~2.5 minutes of speech) with a **422**. The limit is
the API's, not the proxy's — the app is reachable directly over the LAN with no
proxy in front — and `frontend/nginx.conf` sets `client_max_body_size 9m` so
the docker path agrees instead of failing at nginx's 1 MB default.

Configure with `SPEECH_BASE_URL` /
`TTS_BASE_URL` / `STT_MODEL` / `TTS_MODEL` / `TTS_VOICE` (defaults in
`app/config.py`); an empty `SPEECH_BASE_URL` runs voiceless —
the voice endpoints answer 503 and nothing else changes. Voice is on by default in the docker
deployment: `docker-compose.yml` points both URLs at the shared `../speech/`
service on the host (`host.docker.internal:8400` / `:8410`). To run voiceless,
set `SPEECH_BASE_URL=` (empty) in `.env`; `.env.example` has the lines.

The chat panel (`frontend/src/features/agent/`, the **Agent** nav entry)
drives that API: conversations in a sidebar, the thread with every tool call
the agent made rendered on the assistant turn — failed calls included — and
an undo affordance on each mutation (create → trash, trash → restore,
complete → reopen), routed through the same REST endpoints as the rest of
the UI so undo is audited too. v1 is non-streaming: an elapsed clock shows
while the loop runs. Both layouts follow the M07f thread design; at phone
width the rail becomes a sheet (see [Mobile agent](#mobile-agent)).

Two opt-in live suites (the default test run never touches the GPU): the
provider smoke, and the agent eval harness — six scripted scenarios through
the real loop asserting trajectories and DB end-state, with the gemma-4-12b
baseline recorded in [`docs/agent-design.md`](docs/agent-design.md):

```bash
cd backend && PCC_LLM_INTEGRATION=1 .venv/bin/pytest tests/test_ai_llamacpp_integration.py -v
cd backend && PCC_AGENT_EVALS=1 .venv/bin/pytest tests/test_agent_evals.py -v -s
```

**Run trace.** Set `PCC_TRACE_PATH` (off by default; e.g.
`../data/traces/agent.jsonl` in `backend/.env`, `/data/traces/agent.jsonl` in
the docker `.env`) and every agent run — app, delegate or eval — appends one
JSONL record: the ask and the history it was shown, every tool call with its
arguments and result, the stop reason and the limit behind it, the reply, one
entry per model call (status, ms, prompt/completion/cached tokens), hashes
of the system prompt and tool schemas beside the model, the state block the
run opened with, and its lookup turns (read-only turns before the first
write). A failed write is
logged and never costs the run. Read it with
`python backend/scripts/read_trace.py <file>` (`--run <id>` for one run in
full); the record layout is in [`docs/agent-tracing.md`](docs/agent-tracing.md).
`PCC_CONTEXT_PATH` (off by default; heavy) also keeps every model call's exact
bytes and rendered prompt — see [`docs/agent-context-capture.md`](docs/agent-context-capture.md).

## Status & roadmap

The core is complete and stable: tasks/projects, recurrence, subtasks +
dependencies, Focus, search, trash, dashboard, docker + litestream deploy.

Phase 2 (the local agent) is shipped end-to-end: MCP server, shared
llama.cpp runtime + provider layer, agent loop, chat panel, eval harness,
and the fleet agent-standard alignment (layered personality, `app.yaml`
agent block, delegate attribution). Every run opens with a code-built state
block (today's calendar, the open projects with their ids, today's counts) at
the head of the user's message, never saved into the conversation, followed by the
tasks and Focus commitments a hybrid keyword + embedding search of the user's words found.
A run is two model phases: a persona-free planner that calls the tools, then a
tool-free narrator, in Glitch's voice, that speaks from a code-built record of
what ran (a delegate caller like conductor skips the narrator and gets that record
itself). Neither phase reads earlier turns as chat: they get a capped record
of earlier writes, the user's earlier words, and the last exchange. When the user's
words fit several tasks, the planner calls `ask_user` with their ids, the run ends
on the question, and the next run's state block carries it until it's answered. What's next lives in
[GitHub issues](https://github.com/ryanskarnulis/project-command-center/issues);
merged PRs and git history are the changelog.

- [`docs/agent-design.md`](docs/agent-design.md) — the agent design record
  (tool surface, guardrails, runtime, loop, personality, evals)

## Do not build yet

```
Multi-user auth · internet exposure   (trusted home LAN only)
Celery / Redis                        (SQLite + in-process is fine)
External vector DB                    (embeddings stay in-process: see #415's gather)
Cloud model providers                 (the agent runs locally on llama.cpp)
Obsidian integration · Email ingestion
```

## Dev commands

```
./main.sh                 # bootstrap env/deps, migrate, start backend + frontend
./test.sh                 # backend pytest/ruff/mypy + frontend Vitest/lint/build
./scripts/backup_db.sh    # online snapshot of data/app.db → data/backups/
                          # (prunes past BACKUP_RETENTION_DAYS, default 14)
```

`main.sh` creates missing `.env` files from the examples, builds
`backend/.venv` when needed, and installs pinned deps
(`pip install -e '.[dev]' -c requirements.lock`; frontend uses `npm ci`).
It fingerprints each dependency manifest plus lockfile and reinstalls when
either input changes, so an existing virtualenv or `node_modules` tree cannot
silently stay stale after a pull. It also checks the version recorded in
`backend/.venv/pyvenv.cfg` against the interpreter that venv now resolves to
and rebuilds the virtualenv from scratch when they diverge, so an OS `python3`
upgrade cannot leave it pointing at an orphaned `site-packages` tree (a
reinstall alone would not fix that). It then runs migrations and keeps
everything in the foreground until Ctrl-C. After intentionally bumping a
backend dependency, regenerate the lock:

```
cd backend && .venv/bin/python -m pip freeze --exclude-editable > requirements.lock
```

## Deploy with Docker

`./main.sh` remains the dev path. For a persistent deployment on a home server,
`docker compose` stands up the backend (uvicorn) and the frontend (nginx serving
the built SPA and reverse-proxying `/api` to the backend).

Prerequisites: Docker + the compose plugin.

```
cp .env.example .env          # then edit: exposure, trusted proxy
docker compose up --build     # backend + frontend
```

**Trash retention.** The backend reads `TRASH_RETENTION_DAYS` from `.env`
(`env_file` in `docker-compose.yml`; default 30, `0` keeps trash forever). The
first pass runs a minute after the container starts, so any row already past
the window is permanently deleted on the first boot of a build that has it.

The dashboard is published only on loopback (`http://127.0.0.1:8100`) and the
docker bridge (`172.17.0.1`, set `DOCKER_BRIDGE_IP` to override), where
conductor reads it via `host.docker.internal`. Other devices reach it through
the workspace gateway's https name (`tasks.$HOMELAB_DOMAIN`). `FRONTEND_PORT`
sets the port; 8100 is PCC's slot in the workspace port registry — see
`../gateway/README.md`. **The dashboard is unauthenticated**, so anything that
can reach the published port has full read/write access to your projects and
tasks: never bind it to `0.0.0.0`.

The backend itself publishes no host port; it is reachable only via nginx and
the compose network.

**Cache headers.** `frontend/nginx.conf` splits the SPA in two: `/assets/*` is
content-hashed by Vite and goes out `immutable` for a year, while `index.html`
(and every client-side route falling back to it) is `no-cache`, so the document
naming those hashed bundles revalidates on each load. Serving the entry point
without a `Cache-Control` header left it to the browser heuristic, which pinned
phones to the previous deploy's JS until a manual reload.

**Data & backups.** SQLite lives on the bind-mounted `./data` volume
(`app.db` + WAL sidecars survive restarts). `./scripts/backup_db.sh` is still the
snapshot path — run it on the host against `data/app.db`, or from inside the
container.

**Continuous replication (Litestream).** The `litestream` compose service streams
`data/app.db`'s WAL to a replica as writes land, giving point-in-time recovery
between the coarse snapshots `backup_db.sh` takes — the two complement each
other; keep running both. Replica targets, restore procedure, the verified
restore drill, and the non-docker systemd setup are in
[`docs/backups.md`](docs/backups.md).

## Network & security posture

Single-user, trusted-LAN app. `API_HOST` and `DEV_HOST` default to `127.0.0.1`;
setting `API_HOST=0.0.0.0` is intentional and supported:

- Normal project/task/trash routes are open to LAN reads and writes.
- The agent messages endpoint (`POST /api/agent/conversations/{id}/messages`)
  is rate-limited per client IP (`AGENT_MESSAGES_PER_MIN`, default 10); the
  other routes are unlimited on the trusted LAN.

This is not multi-user auth; revisit real auth before exposing beyond a home LAN.
