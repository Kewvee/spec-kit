# Design: team chat v2 (role bots, two-way, short status)

Status: **built locally** in five steps (`1.4.5-autopilot.8` to `.12`), 2026-12-10, not yet
released or tried against a live workspace. Where the build differs from this draft:

- **Quota stalls** are detected when the agent's attempt ends with its usage-limit message (§10).
- **The watchdog** reads the worktree, not the agent's live output (§10).
- **The fold** of one line a minute applies to the developer's own lines; engine step and loop lines always go out (§10, criterion 8).
- **Headless free-form approvals are not built.** Without a conductor session, the bridge answers a free-form reply at a gate with the exact phrase to use, and records nothing (§7).
- **Direct messages** reach the Conductor's app only; the Reviewer's and Developer's apps do not listen (§3, §6).
- **A changed shared contract in `program.md`** is not checked by the owner-only diff check (§7a): `program.md` is not in the integration diff. Public interface paths go in `run.owner_only_paths`.
- **The role settings** are `chat.slack.roles.<role>` (`user_id`, `token_env`, `openbao_path`, `openbao_field`) rather than `bots:` (§11).
Revised the same day with the owner's decisions:
- one developer seat (§3);
- progress lines while an epic runs (§10, with acceptance criteria);
- questions asked one at a time, as a conversation (§10);
- the owner's answers to the open questions (§16). These include a **change to
  gate 2**: the final merge may go ahead without the owner when it is verified
  (§7a).
It extends [team-chat.md](team-chat.md) (v1, released in `v1.4.5-autopilot.3`
to `.7`). Where this draft is silent, v1 still holds.

Requested by the owner of a one-person company who runs the autopilot from
Slack. Slack only: Discord keeps its v1 behaviour (§12).

## 1. Goals

1. **Two-way chat.** The owner @mentions a role, or replies in a thread, and
   the right agent receives it. The reply comes back in the same place.
2. **One bot per role.** The Conductor, the Reviewer and the developers each
   have their own Slack identity that can be @mentioned. An agent acts only
   when it is mentioned, or when the owner writes in its own thread. A name
   typed as plain text ("conductor, …") does not count.
3. **Approvals in your own words.** "Looks good, go ahead" approves the plan, as
   it would in a Claude chat. The conductor reads the owner's meaning. Only the
   owner's own written message counts: never a peer's, a bot's or a reaction.
4. **Channel tools for agents.** Agents can reply, post, react and upload a
   file, without ever holding a token. Every bot reports its health, and
   `ping` gets a `pong`.
5. **Follow at a glance.** Each role posts one-line status messages (at most
   140 characters) when something happens: started, milestone, blocked, needs
   the owner, done. Detail goes in the thread or a linked file.
6. **No silent developer.** While an epic runs, its developer keeps posting short
   progress lines: at every pipe step, every loop of implement, converge, gate and
   review, and whenever it is stuck, retrying or stalled on quota. It asks the
   conductor early instead of guessing. The epic ends with a short summary and a
   link to the detail, not one long report (§10).

### Non-goals

- Agents chatting with each other in Slack. They still talk through the
  conductor and the journal. Slack shows that conversation; it doesn't carry it.
- A public URL. Nothing listens on the owner's machine (§4).
- A developer that reacts mid-thought. A developer is a workflow step. It reads
  new messages between steps and between tasks, not in the middle of one
  agent call (§6).
- Discord changes, and Slack Enterprise Grid.

## 2. What stays from v1

The v1 rules that keep the system safe stay as they are:

1. **Writers never touch the network.** Agents append to the journal
   (`.specify/autopilot/threads/*.jsonl`). A Slack outage can't fail a gate or a
   merge.
2. **The bridge is the only network user.** It is the only process that holds
   tokens, so agents never see one. v2 gives it more tokens, still in that
   single process.
3. **Agents never read Slack.** They read the journal, which holds only the
   team's own messages and the verified owner's messages.
4. **The journal is complete without Slack.** With `provider: none`, nothing
   changes for the team.

## 3. Role bots

### Who exists

| Role | Slack app | Posts as | Receives |
| --- | --- | --- | --- |
| Conductor | `Autopilot Conductor` | Conductor | Mentions of it, replies in the run thread, DMs to it, and every owner message that names no other role |
| Reviewer | `Autopilot Reviewer` | Reviewer | Mentions of it. Replies in a thread go to that thread's developer |
| Developer | `Autopilot Developer` (one seat) | "Developer E3" (the epic it works on) | Mentions of it, and replies in an epic thread |

**One developer seat.** *Owner decision:* the team works on one epic at a time
(`run.max_parallel: 1`), with one developer per epic, so a single developer app
is enough. Several developers never work on one epic. The seat posts with the
name of the epic it works on, "Developer E3" (`chat:write.customize`). Each
Slack app is created by hand from a manifest, so the whole team is three apps:
Conductor, Reviewer and Developer.

- Its thread decides which epic a message is for: a reply in E3's thread goes to
  E3's developer.
- A top-level @mention of the developer goes to the epic that is running. If none
  is running, the Conductor replies "No epic is running right now" and keeps the
  message as a note for the next one.
- If a project still sets `run.max_parallel` above 1, the one seat posts for
  every running epic under each epic's name. A top-level @mention that could mean
  several epics gets a one-line "Which epic: E3 or E4?" from the Conductor.

### Mentions only

A role acts on an owner message when one of these is true. The checks are in
code, not left to an agent:

- the message has a Slack mention entity (`<@U…>`) for that role's bot user;
- it is in that role's own thread (the run thread for the Conductor, an epic
  thread for that epic's developer);
- it is a DM to that role's bot.

A message in the channel that mentions no bot goes to the Conductor as a note.
Text such as "reviewer, please check" without an `@` is not a mention. A message
that mentions several roles reaches each of them.

### Tokens

- One **app-level token** (`xapp-…`, scope `connections:write`) for the
  Conductor app. It opens the Socket Mode connection (§4).
- One **bot token** (`xoxb-…`) per app, used to post as that role.
- They are stored like v1's token: an env var, a 0600 file
  (`~/.config/specify/autopilot/slack-<role>-token`), or OpenBao
  (`<mount>/autopilot/slack/<role>` with fields `bot_token`, plus `app_token`
  for the Conductor), read through the existing AppRole. The config holds
  only non-secret IDs: channel, owner, and each bot's user ID. `chat check`
  fills in the user IDs with `auth.test`.
- Every token string is masked by `mask_secrets` before anything is logged,
  stored or posted.

### Scopes (manifests ship with the extension)

| App | Bot scopes | Events |
| --- | --- | --- |
| Conductor | `chat:write`, `chat:write.customize`, `channels:history` (or `groups:history`), `im:history`, `reactions:write`, `files:write`, `app_mentions:read` | `message.channels` (or `message.groups`), `message.im`, `app_mention`, through Socket Mode |
| Reviewer, Developer | `chat:write`, `chat:write.customize`, `reactions:write`, `files:write` | none: the Conductor's connection hears every message in the channel |

Only one app needs to listen. The Conductor receives every message in the
channel and routes it by the mention entities, so the other apps need no
events, no app-level token and no history scope.

## 4. Transport: Socket Mode first, polling as the fallback

**Socket Mode isn't required, but it's better.** Polling (v1) works and stays,
but it adds up to 20 seconds of delay and uses read calls on every tick. Socket
Mode pushes each message within a second.

**Why it is safe for the owner's server.** Socket Mode is an outbound
connection: the bridge dials `wss://…slack.com`, so no port opens and no
public URL exists. Nothing on the internet can reach the machine through it.
The app-level token can only open connections. It can't read or post.

How the bridge uses it:

1. `apps.connections.open` with the app-level token returns a one-time
   `wss://` URL. The bridge connects over TLS, with certificates verified.
2. Every envelope (`events_api`) is acknowledged within 3 seconds by sending its
   `envelope_id` back, *before* any work is done. Work goes onto a queue.
3. Events are deduplicated by `event_id`, because Slack redelivers events that
   were not acknowledged.
4. On `disconnect` (Slack asks for a refresh every few hours), a close frame or
   a network error, the bridge reconnects with back-off (1 s doubling to
   5 min). After any gap it **catches up by polling** `conversations.history` /
   `conversations.replies` from the last seen `ts`, so nothing is lost.
5. Bridge pings keep the connection alive, and missed pongs trigger a reconnect.

**Stdlib only.** The engine has no third-party dependencies, and a test enforces
that. The bridge gets a minimal RFC 6455 client over `ssl` and `socket`, of about
250 lines:
- an HTTP/1.1 upgrade handshake with the `Sec-WebSocket-Key` check;
- masked client frames;
- text and continuation frames;
- ping, pong and close;
- a frame size limit (1 MiB).

Tests drive it against an in-memory socket.

**Fallback.** With no app-level token, or after 3 failed connects in a row, the
bridge polls as in v1. It tries Socket Mode again every 10 minutes.
`health.json` says which mode is live.

## 5. Owner messages: verification

A message counts as the owner's only if **all** of these hold, checked in code:

- `user` equals the configured owner ID, and `team` equals the workspace;
- there is no `bot_id` and no `app_id`, and the subtype is none,
  `thread_broadcast` or `file_share`;
- it is in the project channel or a DM to one of the role bots;
- it is not an edit (`message_changed`) or a deletion. An edit is journaled as a
  note, but it never answers, approves or rejects anything.

Everything else is dropped before the journal. That includes the role bots'
own posts, other people, other apps and workflow bots, and forwarded or shared
messages. This is v1's rule 3, now applied to every role.

## 6. Delivery to the agents

Each verified message is journaled with `to: [roles]` and its Slack reference.
Then:

| Addressee | How it arrives | How fast |
| --- | --- | --- |
| Conductor, live session | `autopilot.py conductor watch` returns an `owner-message` event. The conductor answers with `chat reply` | Seconds |
| Conductor, no live session | The headless conductor (`speckit.autopilot.lead`) is started **only** for developer questions and owner approvals (§7). A plain note never starts a headless call: the bridge reacts 👀, and the note waits for the next step that reads it, or for the next conductor session | Questions and approvals within `conductor.answer_minutes`. Notes at the next step |
| Developer, epic running | The message is added to its `thread.md` (as in v1) and to its **inbox**, which it reads with `chat inbox` after each task and before each step (§10) | At the next task or step |
| Developer, epic not running | It stays in the epic's thread and is read when the epic runs or is retried | When it runs |
| Reviewer | It goes into the next review of that epic. Outside a review, the Conductor says when that will be | At the next review |

**Visible receipts.** The bridge adds 👀 when it journals a message for a role,
and ✅ when that role has read it (its inbox cursor passed the message). If no
role has read it in 30 minutes, the Conductor posts one line: "Developer E3 is
mid-task; it will read this at its next step."

## 7. Approvals in free form

**Who decides.** The live Conductor reads the owner's reply in the run thread,
like any message, and decides what it means. A clear approval ("ship it",
"looks good, start") is recorded. A clear rejection ("no, split E2 first") is
recorded with the reason. Anything unclear gets a one-line question back,
such as "Approve the plan for r1210-market-data and start 2 developers?", and
nothing is recorded.

**What the engine still checks.** The engine doesn't trust the Conductor's
reading alone. It checks the evidence:

```text
autopilot.py approve plan --evidence <journal message id> [--reject] [--note …]
```

`approve` refuses unless the cited message:
- is in the journal with `origin: owner` (verified as in §5), not from a bot or a peer session;
- is in the current run's thread, or a DM to a role bot;
- was posted after the gate opened (after the plan or the report message);
- has not already been used as evidence for another verdict.

The message's text and Slack reference are stored in `approvals.json` with the
verdict. So every approval traces back to a sentence the owner wrote. A peer
session, a developer or a bot can't make one. Even a confused Conductor can
only cite a real owner message.

**Safeguards.**

- **Final merge:** no restate-and-confirm (owner decision). When the owner
  approves the merge in their own words, the evidence check above is enough.
  When the merge is verified, the owner doesn't need to approve it at all (§7a).
- **Headless:** with no live Conductor, the headless conductor reads approvals
  the same way and cites the same evidence. If it isn't sure, it asks and
  records nothing.
- **Fast path:** the exact phrase (`approve plan market-data`) still works with
  no agent at all, including the "did you mean" reply from `1.4.5-autopilot.7`.
- **Never an approval:** reactions, "ok" as an edit, a message in another
  epic's thread, or anything typed before the plan was posted.

## 7a. Gate 2: a verified merge needs no owner

> **⚠️ This changes a rule that exists today.** Until now, gate 2 says *the
> product owner approves the final merge*: `land` refuses to merge into the base
> branch without an owner's `approve land`. This holds in v1 (team-chat.md §8),
> in `docs/reference/agentic-autopilot.md` and in the conductor's instructions.
> Under this change, a run whose work is **verified** merges without the owner.
> Owners who wrote "the owner approves the final merge" into their own project
> instructions (for example a project `CLAUDE.md`) should update them; the
> extension doesn't edit them.

*Owner decision, 2026-12-10:* there is no restate-and-confirm. If the conductor's
review and the tests confirm that the changes satisfy the specs, the merge may
go ahead.

**Opt-in.** A new setting, `run.land_approval`, chooses the rule:
- `owner`: today's rule, and the default, so other projects don't change silently;
- `verified`: this change.

The owner's projects set `verified`.

**Verified means all of these, checked by the engine, not by the agent's word:**

1. Every epic in the run is `merged`. A run with a failed, escalated or blocked
   epic goes to the owner as today.
2. Each merged epic passed its gate (`gate.checks` green) and its review. The
   reviewer's last verdict for each epic was "pass", and every finding was
   fixed or accepted by the conductor with a recorded reason.
3. `land`'s existing combination check passes: the gate checks run on the
   integration branch merged with the base branch as it is now.
4. The conductor's final review of the whole integration diff against the specs
   passes. It runs as one reviewer call and is recorded in
   `.specify/autopilot/report.md` with its verdict.
5. No question is open, and none is waiting for the owner.
6. **No owner-only change** is in the integration diff. These stay
   `needs_human` as before:
   - **New dependency:** a dependency manifest or lock file gained an entry,
     for example `pyproject.toml`, `requirements*.txt`, `package.json`, the
     lock files, `go.mod` or `Cargo.toml`.
   - **Public interface or schema change:** a path matching
     `run.owner_only_paths` changed, or a shared contract in `program.md`
     changed. The default paths are migrations, `*.sql`, OpenAPI/JSON-schema
     files and protobufs. Projects add their public API paths.
   - **File deletion:** any file deleted (`git diff --diff-filter=D`) that
     existed on the base branch.

   During the run, these also stay owner-only for questions: the headless and
   live conductor hand them to the owner (`needs_human`). They join
   `speckit.autopilot.lead`'s existing list: conflicting requirements or a scope
   change; security, privacy, legal or spending; and acceptance criteria the plan
   can't meet.

**What happens.**
- **All six hold:** the engine records the land approval itself, as
  `{"verdict": "approved", "by": "conductor (verified)", "evidence": {gate,
  reviews, final_review, diff_check}}` in `approvals.json`. It lands, and the
  Conductor posts one line, such as
  `🏁 Merged r1210-market-data into main: 5 epics, tests green, review passed`.
- **Any one fails:** gate 2 works as today. The Conductor posts one line that
  @mentions the owner, with the reason, such as
  `🛑 @you merge needs you: E3 adds a dependency (httpx)`. The owner approves in
  their own words (§7).
- **Reject or stop:** the owner's `stop` or "don't merge" still works at any
  time before the merge starts.
- **Undo:** the landed commit is recorded, as today, so `git revert` of one
  merge commit undoes it.

## 8. Channel tools for agents

Agents get CLI tools. None of them touches the network: each one appends to the
journal, and the bridge sends it. Agents never see a token or a Slack ID.

| Tool | What it does |
| --- | --- |
| `chat reply <message-id> <text>` | Replies in the thread of an owner message |
| `chat post [--epic E3] [--status] <text>` | Posts in the role's own thread. `--status` makes it a one-line status message (§9) |
| `chat react <message-id> <emoji>` | Reacts. The emoji must be on a short allowlist (✅ 👀 ⚠️ 🛑 👍 ❓) |
| `chat upload <path> [--epic E3] [--title …]` | Uploads a file into the thread, through `files.getUploadURLExternal` and `files.completeUploadExternal` |
| `chat inbox [--epic E3]` | New messages for this role, then marks them read |
| `chat ask "<question>"` | Files one question for the conductor and queues it (§10). It refuses a list or several questions |
| `chat ping` | Checks that the bridge is alive and when it last talked to Slack (reads `health.json`) |

The role is not a free argument. It comes from the step's environment: the
drive sets `SPECKIT_AUTOPILOT_ROLE=dev-E3` for that pipe, and the conductor
session is `conductor`. A developer can't post as the Conductor or as another
epic.

**Upload guard** (the main way data could leak):
- the file must resolve to a path inside the project or the epic's worktree;
- it must not be git-ignored;
- it must not match the secret deny-list: `.env*`, `*.pem`, `*.key`, `id_*`, `*token*`, `*secret*`, `.specify/autopilot/chat/`, `.git/`;
- it must be at most 1 MiB;
- text files are uploaded only after `mask_secrets`, and as their masked copy;
- images (png, jpg, gif) are allowed;
- everything else is refused.

Each upload is journaled.

**Rate guard:** v1's flood guard (20 posts a minute) covers all bots together,
plus at most 30 tool posts per role per hour. Above that, the posts are folded
into one digest.

### Health and ping/pong

- `chat/health.json` gains one entry for each bot, plus one for the transport:
  ```json
  {"transport": {"mode": "socket", "connected": true, "since": "…", "last_event_at": "…", "reconnects": 2},
   "bots": {"conductor": {"ok": true, "user_id": "U…", "last_ok_at": "…"},
            "dev-1": {"ok": false, "last_error": "invalid_auth"}}}
  ```
  It holds no tokens. A bot with a bad token is marked broken and its posts
  wait; the other bots carry on.
- **ping/pong:** if the owner sends `ping`, or `@Developer 2 ping`, the bridge
  itself replies within seconds, as the bot that was pinged. It needs no agent,
  and it shows the whole path works. The reply reads something like "pong · socket
  connected 3h · last event 12s ago · holding E3". `status` (v1) still replies
  with the full table.

## 9. Short status messages

The owner should be able to follow the channel at a glance, without reading
reports.

- **One line, at most 140 characters**, cut by the renderer at a word boundary
  with "…" if needed. It starts with an emoji and the epic, and names the role
  when it isn't obvious.
- **Posted as a thread reply with "also send to channel"**
  (`reply_broadcast: true`), by owner decision. It shows in the channel stream
  and stays in its thread with the detail around it. The channel shows one line
  per event, and a tap on it opens the full story. This includes every progress
  line in §10.
- **The thread's top message is the title.** Each epic thread starts with its
  title or main theme (`E3 · Price alerts API`), and the run thread with what
  the team delivers. The status lines are replies under it, never new top-level
  posts.
- **Only on events:**

  | Event | Example |
  | --- | --- |
  | started | `🛠️ E3 started: price alerts API (attempt 1)` |
  | milestone | `📐 E3 spec and plan done; building 14 tasks` · `✅ E3 gate green, in review` |
  | blocked | `⏸️ E4 waits for E3 (provides the alerts schema)` |
  | needs the owner | `❓ @you E3 asks: which currencies at launch? (in thread)` |
  | failed / retry | `⚠️ E3 attempt 1 failed at implement: tests timed out; retrying` |
  | progress (§10) | `🔁 E3 implement loop 2/5: 9 of 14 tasks done` · `🔍 E3 review 1: 2 findings, fixing` |
  | done | `🎉 E3 merged · 2 of 5 epics done` |
  | run | `🚀 Plan ready for r1210-market-data: 5 epics · approve?` · `🏁 Run finished: 5 merged · approve the merge?` |

- **Long detail never goes to the channel.** It is posted as normal (not
  broadcast) replies in the thread, at most 1,500 characters each. Anything
  longer is uploaded as a file, or linked by repo path (`.specify/autopilot/report.md`).
- The owner is @mentioned only for "needs the owner", a gate and a failure that
  goes to a human, as in v1.
- **Config:** `chat.status_max_chars: 140` and `chat.broadcast_status: true`.
  With `false`, status lines stay in their threads.

## 10. Progress while an epic runs

*Owner requirement, 2026-12-10.* Today a developer goes quiet once the plan is
approved, then posts one long report at the end. Instead, the owner should see
the epic move, see when it is stuck, and get its questions early.

### Requirement

While an epic runs, its developer posts **one-line progress messages** (§9 format,
at most 140 characters):
- at the start of every pipe step: specify, plan, tasks, implement, converge,
  gate, review and merge;
- at every loop of implement, converge, gate and review, with the loop count and
  its result;
- whenever it is stuck, a retry starts, or it is stalled on the agent's usage
  quota.

It asks the conductor **early and briefly** instead of guessing (below). It ends
with a **short summary and a link** to the detail.

### Where the lines come from

The guarantee doesn't depend on the agent remembering to post. Three sources
feed the same journal, and the bridge posts them as the developer:

1. **Engine hooks (deterministic).** The workflow's engine calls already mark
   the step boundaries:
   - `consult`, `record` and `check-spec`;
   - `gate`, with its loop count and result;
   - `decide`, which marks a review result and the next loop;
   - the drive's start, retry, merge and failure events.

   Each of these posts a progress line. The engine gets small "step started" calls
   for the agent-only steps (specify, plan, tasks, implement, converge, review). It
   adds them as one-line `run` steps before each of those steps in
   `autopilot-epic`.
2. **The developer itself.** Its instructions (the team context it reads before
   every step) tell it to run `chat post --status "<line>"` after each task in
   `tasks.md`, and when it finds something worth knowing ("found an existing
   rate limiter; reusing it"). These are optional colour, not the guarantee.
3. **A silence watchdog in the drive.** The **silence limit**
   (`chat.progress_silence_minutes`) is the longest time a running epic may go
   without a status line before the watchdog posts one for it. It is 15 minutes
   in every step, by owner decision. If an epic has had no progress line for
   that long, the drive posts one built from
   facts. It never guesses. The facts are:
   - the current workflow step and loop;
   - the tasks ticked in `tasks.md`;
   - the files changed since the last line;
   - how long since anything changed.

   *As built:* the agent's output is captured when its step ends, not while it
   runs, so the watchdog uses the worktree (tasks, changed files, commits)
   rather than the last output line.

   An example: `⏳ E3 still implementing: 9 of 14 tasks, 6 files changed, last output 2 min ago`.

**Stuck, retry and quota.**
- **Stuck:** no ticked task, changed file or agent output for
  `chat.stuck_minutes` (default 30). The drive posts `🧱 E3 looks stuck in
  implement: no change for 30 min` and tells the conductor, which decides
  whether to wait, give guidance, or stop and retry.
- **Retry:** posted by the drive when it starts the next attempt, with the reason
  in a few words (§9's failure line, then `🔁 E3 retrying (attempt 2 of 3)`).
- **Quota stall:** an agent CLI exits as soon as it hits its usage limit, so the
  attempt fails with that message at the end of its output (`kind: quota`,
  patterns kept next to the permission patterns). The drive doesn't count it as
  an attempt. It reads the reset time from the message, or waits
  `pipe.quota_wait_minutes`, and resumes the failed step. It posts
  `⏸️ E3 paused: agent usage limit, resumes about 14:00 UTC` once, and
  `▶️ E3 resuming …` when it starts again. After `pipe.max_quota_waits` waits in
  a row, the epic goes to the owner.

### Questions early, one at a time

*Owner requirement, 2026-12-10.* A developer once posted one long message with
several questions in it. Instead, questions should run like a normal
conversation: one question, then its answer, then the next question.

- **Early.** The developer asks as soon as a choice would be costly to guess, at
  any step and not only at the consult steps. It runs `chat ask "<question>"`,
  which files a team question like today's consult does.
- **One question per message.** A question message is at most about 280
  characters. It is a single line with one question mark and no numbered or
  bulleted list. It may end with the developer's pick in a few words
  ("I'd use ISO 4217 codes."). Context, options and the reasoning go to the
  question file, where the conductor reads them. They are not posted to the
  channel. The owner can ask "why?" in the thread.
- **A queue, asked in order.** A developer with several questions files them
  all, and the engine queues them. Each epic has one question in flight. The
  next one is posted only after the previous one has its answer, or its
  escalation line, in the thread. Questions are asked in the order they were
  filed. The developer keeps working on what the open question doesn't block.
- **A short reply.** The conductor answers in the same thread in one message of
  at most about 280 characters. It asks one short follow-up only when the answer
  depends on it. The full rationale goes to `decisions.md`, not to the chat.
- **Escalation.** If the conductor can't decide, it escalates to the owner with
  one line that @mentions them. Only that question waits for the owner; the
  queue moves on to the next question that doesn't depend on it.
- **Silence is not an answer.** When the time is up without an answer, the
  developer posts that it is going ahead on its stated assumption. The
  assumption is recorded as a decision the owner can overturn.

How the engine keeps the order:

- **Live conductor:** `conductor watch` shows the conductor only the head of each
  epic's queue. When `conductor answer` is posted, the engine posts the next
  question.
- **Headless conductor:** it still answers all open questions in one agent call,
  to save calls. Then `record` posts them in pairs (Q1, A1, Q2, A2 …), so the
  thread reads as a conversation either way.
- **Shape checks:** `chat ask` refuses a question that breaks the shape and tells
  the agent why ("one question per call; ask the next after this one is
  answered"). The agent sees the refusal at once and can retry. For the
  existing question files, a file with a list of questions is split into
  separate queued questions, one per list item. A question that is still too
  long is posted cut to fit, and its full text stays in the file.
- **Time:** each question waits up to `conductor.answer_minutes` for the live
  conductor, as today. The consult step's one-hour limit covers the whole
  queue. Whatever is left when the limit is near goes to the headless conductor
  in one call, so a long queue can't time out the step.

### What the current flow does (checked 2026-12-10)

It does not combine questions in one post, but it doesn't converse either:

- **One message per question, all at once.** `collect` in `team.py` posts each
  new question as its own message as soon as it is filed. Every question from a
  step therefore arrives back to back, before any answer. The headless conductor
  then answers all of them in one call (`lead_args` … `ids=Q1,Q2,Q3`), and the
  live conductor's wait covers all of them together.
- **No shape limit.** A single question file can hold several questions in its
  `question` text, for example a numbered list, and nothing rejects it. The posted
  message (`_question_text`) also adds the context, the options and the
  recommendation on extra lines, with no length cap. The same is true of the
  conductor's escalation to the owner (`_ask_owner`). Either of these can produce
  one long message with several questions. That is the likely source of the
  E4 post, though the Slack thread itself couldn't be checked from here.
- **Questions only at consult points.** Questions are collected after specify,
  after plan and tasks, and after each implement loop. Anything the developer
  wonders about in between waits for the next consult point.
- **`pipe.max_questions` (8) is a cap, not a batch.** Filing a ninth question
  for one epic escalates the epic as under-specified. It stays, counted per
  question asked. Repeats answered from the decision log don't count.

### End of the epic

The developer's final post is **at most 5 lines**:

```text
🎉 E3 merged: price alerts API
Built: alert rules, the evaluator and POST /alerts (14 tasks)
Checks: gate green on loop 2 · review: 2 findings fixed
Decisions: 3 (1 by the owner) · assumptions: 1, see the thread
Detail: report-E3.md (attached) · branch autopilot/r1210-market-data/003-price-alerts
```

The full report is uploaded into the thread as a file (masked, through §8's
upload guard), and its repo path is given. No developer message in the
channel is longer than one line, and no thread reply is longer than 1,500
characters.

### Acceptance criteria

Each criterion is checked by an automated test with a fake clock and a fake
pipe, and again in the live smoke test:

1. **No silence:** while an epic is `running`, the gap between two of its progress
   lines never exceeds `chat.progress_silence_minutes` (15 by default), plus one
   drive tick. This holds in every step, implement included.
2. **Every step:** each pipe step the epic runs (specify, plan, tasks, implement,
   converge, gate, review, merge) has at least one progress line, posted within
   one minute of the step starting.
3. **Every loop:** each loop of implement, converge, gate and review has a line
   with its number and its result, for example `gate 2/5: red, 3 tests failing`.
4. **Trouble is reported fast:**
   - a stuck epic is reported within `chat.stuck_minutes` plus one tick;
   - a retry, within one minute of its decision;
   - a quota stall, within one minute of the attempt it stopped.

   Each is reported once, not repeated every tick.
5. **Short:** every progress line is a single line of at most
   `chat.status_max_chars` (140), with secrets masked. It is posted as the
   developer of that epic (watchdog lines too, marked `meta.source: watchdog`).
6. **Questions:** a question filed with `chat ask` appears in the thread within
   one minute once it is at the head of its epic's queue. It gets the conductor's
   answer or an escalation line in the same thread within
   `conductor.answer_minutes`, plus one tick.
7. **Short ending:** the end-of-epic post is at most 5 lines and 700 characters.
   It has the outcome, the checks, the decisions and a link to the detail. When
   the report is longer, it is attached as a file.
8. **Not noisy:** the developer's own lines (`chat post --status`) go out at most
   one a minute. A quicker one is held, and the latest held line is posted when
   the minute is up or the epic ends. The engine's step and loop lines always go
   out, because criteria 2 and 3 require them. A run of one epic for 2 hours posts
   roughly 15 to 40 lines, not hundreds.
9. **One question per message:** every developer question posted to the chat is a
   single line, at most 280 characters, with one question mark and no list. A test
   files a numbered list of 3 questions in one file. It sees 3 separate queued
   questions, and `chat ask` refuses a two-question text with a reason.
10. **Turn by turn:** in an epic thread, developer questions and conductor
    replies alternate. A test files 3 questions at once and expects the thread to
    read Q1, A1, Q2, A2, Q3, A3, in filing order. It checks this for the live
    conductor and for the headless one. An escalated question is followed by
    its escalation line before the next question.
11. **Short replies:** each conductor reply to a developer is at most 280
    characters, with at most one follow-up question.
12. **Nothing lost:** every queued question is asked and answered, or escalated,
    before the step it blocks ends, within the consult step's time limit.
    `pipe.max_questions` still escalates an epic that files more than 8.

## 11. Configuration

```yaml
chat:
  provider: slack
  transport: auto            # auto (Socket Mode, else polling) | socket | poll
  poll_seconds: 20
  status_max_chars: 140
  broadcast_status: true
  progress_silence_minutes: 15   # silence limit: longest a running epic may go without a status line (§10)
  stuck_minutes: 30              # no task, file or output change: report it as stuck
  slack:
    channel_id: ""           # C0123ABCD
    owner_id: ""             # your member ID, U0123ABCD
    bots:                    # user IDs only; chat check fills them in. Tokens never go here.
      conductor: ""
      reviewer: ""
      developer: ""          # the one developer seat (§3)
run:
  max_parallel: 1            # the owner's choice: one epic at a time
  land_approval: verified    # owner (default) | verified: a verified run merges without the owner (§7a)
  owner_only_paths: []       # added to the defaults: migrations, *.sql, OpenAPI/JSON-schema, protobuf
```

Secrets follow v1 and the OpenBao change. Each role's token comes from an env
var, a 0600 file or OpenBao, and never from this file.

## 12. Compatibility

- **One bot still works.** If only the Conductor's bot token is set, everything
  posts through it with custom names, as in v1. Mentions of the other roles
  don't exist, so routing falls back to threads. The Reviewer and Developer apps
  start working when their tokens are added.
- **Polling still works** with no app-level token.
- **Progress lines (§10) need no new tokens.** They work with v1's one bot, and
  with `provider: none` they still go to the journal.
- **Discord** keeps v1 behaviour: one bot, a webhook for the names, polling.
  Progress lines (§10) apply to Discord too, because they are journal
  messages. Gateway support would be its own change.
- **Old journals** render unchanged. New fields (`to`, `status`, `evidence`,
  `source`) are optional.

## 13. Security summary

| Risk | Control |
| --- | --- |
| Someone reaches the server through the chat | No listener and no public URL. Socket Mode and the API calls are outbound only |
| A token leaks to an agent or to Slack | Only the bridge reads tokens. The tools write to the journal. Text is masked before it is stored or posted, and health files hold no tokens |
| Someone else, or a bot, steers the team | The owner check (§5) runs in code before the journal. Bots' and peers' messages never reach an agent |
| A bad approval | Evidence binding (§7), no reactions, and an approval is never reused |
| An unverified change reaches the base branch without the owner | `land_approval: verified` is opt-in. The engine checks all six conditions (§7a): every epic merged, gate and review passed, the combination re-tested, the final review passed, nothing open, no owner-only change. Otherwise the owner approves |
| An agent posts as another role | The role comes from the drive's environment, not from an argument |
| A file upload leaks data | Path, ignore and deny-list checks, a size cap, masking (§8) |
| A progress line leaks data | Watchdog lines use counts and step names. The agent's last output line is masked and cut to fit the line |
| A loop floods the channel | Global and per-role rate guards, the one-line-a-minute fold (§10), then digests |

## 14. Testing

- **WebSocket client:** handshake, masking, fragmented frames, ping/pong, close,
  frame size limit, reconnect and catch-up. Tested against an in-memory socket.
- **Socket Mode:** acknowledged before work, deduplicated by `event_id`, and
  `disconnect` handled. Tested with fake envelopes.
- **Routing:** mentions versus plain names; thread ownership; the one developer
  seat with one and with several running epics; DMs; several mentions; and an
  edit never approving anything.
- **Approvals:** evidence checks, including the wrong author, a bot, before
  the gate opened, a reuse and another thread. Also the exact-phrase fast
  path.
- **Verified land (§7a):** each of the six conditions failing alone sends the
  merge to the owner. All six holding lands with the `conductor (verified)`
  record. `land_approval: owner` keeps today's rule. The diff check is tested
  with a new dependency, a migration, a deleted file and a changed shared
  contract. A plain note never starts a headless call.
- **Tools:** the role taken from the environment, the upload guard, the emoji
  allowlist and the rate guard.
- **Status lines:** the 140-character cut, broadcast on and off, and long detail
  sent to the thread or a file.
- **Progress (§10):** each acceptance criterion, with a fake clock and fake
  pipes. The pipes cover:
  - a long silent implement;
  - a gate red then green;
  - review findings;
  - a stuck step;
  - a quota message;
  - a retry;
  - a question that gets no answer;
  - three questions filed at once, asked and answered turn by turn.
- **Live smoke test (manual):** a real workspace with the 3 apps. It checks:
  - mentions;
  - a thread reply to a running developer;
  - ping/pong;
  - a free-form approval;
  - a forced reconnect;
  - one real epic watched end to end for the §10 criteria.

  It also checks these Slack facts, which come from Slack's documentation and are
  not yet tested live:
  - the 3-second acknowledgement;
  - the refresh disconnects;
  - the free plan's app limit;
  - `reply_broadcast` from a bot.

## 15. Delivery plan

Each step is its own PR and release, usable on its own:

1. **Short status and progress lines (§9, §10):**
   - the renderer, `reply_broadcast` and the 140-character cap;
   - the step hooks and the silence watchdog;
   - stuck and quota detection;
   - `chat ask` and the one-question-at-a-time queue;
   - the 5-line ending with the report attached.

   No new tokens. This is what the owner asked for first.
2. **Channel tools and receipts:** `chat reply/post/react/upload/inbox/ping`,
   the role taken from the environment, the upload guard, per-bot health and
   pong.
3. **Role bots:**
   - multi-token posting;
   - manifests for the Conductor, Reviewer and Developer;
   - mention-only routing (still polling).
4. **Socket Mode:** the stdlib WebSocket client, catch-up and the fallback.
5. **Free-form approvals and the verified merge:**
   - evidence binding, the Conductor's instructions and the headless reader;
   - `run.land_approval: verified` with the six checks;
   - the owner-only diff check;
   - updated gate 2 text in the docs and in the conductor's instructions.

## 16. Decisions and open questions

Decided by the owner (2026-12-10):

- One epic at a time (`run.max_parallel: 1`), one developer per epic, one
  developer app.
- Questions run as a conversation: one question per message (about 280
  characters at most, no lists), asked in order, each after the previous answer.
  The conductor replies briefly in the thread (§10).
- The developer keeps the owner posted while it works (§10). The silence limit
  is 15 minutes, and the epic ends with at most 5 lines and a link.

- **Final merge (§7a):** no restate-and-confirm. A run whose review and tests
  confirm that it satisfies the specs merges without the owner
  (`run.land_approval: verified`). A new dependency, a public interface or schema
  change, and a file deletion stay owner-only (`needs_human`). **This changes
  gate 2**, so owners should update their own project instructions.
- **Status lines:** broadcast thread replies. The top message of each thread is
  its title or main theme, and every status and progress line is a reply
  broadcast to the channel (§9).
- **Silence limit:** the longest time a running epic may go without a status
  line before the watchdog posts one. It is 15 minutes in every step (§10).
  *Suggested by the conductor and still to be confirmed by the owner.*
- **Headless replies:** only for developer questions and owner approvals. Plain
  notes wait for the next step and never start a headless call (§6).

Nothing else is open. Building starts with delivery step 1 (§15) once the owner
says go.
