# Autopilot (autonomous SDD)

The core `/speckit.*` process needs a person to run each step. The **autopilot** takes a set of requirements and drives them to merged, verified code without that: a conductor plans **epics**, parallel **pipes** build them in git worktrees, and each pipe can leave its loop only through a **deterministic gate**. People decide twice, on the epic plan and on the final merge. Everything between those two gates runs unattended.

The autopilot is a bundled, opt-in extension (`autopilot`) plus two workflows (`autopilot-epic`, `autopilot`). It reuses the core commands unchanged.

```text
requirements (docs/requirements)
      │
  CONDUCTOR   /speckit.autopilot.epics plans epics once → epics.json
      │       plan-check: validate DAG, serialize overlapping epics, assign specs/NNN-slug
  ◆ human gate: approve the epic plan (dag.md)
      │
  SCHEDULER   plain code: worktree + branch per epic, ≤ max_parallel pipes, caps
 ┌────┼────┐
 PIPE PIPE PIPE   specify → plan → tasks → ⟲ implement → converge → GATE → review ⟲
 └────┼────┘      exits only when the gate and an independent reviewer pass
  MERGE       one epic at a time into the run's integration branch, re-verified after each merge
      │
  ◆ human gate: approve the final merge (report.md) → land into the base branch
    (run.land_approval: verified → lands without you when the engine verifies it)
```

## Principles

These come from the autopilot's design and decide most of its behavior:

- **A deterministic scheduler.** The model plans the epics once and does the work inside a pipe. It never coordinates pipes. Ordering, worktrees, retries, caps and merges are plain Python (`.specify/extensions/autopilot/scripts/python/autopilot.py`).
- **A janitor gate.** The only exit from a pipe's loop is a concrete check: the project's tests, lint and type commands pass, every task is done, every acceptance scenario is traced to a test. The implementer's own opinion that it is done does not count.
- **The implementer never grades itself.** A separate reviewer agent, in a separate CLI process, optionally on a different model, judges the diff against `spec.md`. It is read-only, and the gate enforces that.
- **Constraints live in the environment.** Gate checks, commit hooks (never bypassed), the tree fingerprint around the reviewer and the stuck detector are code, not prompt instructions.
- **Nobody works blind.** The autopilot runs like a development team, and every developer knows the big picture and can ask before guessing.

## The team

| Role | Who | Does |
| --- | --- | --- |
| Product owner | You | Approve the plan and the team handbook (gate 1) and the final merge (gate 2); answer product questions |
| Conductor | The agent session that runs `/speckit.autopilot.run`. When that session is closed: the headless `/speckit.autopilot.lead` and a fixed policy | Plan epics and write the team handbook. While the team works: answer developers' questions, decide what happens after each failed attempt, keep decisions consistent |
| Developers | One unattended pipe per epic | Specify, plan and build their epic within the handbook and the decisions |
| Code reviewer | `/speckit.autopilot.review`, a separate agent | Judge each epic's diff against its spec, the handbook and the decisions |
| CI | The gate (plain code) | Tests, lint, types, traced acceptance scenarios, completed tasks |
| Scheduler | `drive` (plain code) | Assign epics, isolate them in worktrees, merge one at a time, enforce caps |

**What every developer reads before every step** (`.specify/autopilot/context/` in its worktree):

- `program.md`, the **team handbook** the conductor writes at planning time: product, architecture, conventions, the shared contracts between epics, glossary, ground rules. You review it at gate 1.
- `epic-context.md`, an **onboarding brief** the scheduler generates in code at every launch: the epic itself, what its dependencies already built (and what they `provide`), which teammates are working in parallel and on which files, which epics wait on this one and what they need, the files this epic owns, and how to ask the conductor.
- `decisions.md`, the team's **decision log**: every answer given so far that binds this epic (program-wide answers, plus answers scoped to this epic).

**Asking before guessing.** Small choices a developer decides and records as assumptions. When a wrong guess would be costly (a contract another epic uses, the data model, public behavior, security, requirements that seem to conflict) it writes a question file and carries on with other work. An unresolved `[NEEDS CLARIFICATION]` marker in a spec becomes a question too.

After specify, after design, and in every build iteration, a `consult → lead → record` trio runs:

1. `consult` (code) files new questions and answers repeats straight from the decision log. While the conductor's session is open, it waits up to `conductor.answer_minutes` for the conductor to answer.
2. The **headless conductor** answers whatever is still open: from the handbook, requirements, constitution and earlier decisions. It marks a question `needs_human` when it is a product decision (scope, conflicting requirements, security or legal, cost). It is read-only, enforced by the same tree fingerprint as the reviewer.
3. `record` (code) publishes each answer to the decision log and hands it back: as an edit replacing the spec marker (every occurrence), or as a `Team Decisions` task for the next `implement`. Answers marked `applies_to: epic` bind only that epic. When two developers asked the same question in parallel, the first answer published wins and the other developer gets that decision instead of a contradicting one. The next step already sees the new decisions.

A question for you pauses **only that developer** (`awaiting-human`). Its slot frees and the rest of the team keeps working. `/speckit.autopilot.run` presents the question with options and the conductor's recommendation; your answer becomes a decision, and the drive resumes that epic where it left off. Caps: `pipe.max_questions` per epic (more means the epic is under-specified and is escalated), and a question the headless conductor fails to answer twice goes to you.

**When an attempt fails.** The epic goes to `triage` and waits for the conductor's decision. Epics that build on it wait too; they are not blocked. The developer posts what went wrong in its own words: the failing step and its explanation. The conductor diagnoses the failure and runs `autopilot.py conductor decide <EPIC> retry|give-up|escalate --note "…"`. A retry can come with guidance (`conductor say --epic <EPIC>`), which the next attempt reads in `thread.md`. A retry starts a fresh workflow run from the first missing artifact; after a gate failure it also gets a fresh iteration allowance. Dependents are blocked only when the epic is given up or escalated, and resetting it later resets them too.

With no conductor session open, or after `conductor.decide_minutes` without a decision, a fixed policy decides:
- retry an infrastructure failure while attempts are left (`pipe.max_attempts`, default 3);
- retry a timeout once, then escalate it: the epic is probably too big for `pipe.timeout_minutes`;
- escalate a permission problem, because retrying cannot fix it;
- keep a gate failure or escalation as it is.

**Permissions for unattended agents.** Developers, the reviewer and the headless conductor run as `claude -p`, which cannot ask anyone for approval. In Claude Code's default mode every file write is therefore refused, and the developer stops without a result. `run.agent_permission_mode` (default `auto`) passes `--permission-mode` to them:
- `auto` lets Claude Code's safety classifier approve normal work (edits, tests, git in the worktree) and block risky actions;
- `acceptEdits` allows edits only, so shell commands need allow rules in `.claude/settings.json`;
- `bypassPermissions` turns every check off: only in a sandbox;
- `""` leaves it to the project's own Claude Code settings.

An operator's own `--permission-mode` in `SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS` wins.

## Commands

You drive the whole autopilot from your agent's chat:

| Command | Purpose |
| --- | --- |
| `/speckit.autopilot.setup` | Once per project: install the workflows, fill the gate from `AGENTS.md` / CI, prove it is green, set limits, commit the setup |
| `/speckit.autopilot.run` | The conductor: preflight, plan epics, **gate 1** (approve the plan in chat), start the unattended drive, **gate 2** (approve the final merge, or with `run.land_approval: verified` a verified merge without you), land. Run it again at any time to continue an interrupted run. `stop` halts new pipes |
| `/speckit.autopilot.status` | Read-only: stage, epic table, budget, recent events, and the evidence-based cause of any failure |
| `/speckit.autopilot.recover` | Act as the human in the loop: diagnose failed or escalated epics, fix them with your approval, reset them and resume |
| `/speckit.autopilot.chat` | Connect the team to Slack or Discord (one at a time), switch, disconnect, or check the connection |

Used internally, and also callable on their own:

| Command | Called by | Purpose |
| --- | --- | --- |
| `/speckit.autopilot.epics` | `run` | Plan epics as a dependency DAG and write the team handbook |
| `/speckit.autopilot.lead` | each pipe | Headless conductor: answer a developer's questions or hand product questions to you |
| `/speckit.autopilot.review` | each pipe | Independent review of one epic's diff; writes a JSON verdict |

Core commands used by each pipe: `/speckit.specify`, `/speckit.plan`, `/speckit.tasks`, `/speckit.implement`, `/speckit.converge`.

The commands call a deterministic engine, `.specify/extensions/autopilot/scripts/python/autopilot.py`, which prints one JSON object per call. You never need to run it yourself. It is also what the headless `autopilot` workflow uses (see [Headless and CI](#headless-and-ci)).

## Get started

Bootstrapping takes two terminal commands. They are the only ones, because no skill exists before Spec Kit is installed. You can also ask your agent to run them.

```bash
uv tool install specify-cli --from <spec-kit checkout or git URL with the autopilot>
cd your-project
specify init --here --force --integration claude --extension autopilot
```

`--here --force` initializes an existing, non-empty project without touching its files. Pick your integration key. From here on, work in the agent's chat:

```text
/speckit.autopilot.setup
/speckit.autopilot.run requirements=docs/requirements
```

Requirements: `git`, a `python3` on PATH (the engine is stdlib-only), and an integration with CLI dispatch for the headless pipes (for example Claude Code, Copilot CLI, Codex). On Windows, make sure `python3` resolves (for example through the `py` launcher alias).

## Setup

`/speckit.autopilot.setup` installs the `autopilot-epic` and `autopilot` workflows, then reads `AGENTS.md`, contributor docs, build manifests and CI to fill `gate.checks` in `.specify/extensions/autopilot/autopilot-config.yml`, and runs them. **A working, green test and lint environment is a prerequisite**: if the base is red, no epic can ever pass, and the run refuses to start. It then reviews the limits with you, flags agent instructions that would stop an unattended pipe, and offers to commit the setup (pipes build from commits).

```yaml
gate:
  checks:
    - name: test
      run: "uv run pytest -q"
    - name: lint
      run: "uv run ruff check ."
pipe:
  max_iterations: 5      # implement→gate iterations per epic
  stuck_after: 2         # identical failures in a row before escalating
  timeout_minutes: 120   # per epic
run:
  max_parallel: 2
  timeout_minutes: 480   # no new pipe starts after this
  max_agent_calls: 200   # cost ceiling for the run
  setup: "uv sync"       # run once in each new worktree
```

## A run, in chat

`/speckit.autopilot.run` reads the run's stage first, so the same command starts, continues and finishes a run:

1. **Preflight.** It checks git, a clean tree, the configured gate (running it on `HEAD`), `specify` on PATH and the installed workflow. It fixes what it can with your permission: running setup, committing your requirements, installing the workflow.
2. **Plan.** The chat agent is the conductor. It plans the epics itself (`/speckit.autopilot.epics`) and validates them into `.specify/autopilot/dag.md`.
3. **Gate 1.** It shows the epic table, dependencies (including any the scheduler added), requirement coverage, assumptions and the worst-case agent-call cost. You approve, ask for changes (it edits and re-validates), or cancel. Only your explicit approval in the conversation counts. It is recorded (`approve plan`, in `.specify/autopilot/approvals.json` with the run ID); `drive` refuses to start without it, and a rejected plan stays rejected until a new plan is checked.
4. **Drive.** Recording the approval starts the scheduler detached from the chat, so the run survives the session. One drive per checkout, guarded by an operating-system lock that a crashed drive cannot leave behind. If the agent can wait it reports changes as they happen; otherwise run `/speckit.autopilot.status` whenever you like.
5. **Gate 2.** When the drive finishes it writes `.specify/autopilot/report.md` and shows it with the integration branch's log and diffstat, plus any epic that needs you (offering `/speckit.autopilot.recover`). You approve the merge or hold.
6. **Land.** Your approval is recorded (`approve land`), then the run's integration branch is merged into your base branch with a merge commit. If the base branch moved during the run, the combination is first merged and verified with every gate check in a scratch worktree, and the base branch only fast-forwards to that verified commit. It then offers to clean up epic branches and worktrees.

To halt new work: `/speckit.autopilot.run stop` (running pipes finish). To check in: `/speckit.autopilot.status`.

## Team chat (Slack or Discord)

The team's conversation can be followed and steered from one chat app. Each run has a thread, and so does each epic. The run thread is started by the **Conductor** and named after what the team will deliver (`epics.json`'s `title`). Each epic thread is started by its developer (**Developer E1**), who says what it will build and reports failures in its own words. The **Conductor** posts its answers, decisions (retry, give up, needs you) and merges. You reply there instead of in the agent chat. Set it up with `/speckit.autopilot.chat connect slack` (or `discord`).

```text
 developer / lead / reviewer / gate ──append──► journal (.specify/autopilot/threads/*.jsonl, local)
                                                   │ ▲
                         agents read thread.md ◄───┘ │ your replies (only your account's)
                                                     │
                                         bridge (one process, no AI) ◄──► Slack channel | Discord forum
```

- **The journal is the memory.** Every message is appended to `.specify/autopilot/threads/`, without touching the network. The journal stays on this machine: git ignores it and `land` never commits it, because it holds your notes, product answers and review findings, which must not reach a pushed (possibly public) branch. A chat outage, a bad token or a rate limit never stops the team. Before every step, each developer reads its epic's thread as `context/thread.md`, together with your notes to the whole team.
- **The bridge is the only network user.** `autopilot.py chat bridge` posts new journal messages and polls the active threads for your replies, every `chat.poll_seconds`. With Slack **Socket Mode** (`chat.transport: auto` and an app-level token `xapp-…` with the scope `connections:write`, from `$SLACK_APP_TOKEN`, `~/.config/specify/autopilot/slack-app-token` or OpenBao `chat.slack.app_openbao_path`), your replies are pushed to it within a second instead. It is an outbound `wss://` connection with certificates verified: nothing listens on your machine and there is no public URL. Each event is acknowledged at once and handled once. After a reconnect (Slack refreshes the connection every few hours) the bridge catches up by polling, and after 3 failed connects it polls for 10 minutes before trying again. Direct messages to the Conductor's app count as messages to the Conductor; the Reviewer's and the Developer's apps do not listen. It starts by itself when a plan is checked or the drive starts, and stops once the run is over and everything is delivered.
- **Only you count.** Replies are accepted only from `chat.<app>.owner_id`. Everyone else's messages, and bots', are ignored and never reach an agent.
- **What you can say.** In the run thread:
  - `approve plan <run-id>` or `reject plan <run-id> <why>`;
  - `approve land <run-id>` or `reject land <run-id> <why>`;
  - `stop`, `resume` and `status`.
  
  In an epic thread, a plain reply answers its open product question if there is exactly one; otherwise use `answer <question-id> <decision>`. Anything else is a note the developers must follow. Approvals need the command words and the current run, by its ID or its name. Chat formatting is ignored: backticks copied from the bot's prompt, a quote marker, bold or italics, a leading @mention or a final full stop. A gate command with no run gets a reply saying the run is missing (`approve plan r1202-market-data` or `approve plan market-data`). A near miss records nothing and gets a "did you mean" reply. A reaction or "ok" does not count.
- **Status lines.** While an epic runs, its developer posts one line (at most `chat.status_max_chars`, 140) at every step (specify, plan, tasks, implement, converge, review) and every loop of the gate and the review. It also posts one when an attempt starts, fails, is retried or pauses for the agent's usage limit. In Slack these are thread replies also sent to the channel (`chat.broadcast_status`), so the channel reads like a progress feed and the detail stays in the thread. If a running epic goes `chat.progress_silence_minutes` (15) without a line, the drive posts one built from facts: the step, tasks ticked, files changed. After `chat.stuck_minutes` (30) with no ticked task and no changed file, it reports the epic as stuck and tells the conductor. A merged epic ends with at most 5 lines and a link to `.specify/autopilot/reports/<run>/<EPIC>.md`.
- **One question at a time.** A developer's questions to the conductor are asked one per message (at most 280 characters, no lists), in order. Each is asked after the previous one is answered, and the conductor's reply is just as short. A question file holding a list is split into separate questions, and `chat ask` refuses two questions at once. Questions only you can answer come as one line that mentions you, with the options under it.
- **Agents' chat tools.** Agents never hold a token: their tools only write to the journal, and the bridge posts. They are `autopilot.py chat post`, `reply --to <id>`, `react --to <id> <emoji>` (✅ 👀 ⚠️ 🛑 👍 ❓), `upload <file>`, `inbox` and `ping`. Who is speaking comes from the drive's environment: a developer speaks only as itself, in its own epic's thread and the run thread. An upload must be inside the checkout, not git-ignored (the autopilot's reports excepted), not secret-looking (`.env`, keys, `*token*` and the like), at most 1 MiB, and text or a png/jpg/gif image. Text is sent as a masked copy. Slack needs the `files:write` scope for attachments; without it the file is named in a text line instead. At most 30 tool posts per agent per hour.
- **One app per role (Slack, optional).** Besides the Conductor's app, the Reviewer and the Developer can each have their own app (`chat/slack-reviewer-manifest.yml`, `chat/slack-developer-manifest.yml`), so you can @mention them. Their tokens come from `chat.slack.roles.<role>` (`openbao_path`, or `token_env`, or `~/.config/specify/autopilot/slack-<role>-token`). A role without a token posts through the Conductor's app under its name. The Conductor's app still listens for everyone and owns each thread's header. With role apps, a message counts for a role only through a real @mention, a reply in its own thread (the run thread is the Conductor's; an epic thread is its developer's), or a channel message that mentions nobody, which goes to the Conductor. A name typed as text is not a mention. A top-level @Developer goes to the epic that is running. The Conductor's session gets its messages from `conductor watch` (`owner_messages`) and answers with `chat reply`.
- **Receipts.** Your note gets 👀 when the team has it and ✅ when the developer has read it (at its next step, or through `chat inbox`). If it is still unread after 30 minutes, the conductor says when the developer will read it. `ping` in any thread gets a `pong` from the bridge itself, with its last contact and what is pending.
- **Approvals in your own words.** In the run thread you may answer the plan or the final merge as you would in a conversation ("looks good, go ahead"). The conductor's open session reads it and records it with `approve … --evidence <message id>`. The engine accepts that only for a message you wrote yourself, in this run's thread, after the plan or report was posted, and not used for another verdict. It stores your words with the verdict. When no conductor session is open, the bridge answers with the exact phrase to use. The exact phrase (`approve plan <run>`) always works.
- **Gate 2 without you (`run.land_approval: verified`, opt-in).** This changes the rule that you approve the final merge. With `verified`, the conductor reviews the whole change against the specs (`final-review`) and runs `land --verified`. The engine merges into the base branch only when all of these hold:
  - every epic merged with a passing gate and review;
  - the combination is re-tested;
  - the final review passed for that exact integration head;
  - no question is open;
  - nothing is owner-only: no new dependency, no deleted file, and no change under `run.owner_only_paths` or the default schema paths (migrations, `*.sql`, OpenAPI / JSON-schema, protobuf).

  Otherwise you get one line saying why, and you approve as before. The approval is recorded as `conductor (verified)` with its evidence. If you wrote "the owner approves the final merge" in your own project instructions, update them.
- **Usage limits.** When an agent stops because it hit its usage limit, the attempt does not count. The drive waits for the reset time the agent gave (or `pipe.quota_wait_minutes`), then resumes the failed step. After `pipe.max_quota_waits` waits in a row, it hands the epic to you.
- **Summaries only.** Messages give the gate results per check and the reviewer's blocking findings in one line each. Raw test output, diffs and environment never leave the repository; messages name the report file instead.
- **Flood guard.** At most `chat.max_posts_per_minute` posts per minute. A bigger backlog is folded into one digest message.
- **Switching apps.** Change the provider with `/speckit.autopilot.chat connect <other>`. The new app's delivery state starts empty, so it posts nothing until you confirm `chat replay --confirm`, which posts the journal's history marked as replayed. The old app keeps its threads.

| | Slack | Discord |
| --- | --- | --- |
| Where | one channel per project | one forum channel per project |
| Thread | a header message (title + live status, edited in place) with replies | a forum post |
| Speaker names | per message (`chat:write.customize`) | per message (a webhook on the forum) |
| Live status | the header's status line | forum tags (`run`/`epic` plus `running`, `needs-owner`, `merged`, …) |
| Hidden metadata | Slack message metadata on every message | none (the journal holds it) |
| Commands outside a thread | yes, top-level messages go to the run thread | no, reply in a post |

Secrets never go in the config. The bot token comes from one of these sources, in this order:

1. **OpenBao**, when `chat.<app>.openbao_path` is set (see below). It is then the only source: if OpenBao fails, the bridge reports the error and does not fall back.
2. The environment variable named by `chat.<app>.token_env`.
3. `~/.config/specify/autopilot/<app>-token` (mode 600; a file other users can read, a link or another user's file is refused).

The autopilot removes the variable from every process it starts (agents, checks, test runs), so only the bridge holds the token. Either way, anything running as your user can read the file or your shell's environment: give the bot no more permissions than listed here. Discord's speaker webhook is stored next to it. Put the IDs (`channel_id` / `forum_channel_id`, `owner_id`) in `local-config.yml`. Slack's free plan works: the journal keeps what Slack hides after 90 days. `autopilot.py chat status` (also part of `status`) reports the bridge, pending messages and the last error.

### The bot token in OpenBao

The bridge can read the token from an [OpenBao](https://openbao.org) KV v2 secret, logging in with its own AppRole. No plaintext token file is needed. Each time it needs the token (at start, and once more if the chat app rejects it, for example after you rotate it), the bridge logs in, reads the secret and revokes its login token straight away. The bot token is kept only in the bridge's memory. The commands below use the `bao` CLI as an OpenBao admin, in your own terminal, never in an agent chat. No secret appears in a command line, so none lands in the shell history or the process list.

1. A policy that can read only this one secret:

   ```bash
   bao policy write spec-kit-autopilot - <<'EOF'
   path "secret/data/spec-kit/autopilot/*" { capabilities = ["read"] }
   # Lets the bridge revoke its own login token. Already in the "default" policy;
   # needed here if the role sets token_no_default_policy.
   path "auth/token/revoke-self" { capabilities = ["update"] }
   EOF
   ```

2. An AppRole just for the bridge. Never reuse a project's own AppRole: its login is often in the project's `.env`, where agents and tests can read it.

   ```bash
   bao auth enable approle   # once per OpenBao
   bao write auth/approle/role/spec-kit-autopilot \
       token_policies=spec-kit-autopilot token_ttl=60s token_max_ttl=120s token_num_uses=3 \
       secret_id_num_uses=0 secret_id_ttl=0
   ```

   - `secret_id_num_uses=0`: the bridge logs in again on every start, so a limited count would lock it out after that many starts.
   - `secret_id_ttl=0`: the secret ID never expires. If you prefer an expiry (for example `2160h`), rotate the secret ID before it ends.
   - Optional: `secret_id_bound_cidrs=127.0.0.1/32` limits logins to this machine. Leave it out if OpenBao runs in a container: there it sees the container network's address, not 127.0.0.1, and every login fails.

3. Store the bot token (typed at a hidden prompt and sent through stdin):

   ```bash
   (read -rs -p 'bot token: ' t && printf '%s' "$t" | bao kv put -mount=secret spec-kit/autopilot/slack token=-)
   ```

4. Save the bridge's login in its private file:

   ```bash
   mkdir -p ~/.config/specify/autopilot && chmod 700 ~/.config/specify/autopilot
   (umask 077
    role=$(bao read -field=role_id auth/approle/role/spec-kit-autopilot/role-id)
    secret=$(bao write -f -field=secret_id auth/approle/role/spec-kit-autopilot/secret-id)
    printf '{"role_id":"%s","secret_id":"%s"}\n' "$role" "$secret" > ~/.config/specify/autopilot/openbao-approle.json)
   ```

   The bridge reads this login only from this file, never from the environment. It therefore never clashes with a project's own `BAO_ROLE_ID`, `BAO_SECRET_ID` or `BAO_TOKEN`, and it never uses `~/.vault-token`.

5. Point the config at it in `local-config.yml`. These are references only; a token, secret ID or unknown key there is rejected:

   ```yaml
   chat:
     slack:
       openbao_path: spec-kit/autopilot/slack   # openbao_field defaults to token
     openbao:
       address: http://127.0.0.1:8200   # https:// for any other host; plain http only to 127.0.0.1
       # mount: secret, approle_mount: approle, namespace: "", ca_cert: /path/to/private-ca.pem
   ```

6. Run `autopilot.py chat check`. It reports `token_source` (where the token came from, never its value). Then delete any old token file (`~/.config/specify/autopilot/slack-token`) and unset the `token_env` variable.

**Rotating.**
- *The bot token:* write the new one as in step 3. A running bridge picks it up when the chat app rejects the old one: it reads OpenBao again, once per rejection. If the token is rejected again right after that, it stops and reports the error.
- *The secret ID:* write a new one as in step 4. Then remove the old one by its accessor; `bao list auth/approle/role/spec-kit-autopilot/secret-id` lists the accessors.

**Outages.** If OpenBao is sealed or unreachable when the bridge starts, the bridge waits with backoff (5 s up to 5 min) and reports `retrying` in `chat status`. A wrong login or policy stops it straight away with the reason.

**Limits.** OpenBao keeps the token out of files and environments, not out of reach. Anything running as your OS user, including the agents, can read `openbao-approle.json` and log in as the bridge. Only running the bridge as a separate OS user would isolate it. Keep the bot's permissions minimal and revoke a token that may have leaked. If revoking the login token fails, the bridge still uses the token it read and reports the problem as `token_warning`; the login token then expires within its `token_ttl`.

## Headless and CI

The same run without a chat is the `autopilot` workflow. Its gates pause until a verdict input is supplied:

```bash
specify workflow run autopilot --input requirements=docs/requirements
specify workflow resume <run_id> --input autopilot_review_epics_verdict=approve
specify workflow resume <run_id> --input autopilot_review_land_verdict=approve
```

Its steps are the engine calls the chat commands make: `preflight --baseline`, the `speckit.autopilot.epics` command, `plan-check`, gate, `approve plan` (records the gate's verdict), `drive`, `report`, gate, `approve land` (records it and lands). Rejecting either gate aborts the workflow, and nothing after it runs.

## The epic plan

Each epic in `epics.json` has an `id`, a kebab-case `slug`, a `title`, `goal`, `scope`, `out_of_scope`, the `requirements` it covers, `acceptance` criteria, `depends_on` and `touches` (paths or globs it will change). `plan-check`:

- rejects unknown or self dependencies, duplicates, missing acceptance criteria and cycles;
- **serializes overlapping epics**: when two independent epics' `touches` may overlap (or one declares none), the later epic gets a dependency on the earlier one, and `dag.md` marks it `(added)`;
- assigns `specs/NNN-<slug>` directories and `autopilot/NNN-<slug>` branches up front, in dependency order, so parallel pipes never race for the next feature number.
- names the run: `plan-check --name market-data` gives the run ID `r<MMDD>-market-data` (kebab-case, at most 30 characters). The conductor picks the name from the epics' common goal. Without a name, the ID ends in a random code. A name already used by an earlier run, its branches or its chat thread gets a short random suffix.

## One pipe

The scheduler runs `autopilot-epic` headlessly inside the epic's worktree with `SPECIFY_FEATURE_DIRECTORY` pre-set. For a single feature from chat, give `/speckit.autopilot.run` a one-feature requirement. It plans one epic and keeps both gates and the isolated worktree. Headless, the pipe also runs alone on the current checkout:

```bash
specify workflow run autopilot-epic --input brief="Add CSV export to reports"
```

Every agent step first reads the team context (handbook, brief, decisions).

| Step | Kind | What happens |
| --- | --- | --- |
| `specify` | agent | Writes `spec.md` from the brief, fitting the handbook; leaves a `[NEEDS CLARIFICATION]` marker only for a costly question |
| `consult → lead → record` | code, agent, code | Spec questions answered by the conductor and written into the spec (or sent to you) |
| `check-spec` | code | Stops the pipe on a spec still waiting for you, a user story without acceptance scenarios, or a project with no gate checks configured; derives scenario IDs |
| `plan`, `tasks` | agent | Plan within the handbook's architecture and contracts; tasks are told the scenario IDs and that tests are required |
| `consult → lead → record` | code, agent, code | Design questions answered before any code is written |
| `implement` | agent | Completes every open task, including converge, team-decision and remediation tasks; asks instead of guessing |
| `converge` | agent | Appends any unbuilt work to `tasks.md` |
| `consult → lead → record` | code, agent, code | Questions raised while building |
| `gate` | code | Runs the checks; on failure appends remediation tasks; on success prepares the review |
| `review` | agent | Independent review against the spec, handbook and decisions (only when the checks pass) |
| `decide` | code | Reads the verdict, appends blocking findings as tasks, ends or continues the loop |
| `result` | code | Exits non-zero unless the pipe passed |

### The gate

All must pass for the pipe to reach review:

| Check | Passes when |
| --- | --- |
| `spec-clarity` | `spec.md` has no `[NEEDS CLARIFICATION` marker |
| `open-questions` | no blocking question to the conductor is still unanswered |
| `tasks-complete` | `tasks.md` has no unchecked task, so the last converge pass appended nothing |
| each `gate.checks` entry | the command exits 0 |
| `acceptance-coverage` | every acceptance scenario ID appears in a test file (and `scenario_command`, when set, passes per scenario) |

**Scenario IDs** are derived from `spec.md` structure: scenario *y* of `### User Story x` in feature `NNN` is `NNN-USx-ASy`. A test covers it when a test file (`gate.acceptance.test_globs`) contains the ID with `-` or `_` separators in any case, so `test_003_us1_as2_empty_report` and `// 003-US1-AS2` both count. Set `scenario_command` (for example `uv run pytest -q -k {tag_underscore}`) to also require each scenario's own tests to pass. Without it, a traced test passes when the whole test command passes; the reviewer is asked to reject tests that only mention an ID.

Failures are appended to `tasks.md` as a new `## Phase N: Autopilot Remediation (iteration k, gate)` section, append-only like converge, so the next `implement` picks them up. Each iteration writes a report to `.specify/autopilot/pipes/<feature>/gate-<k>.md`.

### The reviewer

When the checks pass, the gate stages the epic's work, writes its full diff against the base commit, fingerprints the working tree, and passes `feature_dir`, `diff_file`, `review_file` and `base` to `/speckit.autopilot.review`. The reviewer writes:

```json
{ "verdict": "fail", "summary": "…", "findings": [
  { "id": "R1", "severity": "major", "requirement": "FR-004", "file": "src/x.py",
    "summary": "Empty report crashes", "fix": "Emit the header row" } ] }
```

`decide` then applies these rules:

- `blocker` or `major` findings fail the iteration **whatever verdict the reviewer declared**, and become remediation tasks.
- A missing, malformed or invalid review never passes.
- If the working tree or the commit changed during the review, the epic is escalated: a reviewer must not edit or commit code. Workflow checkpoints and autopilot state are ignored by this check.

Use `run.reviewer_model` (or the workflow's `reviewer_model` input) to review with a different model from the implementer.

### Ending the loop

| Outcome | Cause |
| --- | --- |
| `passed` | gate checks and review passed |
| `failed` | `pipe.max_iterations` reached, or the pipe timed out |
| `awaiting-human` | a question only you can answer; resumes by itself once you answer |
| `escalated` | the same gate failure (normalized) `stuck_after` times in a row, the same blocking review findings repeated, too many questions, an unreadable question file, no gate checks configured, a reviewer or lead that edited files, a merge conflict, or checks failing after merge |

## Scheduling and merging

`drive` is event-driven, not wave-based: a pipe starts as soon as its dependencies are **merged** and a slot is free, so a slow epic only delays its own dependents.

- Every planned run has an ID (for example `r1127-4f2a`). Each epic gets branch `autopilot/<run-id>/NNN-slug` and a worktree under `<repo-parent>/<repo>.worktrees/autopilot/<run-id>/`, branched from the run's integration branch (`autopilot/<run-id>/integration`). A re-plan therefore never reuses an earlier run's branches, worktrees or pipe state. Untracked Spec Kit and agent files (`run.sync_paths`) are copied in; `run.setup` runs until it succeeds once.
- Pipes always read the conductor's current configuration (a snapshot written at each launch), and run with the epic's worktree as the Spec Kit project, whatever the caller's environment says.
- When a pipe passes, its work is committed (commit hooks run) and merged into the integration branch with `--no-ff`, **one at a time**. Autopilot state, workflow checkpoints, `.specify/feature.json`, new files under `.specify/` and exactly the files the scheduler copied in are never committed, even if an agent staged them. Other new files, such as a new skill under `.github/skills/`, are committed and reviewed. A branch that commits runtime files anyway is not merged.
- On a merge conflict the epic branch is rebased onto the integration branch, re-verified, and merged again; if the rebase conflicts the epic is escalated. Nothing is force-resolved.
- After every merge the gate checks run again on the integration branch. If they fail, the merge is reverted and the epic is escalated.
- Epics depending on an epic that did not merge become `blocked`.
- Your base branch and working tree are not touched until `land`.

## Controls

| Control | Setting | Effect |
| --- | --- | --- |
| Iterations per epic | `pipe.max_iterations` | Pipe fails when reached |
| Repeated identical failure | `pipe.stuck_after` | Pipe escalates |
| Wall time per epic | `pipe.timeout_minutes` | The pipe's whole process tree (agent CLIs, checks) is killed and the epic fails |
| Wall time per run | `run.timeout_minutes` | No new pipe starts; running pipes finish |
| Cost ceiling | `run.max_agent_calls` | A pipe reserves its worst case (`5 + 4 × max_iterations` agent calls, including the conductor's consults) before starting. A pipe that would not fit waits while others run (they may use less than they reserved); the run halts only when nothing running can free budget. Every attempt is charged, including crashed ones |
| Parallelism | `run.max_parallel` | Concurrent pipes |
| Attempts per epic | `pipe.max_attempts` (default 3) | After a failed attempt the conductor (or the fixed policy) decides: retry, give up, or hand it to you |
| Conductor wait | `conductor.answer_minutes`, `conductor.decide_minutes` | How long developers wait for the open conductor session before the headless conductor or the fixed policy takes over |
| Emergency stop | `/speckit.autopilot.run stop` | No new pipe starts; running pipes finish |

The agent-call budget is a proxy for cost: integration CLIs do not report spend uniformly. Set it from the price of a typical agent call on your integration.

Configuration is layered like every extension's: `autopilot-config.yml`, then `local-config.yml` beside it (machine-specific, not committed), then `SPECKIT_AUTOPILOT_<SECTION>_<KEY>` environment variables (`SPECKIT_AUTOPILOT_RUN_MAX_PARALLEL=3`; lists as JSON). `pipe.max_iterations` is capped at 25, the workflow's loop ceiling.

## State and recovery

| Path | Contents |
| --- | --- |
| `.specify/autopilot/epics.json`, `epics.md` | The conductor's plan |
| `.specify/autopilot/dag.md` | Validated DAG shown at the plan gate |
| `.specify/autopilot/state.json` | Scheduler state (owned by plain code) |
| `.specify/autopilot/log.jsonl`, `logs/` | Events and each pipe's CLI output |
| `.specify/autopilot/report.md` | Run report shown at the final gate |
| `.specify/autopilot/approvals.json` | The product owner's verdicts on both gates for the current run |
| `.specify/autopilot/threads/` | The team journal: one thread per run and per epic (local, never committed; the team's memory) |
| `.specify/autopilot/chat/` | The bridge's delivery state, health and lock (local) |
| `.specify/autopilot/runs/<run-id>/` | Earlier runs, archived by `new-run` |
| `<worktree>/.specify/autopilot/pipes/<feature>/` | `pipe.json`, `gate-N.md`, `review-N.diff`, `review-N.json` |

- **Interrupted run** (machine slept, terminal closed): `/speckit.autopilot.run` sees the `interrupted` stage and resumes. A pipe process left over from the dead drive is stopped first. A pipe whose workflow run paused or failed is resumed; one whose run was cut off mid-step starts a new run at its first missing artifact, keeping the work on disk. Finished pipes are not repeated.
- **Standalone pipe answered by you**: answering a question of an `autopilot-epic` run started by hand reopens that pipe and tells you the command to continue it (a new run at the right phase).
- **Escalated or failed epic**: `/speckit.autopilot.recover <EPIC>` diagnoses the cause from the gate reports, reviews and logs. It agrees a fix with you (answer a spec question, fix the gate config, a targeted code fix, or resolve a merge conflict) and applies it in the epic's worktree. Then it resets the epic and the epics it blocked, which grants a fresh iteration allowance and restarts the pipe at its build loop without re-running `specify` over the spec, and resumes the drive.
- **Start over**: after a landed (or rejected) run, `/speckit.autopilot.run` asks, then archives it (`new-run`) and plans the next run from fresh epics and a fresh handbook. Team decisions carry over. Branches and worktrees are left in place until you agree to remove them.

## Limitations

- Merges are local. The integration branch is the review surface; open a pull request from it yourself if you want CI and review on GitHub.
- A traced acceptance test passes when the whole test command passes unless `scenario_command` is set, so skipped tests are caught only by the reviewer.
- `touches` overlap is computed from glob prefixes and is conservative: it may serialize epics that could have run in parallel, never the reverse. Epics that change files they did not declare can still conflict at merge time, and the scheduler escalates them rather than resolving the conflict.
- Agent-facing instructions ("do not ask questions") are still prompts. The gate decides whether the result is acceptable; it cannot make an agent productive.
