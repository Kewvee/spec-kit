---
description: "Connect the autopilot team to Slack or Discord (one at a time), switch between them, disconnect, or check the connection"
---

# Autopilot Team Chat

Connect the autopilot team to one chat app so the product owner can follow every epic's thread and reply there: approve the plan and the final merge, answer product questions, stop the run, or leave notes the developers will follow. The team's conversation always lives in the local journal (`.specify/autopilot/threads/`, never committed); the chat app is a window onto it. Exactly one app is connected at a time.

## User Input

```text
$ARGUMENTS
```

One of: `connect slack`, `connect discord`, `disconnect`, `check` (the default when empty).

`AP` below means `python3 .specify/extensions/autopilot/scripts/python/autopilot.py` from the repository root (`python` where `python3` is unavailable). Every `AP` call prints one JSON object.

## Rules

- **Never ask for, accept or repeat a token in this conversation.** The user puts the bot token into a private file or an environment variable themselves. If they paste one here anyway, tell them to revoke it in the app's settings and create a new one.
- Write chat settings to `.specify/extensions/autopilot/local-config.yml` (machine-local, not committed). Use the same keys as the `chat:` section of `autopilot-config.yml`, and change nothing else in that file. IDs are not secrets, but they are personal.
- Only the configured `owner_id`'s messages count. Make sure it is the user's own ID, not a teammate's.

## check

Run `AP chat status`, then `AP chat check`. Report:

- the provider and whether the bridge is running;
- `ok` or each problem, in plain words with its fix;
- `pending` messages and the last error from the health file.

If `provider` is `none`, offer `connect slack` or `connect discord`.

## connect slack

1. Guide the user through creating the app:
   - At <https://api.slack.com/apps>, choose **Create New App**, then **From an app manifest**, and paste `.specify/extensions/autopilot/chat/slack-app-manifest.yml`.
   - Click **Install to Workspace** and copy the **Bot User OAuth Token** (`xoxb-…`).
   - Store the token themselves, in a terminal of their own, without pasting it here. See **Where the token lives** below.
   - Create or pick one channel for this project. A private channel keeps the team's conversation (questions, review findings, failure reasons) to its members; a public one is readable by the whole workspace, but keeps Slack's export possible, and needs `channels:history` added to the manifest's scopes. Invite the bot with `/invite @spec-kit autopilot`.
2. Ask for two IDs:
   - the **channel ID**: channel name → About → at the bottom, like `C0123ABCD`;
   - the user's **member ID**: their profile → ⋮ → Copy member ID, like `U0123ABCD`.
3. Write the settings to `local-config.yml`:
   ```yaml
   chat:
     provider: slack
     slack:
       channel_id: C0123ABCD
       owner_id: U0123ABCD
   ```
4. Run `AP chat check --hello`. On problems, explain the fix and run it again. On success, the channel shows an "Autopilot connected" thread mentioning the user.
5. Optional, so the user can @mention the Reviewer and the Developer: one more app for each, from `.specify/extensions/autopilot/chat/slack-reviewer-manifest.yml` and `slack-developer-manifest.yml`. Install each, invite it to the channel, and store its own Bot User OAuth Token the same way. The token goes in OpenBao at the path named by `chat.slack.roles.<role>.openbao_path`, in `$SLACK_REVIEWER_BOT_TOKEN` / `$SLACK_DEVELOPER_BOT_TOKEN`, or in `~/.config/specify/autopilot/slack-<role>-token` (mode 600). Run `AP chat check` again: its `roles` part names each app's bot. Without these apps, both roles post through the Conductor's app under their names, and only threads (no @mentions) route messages.
6. Finish with **Switching and history** below.

## connect discord

1. Guide the user through creating the bot:
   - At <https://discord.com/developers/applications>, create a **New Application**. Under **Bot**, use **Reset Token** and copy the token. On the same page, switch on **Message Content Intent**.
   - Store the token themselves, in a terminal of their own. See **Where the token lives** below.
   - In **OAuth2 → URL Generator**, choose scope `bot` and only View Channels. Open the URL and add the bot to their server. Permissions chosen there apply to the whole server, so grant the rest on the forum alone.
   - Create a **Forum** channel for this project. In its **Edit Channel → Permissions**, add the bot and allow:
     - View Channel, Send Messages in Posts, Read Message History, Add Reactions;
     - Manage Threads, for the status tags;
     - Manage Webhooks, for the speaker names;
     - Manage Channels, needed only once to create the forum tags. Remove it again after the check below passes.
     
     A leaked token then reaches this forum only.
2. Ask for two IDs. Turn on Developer Mode (User Settings → Advanced) first, then right-click to copy:
   - the **forum channel ID**;
   - the user's **own user ID**.
3. Write the settings to `local-config.yml`:
   ```yaml
   chat:
     provider: discord
     discord:
       forum_channel_id: "123456789012345678"
       owner_id: "234567890123456789"
   ```
   Quote the IDs.
4. Run `AP chat check --hello`. It also creates the status tags and the speaker webhook (stored in `~/.config/specify/autopilot/`, never in the repo). Fix and repeat until it passes.
5. Finish with **Switching and history** below.

## Where the token lives

Ask the user which they prefer. The user does every step in a terminal of their own; never run commands that handle the token or the AppRole login yourself.

- **OpenBao** (recommended when they run one): the bridge logs in with its own AppRole and reads the token from a KV v2 secret. The full setup is in `docs/reference/agentic-autopilot.md`, section *The bot token in OpenBao*. It covers the policy, the AppRole, storing the token through stdin, and the login file `~/.config/specify/autopilot/openbao-approle.json`. Then add to `local-config.yml`, with only references, never a secret:
  ```yaml
  chat:
    <provider>:
      openbao_path: spec-kit/autopilot/<provider>
    openbao:
      address: http://127.0.0.1:8200
  ```
  With `openbao_path` set, OpenBao is the only source. `AP chat check` shows `token_source`. Afterwards, the old token file can be deleted.
- **A private file:** `mkdir -p -m 700 ~/.config/specify/autopilot && (umask 077; read -rs -p 'token: ' t && printf '%s\n' "$t" > ~/.config/specify/autopilot/<provider>-token)`.
- **An environment variable** named by `chat.<provider>.token_env`. It is visible to whatever shell starts the bridge, so prefer the other two.

Either way, anything running as the user's OS account can reach the token. Say so if they ask how safe it is.

## Switching and history

After connecting, run `AP chat status`. If the health shows that replay confirmation is needed, the journal already holds conversations this app has never seen: an earlier run, or the app used before a switch.

- Ask the user whether to post that history into the new app. Replayed messages are marked with their original time.
- On yes, run `AP chat replay --confirm`. On no, tell them the history stays in the local journal, and the agents still read it.

Then run `AP chat bridge --detach`. The bridge also starts by itself whenever a plan is checked or the drive starts. When switching apps, the old app keeps its threads untouched; nothing is deleted.

## disconnect

Run `AP chat stop`, then set `chat.provider: none` in `local-config.yml`. The team keeps working and the journal keeps growing. Reconnecting later replays what was missed, after confirmation.

## What the owner can say in chat

Tell the user once, after a successful connect:

| Message | Where | Effect |
| --- | --- | --- |
| `approve plan <run-id>` / `reject plan <run-id> <why>` | run thread | Gate 1: starts the team, or sends the plan back |
| `approve land <run-id>` / `reject land <run-id> <why>` | run thread | Gate 2: merges into the base branch, or holds |
| `answer <question-id> <decision>` | anywhere | Answers that product question |
| any reply when the epic has exactly one open question | epic thread | Answers it |
| `stop`, `resume`, `status` | run thread | Stop new epics, undo the stop, show where things stand |
| anything else | a thread | A note the developers must follow (in the run thread: for the whole team) |

Approvals count only with the command words (`approve` or `reject`, then `plan` or `land`, then the run) and the current run, from the owner's account. Chat formatting doesn't matter: a reply copied from the bot's prompt with its backticks, a quoted reply (`>`), bold or italics, a leading @mention or a final full stop all read the same. The same holds for `answer`, `ping`, `stop`, `resume` and `status`. A gate command that names no run gets a reply saying so. The run may be named by its ID (`approve plan r1202-market-data`) or by its name (`approve plan market-data`). A near miss records nothing and gets a "did you mean" reply. A reaction or an "ok" does not count.
