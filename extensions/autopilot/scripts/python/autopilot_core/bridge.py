"""The bridge: one background process that connects the team journal to a chat app.

Plain code, no AI, the only part of the autopilot that uses the network. Each
tick (``chat.poll_seconds``):

1. **Mirror** new scheduler events from ``log.jsonl`` into the journal.
2. **Listen** to the run thread and active epic threads. Only messages from
   ``chat.<provider>.owner_id`` count; everything else is ignored and never
   reaches an agent. Each owner message is journaled, then run as a command
   (approve/reject a gate, answer a question, stop, resume, status) or kept as a
   note for the developers.
3. **Deliver** journal messages the chat app has not seen, in order, one thread
   per epic plus one for the run, with live status tags. A flood guard caps
   posts per minute and folds a backlog into one digest.
4. Write ``.specify/autopilot/chat/health.json``.

Delivery state is local and per provider (``chat/<provider>.json``). If it is
missing while the journal already has messages (a new provider, a fresh clone),
nothing is posted until ``chat replay --confirm``, so a switch never floods a
channel by accident.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import chat, driver, progress, tools
from .connector import (TAG_NAMES, Connector, ConnectorError, Inbound, Out, display_name,  # noqa: F401
                        make_connector, make_role_connectors, role_token_source, token_source, uses_openbao)
from .util import SECRET_PATTERNS, LockHeld, ensure_state_dir, mask_secrets, now_iso, read_json_lenient, write_json  # noqa: F401

CLI = Path(__file__).resolve().parents[1] / "autopilot.py"
CONDUCTOR = "conductor"
EPIC_TAGS = {
    "pending": "pending", "running": "running", "triage": "running", "passed": "running", "awaiting-human": "needs-owner",
    "merged": "merged", "failed": "failed", "escalated": "needs-owner", "blocked": "blocked",
}
EPIC_LINES = {
    "pending": "⚪ waiting to start", "running": "🟡 in progress", "triage": "🟠 attempt failed, conductor deciding", "passed": "🟡 passed, merging",
    "awaiting-human": "🔵 waiting for the product owner", "merged": "🟢 merged", "failed": "🔴 failed",
    "escalated": "🟠 needs a human", "blocked": "⚫ blocked by a dependency",
}
RUN_LINES = {
    "awaiting-plan-approval": ("needs-owner", "🔵 plan waiting for approval"),
    "plan-rejected": ("blocked", "⚫ plan rejected"),
    "driving": ("running", "🟡 running"),
    "awaiting-human": ("needs-owner", "🔵 questions for the product owner"),
    "interrupted": ("blocked", "⚪ interrupted"),
    "awaiting-land": ("needs-owner", "🔵 final merge waiting for approval"),
    "finished-nothing-merged": ("failed", "🔴 finished, nothing merged"),
    "land-rejected": ("blocked", "⚫ final merge held"),
    "landed": ("landed", "🟢 landed"),
}
FINAL_STAGES = ("landed", "plan-rejected", "land-rejected", "finished-nothing-merged", "no-plan")
MENTION_RE = re.compile(r"^(?:\s*<@!?[A-Za-z0-9]+(?:\|[^>]*)?>\s*)+")
MENTION_ID_RE = re.compile(r"<@!?([A-Za-z0-9]+)(?:\|[^>]*)?>")
GATE_VERBS = ("approve", "reject")
GATES = ("plan", "land")
ANSWER_REST_RE = re.compile(r"^[`*_~]*([^\s:`*_~]+)[`*_~]*[\s:]+(.+)$", re.DOTALL)
# Chat formatting an owner may add or copy along with a command: quote markers,
# a leading @mention, and markup wrapped around the whole message or one word.
QUOTE_RE = re.compile(r"(?m)^[ \t]*(?:>[ \t]?)+")
LEADING_MENTION_RE = re.compile(r"^(?:(?:<@!?[A-Za-z0-9]+(?:\|[^>]*)?>|@[A-Za-z][\w.-]*)[\s,:]*)+")
WRAPPED_RE = re.compile(r"^([`*_~]+)(.+?)\1[.!]*$", re.DOTALL)
FENCE_RE = re.compile(r"^```[A-Za-z]*\s*(.*?)\s*```$", re.DOTALL)
MARKUP = "`*_~"
EDGE_PUNCT = ".,;:!?\"'()[]"
ACTIVE_SECONDS = 24 * 3600


class BridgeError(RuntimeError):
    pass


def unformat(text: str) -> str:
    """The owner's words without the chat's formatting, so a command reads the same however it was typed.

    Slack escapes ``<``, ``>`` and ``&``; a reply copied from the bot's own prompt
    keeps its backticks; a quoted reply starts with ``>``; a message may start
    with a mention. None of that changes what the owner meant.
    """
    out = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    previous = None
    while out != previous:
        previous = out
        out = QUOTE_RE.sub("", out).strip()
        out = LEADING_MENTION_RE.sub("", out).strip()
        fence = FENCE_RE.match(out)
        if fence:
            out = fence.group(1).strip()
        wrapped = WRAPPED_RE.match(out)
        if wrapped:
            out = wrapped.group(2).strip()
    return out


def _bare(word: str) -> str:
    """One word without markup or punctuation around it: `r1211-x`. -> r1211-x."""
    return word.strip(MARKUP + EDGE_PUNCT)


def head_words(text: str, count: int) -> tuple[list[str], str]:
    """Up to ``count`` leading words, each bare, and the rest of the text as typed."""
    words: list[str] = []
    rest = text
    while len(words) < count:
        match = re.match(r"\s*(\S+)(.*)$", rest, re.DOTALL)
        if not match:
            rest = ""
            break
        rest = match.group(2)
        word = _bare(match.group(1))
        if word:  # a token that was only markup (a lone "*") is not a word
            words.append(word)
    return words, rest.strip()


def state_path(root: Path, provider: str) -> Path:
    return chat.chat_dir(root) / f"{provider}.json"


def stop_path(root: Path) -> Path:
    return chat.chat_dir(root) / "STOP"


def _ts(iso: str) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0.0


class Bridge:
    def __init__(self, root: Path, config: dict[str, Any], connector: Connector, clock=time.time,
                 roles: dict[str, Connector] | None = None) -> None:
        self.root = root
        self.config = config
        self.connector = connector  # the Conductor's app: listens, opens threads, edits their status
        # The Reviewer's and the Developer's own apps (Slack), so each can be @mentioned.
        self.roles: dict[str, Connector] = dict(roles or {})
        self.bot_roles: dict[str, str] | None = None  # bot user ID -> role, learned once
        self.owner_team = ""  # the workspace, once known: a message from another one never counts
        self.socket: Any = None  # Socket Mode, when it is on
        self.provider = connector.name
        self.owner_id = str(config["chat"][self.provider].get("owner_id", "")).strip()
        self.clock = clock
        self.path = state_path(root, self.provider)
        loaded = read_json_lenient(self.path)
        self.fresh = not isinstance(loaded, dict)
        self.state: dict[str, Any] = loaded if isinstance(loaded, dict) else {
            "provider": self.provider, "log_offset": 0, "threads": {}, "top_cursor": None,
            "connected_at": now_iso(), "replay_confirmed": False,
        }
        self.recent_posts: list[float] = []
        self._stage: str | None = None
        self.last_error = ""
        self.soft_errors: list[str] = []  # one thread's failure, reported without stopping the others
        self.backoff_until = 0.0

    # ── persistence ──────────────────────────────────────────────────────

    def save(self) -> None:
        write_json(self.path, self.state)

    def needs_replay_confirmation(self) -> bool:
        if not self.fresh or self.state.get("replay_confirmed"):
            return False
        return any(chat.load_thread(self.root, key) for key in chat.thread_keys(self.root))

    # ── one tick ─────────────────────────────────────────────────────────

    def tick(self, listen: bool = True) -> dict[str, Any]:
        if self.needs_replay_confirmation():
            confirmed = read_json_lenient(self.path)
            if isinstance(confirmed, dict) and confirmed.get("replay_confirmed"):
                self.state = confirmed  # `chat replay --confirm` ran while this bridge waited
            else:
                self.last_error = ("the journal already has messages but this chat app has none: run "
                                   "`autopilot.py chat replay --confirm` to post the history, or start fresh")
                self.write_health(blocked=True)
                return {"blocked": "replay confirmation needed"}
        if self.fresh:
            self.fresh = False
            self.save()
        mirrored = self.mirror_events()
        handled = 0
        delivered = 0
        listened = False
        if self.clock() >= self.backoff_until:
            try:
                self.soft_errors = []
                handled = self.listen() if listen else 0
                listened = listen
                delivered = self.deliver()
                self.last_error = "; ".join(self.soft_errors)[:1000]
                self.state["last_ok_at"] = now_iso()
            except ConnectorError as exc:
                self.last_error = str(exc)
                if exc.fatal:
                    self.save()
                    self.write_health()
                    raise
                if exc.retryable:
                    self.backoff_until = self.clock() + (30.0 if exc.retry_after is None else exc.retry_after)
        self.save()
        self.write_health()
        return {"mirrored": mirrored, "handled": handled, "delivered": delivered, "pending": self.pending(),
                "listened": listened}

    # ── 1. scheduler events → journal ────────────────────────────────────

    def mirror_events(self) -> int:
        log_path = ensure_state_dir(self.root) / "log.jsonl"
        if not log_path.is_file():
            self.state["log_offset"] = 0
            return 0
        size = log_path.stat().st_size
        offset = int(self.state.get("log_offset", 0))
        if offset > size:
            offset = 0  # the log was archived by new-run and started over
        with log_path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read()
        complete = data[: data.rfind(b"\n") + 1] if b"\n" in data else b""
        self.state["log_offset"] = offset + len(complete)
        count = 0
        state = read_json_lenient(ensure_state_dir(self.root) / "state.json")
        for line in complete.decode("utf-8", "replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(state, dict):
                for message in render_event(self.root, self.config, state, event):
                    chat.post(self.root, **message)
                    count += 1
        return count

    # ── 2. owner replies → commands and notes ────────────────────────────

    def active_threads(self) -> list[str]:
        state = read_json_lenient(ensure_state_dir(self.root) / "state.json")
        keys: list[str] = []
        if isinstance(state, dict):
            run = driver.run_id(state)
            keys.append(chat.run_thread(run))
            for epic in state["epics"].values():
                key = chat.epic_thread(run, epic["id"])
                path = chat.thread_path(self.root, key)
                recent = path.is_file() and self.clock() - path.stat().st_mtime < ACTIVE_SECONDS
                if epic["status"] not in ("merged", "blocked") or recent:
                    keys.append(key)
        return [k for k in keys if self.state["threads"].get(k, {}).get("ref")]

    def listen(self) -> int:
        handled = 0
        if not self.owner_id:
            return 0
        for key in self.active_threads():
            info = self.state["threads"][key]
            try:
                messages, info["cursor"] = self.connector.fetch(info["ref"], info.get("cursor"))
            except ConnectorError as exc:
                if exc.fatal or exc.retryable:
                    raise
                self.soft_errors.append(f"{key}: {exc}")  # e.g. a deleted thread: keep serving the rest
                continue
            for message in messages:
                if not message.is_bot and message.author_id == self.owner_id:
                    self.handle(key, info["ref"], message)
                    handled += 1
            self.save()
        if self.connector.caps.top_level:
            messages, self.state["top_cursor"] = self.connector.fetch_top_level(self.state.get("top_cursor"))
            state = read_json_lenient(ensure_state_dir(self.root) / "state.json")
            run_key = chat.run_thread(driver.run_id(state)) if isinstance(state, dict) else None
            for message in messages:
                if not message.is_bot and message.author_id == self.owner_id and run_key:
                    self.handle(run_key, None, message)
                    handled += 1
        return handled

    def _bot_roles(self) -> dict[str, str]:
        """Bot user ID -> role, from the config or each app's own identity (asked once)."""
        if self.bot_roles is None:
            found: dict[str, str] = {}
            complete = True
            roles_cfg = self.config["chat"].get(self.provider, {}).get("roles", {}) or {}
            for role, conn in (("conductor", self.connector), *self.roles.items()):
                user = str((roles_cfg.get(role) or {}).get("user_id") or "").strip()
                if not user and hasattr(conn, "whoami"):
                    try:
                        user = conn.whoami()
                    except ConnectorError:
                        user, complete = "", False
                if user:
                    found[user] = role
            if not complete:
                return found  # ask the apps that did not answer again next time
            self.bot_roles = found
        return self.bot_roles

    def route(self, key: str, thread_ref: str | None, raw: str) -> tuple[str, list[str], str]:
        """Who an owner message is for: (thread, roles, a reply from the conductor or "").

        With one app for the whole team, nobody can be @mentioned: return no roles
        (everyone in the thread reads it, as before). With role apps, only a real
        mention, the role's own thread, or a DM counts; a name typed as text does not.
        """
        if not self.roles:
            return key, [], ""
        bots = self._bot_roles()
        mentioned = [bots[m] for m in MENTION_ID_RE.findall(raw) if m in bots]
        epic = _epic_of(self.root, key)
        if thread_ref is None and "developer" in mentioned:
            # A top-level @Developer: the epic that is running now.
            state = read_json_lenient(ensure_state_dir(self.root) / "state.json") or {}
            running = [e["id"] for e in state.get("epics", {}).values() if e.get("status") == "running"]
            if len(running) == 1:
                epic, key = running[0], chat.epic_thread(driver.run_id(state), running[0])
            else:
                note = ("No epic is running right now; I'll keep this for the next one." if not running else
                        f"Which epic: {' or '.join(running)}? Reply in its thread.")
                return key, ["conductor"], note
        roles: list[str] = []
        for role in mentioned or (["developer"] if epic else ["conductor"]):
            name = f"dev-{epic}" if role == "developer" and epic else role
            if name not in roles:
                roles.append(name)
        note = ""
        if roles == ["reviewer"]:
            note = (f"The reviewer reads this at {epic}'s next review." if epic
                    else "The reviewer reads this at the next review.")
        return key, roles, note

    def _seen(self, ref: str) -> bool:
        """Each owner message is handled once, whether it came pushed (Socket Mode) or polled."""
        seen = self.state.setdefault("seen_refs", [])
        if ref in seen:
            return True
        self.state["seen_refs"] = [*seen[-1999:], ref]
        return False

    def on_event(self, event: dict[str, Any]) -> bool:
        """A Slack event pushed over Socket Mode. Only the owner's own written messages count."""
        if event.get("type") not in ("message", "app_mention") or not self.owner_id:
            return False
        if event.get("bot_id") or event.get("app_id") or event.get("subtype") not in (None, "", "thread_broadcast",
                                                                                         "file_share"):
            return False  # bots, edits, deletions, joins: never
        if str(event.get("user", "")) != self.owner_id:
            return False
        if not self.owner_team and hasattr(self.connector, "whoami"):
            try:
                self.connector.whoami()
                self.owner_team = str(getattr(self.connector, "team_id", "") or "")
            except ConnectorError:
                pass
        if self.owner_team and event.get("team") and event.get("team") != self.owner_team:
            return False  # the same user ID in another workspace is someone else
        state = read_json_lenient(ensure_state_dir(self.root) / "state.json")
        if not isinstance(state, dict):
            return False
        run_key = chat.run_thread(driver.run_id(state))
        ts, thread_ts = str(event.get("ts", "")), str(event.get("thread_ts") or "")
        inbound = Inbound(ref=ts, author_id=self.owner_id, is_bot=False, text=str(event.get("text", "")))
        if event.get("channel_type") == "im":
            self.handle(run_key, None, inbound, direct=True)  # a DM to a role app: for the Conductor
            return True
        if str(event.get("channel", "")) != str(getattr(self.connector, "channel", "")):
            return False
        if thread_ts and thread_ts != ts:
            key = next((k for k, info in self.state["threads"].items() if info.get("ref") == thread_ts), None)
            if key is None:
                return False  # a thread that is not the team's
            self.handle(key, thread_ts, inbound)
        else:
            self.handle(run_key, None, inbound)
        self.save()
        return True

    def handle(self, key: str, thread_ref: str | None, message: Inbound, direct: bool = False) -> None:
        if self._seen(message.ref):
            return
        raw = message.text
        text = MENTION_RE.sub("", raw).strip()
        if not text:
            return
        key, to, routed = self.route(key, thread_ref, raw)
        if direct and self.roles:
            to = ["conductor"]
        for user, role in self._bot_roles().items() if self.roles else ():
            text = re.sub(rf"<@!?{re.escape(user)}(?:\|[^>]*)?>", f"@{role.capitalize()}", text)
        kind, action = self.classify(key, text)
        # The owner's words go into the journal first, so the thread reads in order.
        chat.post(self.root, key, "owner", text, kind=kind, origin={"provider": self.provider, "ref": message.ref},
                  meta={"to": ",".join(to)} if to else None)
        try:
            reply, ok = action() if action else ("", True)
        except Exception as exc:  # noqa: BLE001 - a failed command must not take the bridge down
            reply, ok = f"That command failed: {public_text(self.root, exc, 300)}", False
        reply = reply or (routed if action is None else "")
        if action is None and not reply and key.startswith("run-") and not conductor_live(self.root):
            stage = driver.run_status(self.root)["stage"]
            gate = {"awaiting-plan-approval": "plan", "awaiting-land": "land"}.get(stage)
            if gate:
                run = key[len("run-"):]
                reply = (f"Noted. The conductor reads replies in your own words when its session is open; "
                         f"to decide now, reply `approve {gate} {run}` or `reject {gate} {run} <why>`.")
        if reply:
            chat.post(self.root, key, CONDUCTOR if self.roles else "autopilot", reply, kind="reply")
        try:
            if action is None:
                # A note: 👀 now, ✅ once the developer (or the conductor) has read it.
                self.connector.react(thread_ref or "", message.ref, "eyes")
            else:
                self.connector.acknowledge(thread_ref or "", message.ref, ok)
        except ConnectorError:
            pass  # a missing reaction is cosmetic

    def classify(self, key: str, text: str):
        """What an owner message means: (journal kind, action returning (reply, ok)) or a note."""
        plain = unformat(text)
        words, rest = head_words(plain, 3)
        lowered = words[0].lower() if len(words) == 1 and not rest else ""
        verb = words[0].lower() if words else ""
        which = words[1].lower() if len(words) > 1 else ""
        if verb in GATE_VERBS and which in GATES and len(words) < 3:
            # It reads as a gate decision but names no run: say so instead of "Noted".
            def no_run() -> tuple[str, bool]:
                run = driver.run_status(self.root).get("run_id") or "<run>"
                example = f"`{verb} {which} {run}`" + (" followed by the reason" if verb == "reject" else "")
                return f"Nothing was recorded: name the run, as in {example}.", False

            return "note", no_run
        if verb in GATE_VERBS and which in GATES:
            run, why = words[2], rest.strip(MARKUP + " \n")

            def decide() -> tuple[str, bool]:
                code, out = driver.approve(
                    self.root, self.config, which.lower(), accept=verb.lower() == "approve",
                    by=f"product owner ({self.provider} {self.owner_id})", via=self.provider, note=why,
                    expected_run=run, cli=CLI,
                )
                return public_text(self.root, _approval_reply(which, verb, code, out), 400), code == 0

            return "command", decide
        if verb == "answer":
            _, after = head_words(plain, 1)
            answer = ANSWER_REST_RE.match(after)
            if answer:
                return "answer", lambda: self.answer(answer.group(1), answer.group(2).strip())
        if lowered == "ping":
            return "command", lambda: (self.pong(), True)
        if lowered == "stop":
            def stop_run() -> tuple[str, bool]:
                path = driver.stop_file(self.root)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("stop requested from chat\n", encoding="utf-8")
                return "Stop requested: no new epics start; running ones finish.", True

            return "command", stop_run
        if lowered == "resume":
            def resume_run() -> tuple[str, bool]:
                driver.unstop(self.root)
                return "Stop withdrawn: epics start again while the drive runs.", True

            return "command", resume_run
        if lowered == "status":
            return "command", lambda: (status_text(self.root), True)
        epic = _epic_of(self.root, key)
        if epic:
            waiting = [q for q in driver.human_questions(self.root) if q.get("epic") == epic]
            if len(waiting) == 1:
                return "answer", lambda: self.answer(waiting[0]["id"], text)
        return "note", None

    def pong(self) -> str:
        """Answered by the bridge itself, no agent: proves the whole path works."""
        last = self.state.get("last_ok_at")
        ago = f"{int(self.clock() - _ts(last))} s ago" if last else "not yet"
        stage = driver.run_status(self.root).get("stage", "?")
        return (f"pong · {self.provider}, polling every {self.config['chat']['poll_seconds']} s · "
                f"last contact {ago} · {self.pending()} pending · run: {stage}")

    def answer(self, question_id: str, text: str) -> tuple[str, bool]:
        code, out = driver.answer(self.root, question_id, text.strip())
        if code == 0:
            rest = f" Still waiting: {', '.join(out['still_open'])}." if out.get("still_open") else ""
            return f"Recorded as the answer to {question_id}; it is now a team decision.{rest}", True
        return f"Could not record that answer: {public_text(self.root, out.get('error'), 300)}", False

    # ── 3. journal → chat app ────────────────────────────────────────────

    def pending(self) -> int:
        total = 0
        for key in chat.thread_keys(self.root):
            total += max(0, len(chat.load_thread(self.root, key)) - self.state["threads"].get(key, {}).get("delivered", 0))
        return total

    def _budget(self) -> int:
        now = self.clock()
        self.recent_posts = [t for t in self.recent_posts if now - t < 60]
        return max(0, int(self.config["chat"]["max_posts_per_minute"]) - len(self.recent_posts))

    def _out(self, message: dict[str, Any]) -> Out:
        text = message["text"]
        if _ts(str(message.get("at", ""))) < _ts(str(self.state.get("connected_at", ""))) - 1:
            text = f"_(from {str(message.get('at', ''))[:16].replace('T', ' ')} UTC, replayed)_\n{text}"
        meta = {"run": "", **message.get("meta", {}), "thread": message["thread"], "kind": message.get("kind", ""),
                "author": message["author"], "id": message["id"]}
        broadcast = bool(message.get("status")) and bool(self.config["chat"].get("broadcast_status", True))
        return Out(author=display_name(message["author"]), text=text, mention_owner=bool(message.get("mention_owner")),
                   meta={k: v for k, v in meta.items() if v}, broadcast=broadcast)

    def deliver(self) -> int:
        delivered = 0
        self._stage = None
        keys = sorted(chat.thread_keys(self.root), key=lambda k: (not k.startswith("run-"), k))
        for key in keys:
            info = self.state["threads"].setdefault(key, {"delivered": 0})
            messages = chat.load_thread(self.root, key)
            start = info["delivered"]
            outgoing = [m for m in messages[start:] if not m.get("origin")]
            if not outgoing:
                info["delivered"] = len(messages)
                continue
            budget = self._budget()
            if budget == 0:
                continue
            title, status, tags = self.thread_header(key)
            targets = {m["id"]: m["origin"].get("ref", "") for m in messages if m.get("origin")}
            spoken = [m for m in outgoing if m.get("kind") != "react"]
            if len(spoken) > budget:
                # A backlog bigger than this minute's allowance: fold it into one digest.
                self._send(info, title, status, tags, _digest(spoken))
                info["delivered"] = len(messages)
                delivered += 1
                self.save()
            else:
                for index in range(start, len(messages)):
                    if not messages[index].get("origin"):
                        self._send(info, title, status, tags, messages[index], targets)
                        delivered += 1
                    info["delivered"] = index + 1  # saved per message: a crash never re-posts
                    self.save()
        # Live status of every thread (new epics state, merges, questions).
        for key, info in self.state["threads"].items():
            if info.get("ref"):
                title, status, tags = self.thread_header(key)
                if info.get("status") != status:
                    try:
                        self.connector.set_status(info["ref"], title, status, tags)
                    except ConnectorError as exc:
                        if exc.fatal or exc.retryable:
                            raise
                        self.soft_errors.append(f"{key} status: {exc}")
                        continue
                    info["status"] = status
                    self.save()
        return delivered

    def _conn(self, author: str) -> Connector:
        """The app a role speaks through: its own, or the Conductor's under the role's name."""
        role = "developer" if author.startswith("dev-") else author
        return self.roles.get(role, self.connector)

    def _send(self, info: dict[str, Any], title: str, status: str, tags: list[str], message: dict[str, Any],
              targets: dict[str, str] | None = None) -> None:
        kind = message.get("kind")
        conn = self._conn(message["author"])
        if kind == "react":
            target = (targets or {}).get(message.get("meta", {}).get("target", ""))
            if info.get("ref") and target:
                try:
                    conn.react(info["ref"], target, message["meta"].get("emoji", "white_check_mark"))
                except ConnectorError as exc:
                    if exc.fatal or exc.retryable:
                        raise
            return  # a reaction is not a post
        out = self._out(message)
        if not info.get("ref"):
            if conn is not self.connector and hasattr(self.connector, "open_header"):
                # The Conductor's app owns the header (only it may edit the status line later);
                # the first message itself comes from the speaker's own app.
                info["ref"] = self.connector.open_header(title, status, tags, out)
                conn.post(info["ref"], out)
            else:
                info["ref"] = self.connector.open_thread(title, status, tags, out)
            info["status"] = status
        elif kind == "file" and self._upload(info["ref"], message, out, conn):
            pass
        else:
            conn.post(info["ref"], out)
        self.recent_posts.append(self.clock())

    def _upload(self, thread: str, message: dict[str, Any], out: Out, conn: Connector) -> bool:
        """Upload a staged file; False (post the text instead) when the app cannot take files."""
        staged = str(message.get("meta", {}).get("file", ""))
        outbox = (chat.chat_dir(self.root) / "outbox").resolve()
        path = (self.root / staged).resolve()
        if not staged or outbox not in path.parents or not path.is_file() or not conn.caps.files:
            return False
        try:
            conn.upload(thread, path.read_bytes(), str(message["meta"].get("name") or path.name),
                                  message["text"].lstrip("📎 ").strip(), out)
        except ConnectorError as exc:
            if exc.retryable:
                raise
            self.soft_errors.append(f"upload: {exc}")  # e.g. no files:write scope: say it in text instead
            return False
        return True

    def _run_stage(self) -> str:
        if getattr(self, "_stage", None) is None:
            self._stage = driver.run_status(self.root)["stage"]
        return self._stage

    def thread_header(self, key: str) -> tuple[str, str, list[str]]:
        state = read_json_lenient(ensure_state_dir(self.root) / "state.json")
        if isinstance(state, dict):
            run = driver.run_id(state)
            if key == chat.run_thread(run):
                tag, line = RUN_LINES.get(self._run_stage(), ("running", "🟡 running"))
                return driver.run_title(self.root, state), f"{line} · run {run}", ["run", tag]
            for epic in state["epics"].values():
                if key == chat.epic_thread(run, epic["id"]):
                    return (f"{epic['id']} · {epic['title']}",
                            f"{EPIC_LINES.get(epic['status'], epic['status'])} · run {run}",
                            ["epic", EPIC_TAGS.get(epic["status"], "running")])
        if key.startswith("run-"):
            return f"Autopilot run {key[4:]}", "archived", ["run"]
        return key, "", ["epic"]

    # ── health ───────────────────────────────────────────────────────────

    def write_health(self, blocked: bool = False) -> None:
        write_json(chat.chat_dir(self.root) / "health.json", {
            "provider": self.provider,
            "ok": not self.last_error and not blocked,
            "last_ok_at": self.state.get("last_ok_at"),
            "last_error": self.last_error,
            "pending": self.pending(),
            "backoff_until": datetime.fromtimestamp(self.backoff_until, timezone.utc).isoformat()
            if self.backoff_until > self.clock() else None,
            "owner_configured": bool(self.owner_id),
            "token_source": token_source(self.provider, self.config["chat"]),
            "token_warning": getattr(self.connector, "token_warning", "") or None,
            "transport": self.socket.health() if self.socket is not None
            else {"mode": "poll", "poll_seconds": self.config["chat"]["poll_seconds"]},
            # One entry per app; never a token.
            "bots": {"conductor": {"ok": not self.last_error, "own_app": True},
                     **{role: {"ok": True, "own_app": True} for role in self.roles},
                     **{role: {"own_app": False, "posts_as": "conductor's app"}
                        for role in ("reviewer", "developer") if role not in self.roles
                        and self.provider == "slack"}},
            "checked_at": now_iso(),
        })


# ── rendering ────────────────────────────────────────────────────────────────


def public_block(root: Path, text: Any, limit: int = 1500) -> str:
    """Like :func:`public_text`, keeping line breaks (an agent's own explanation).

    Secrets are masked over the whole text first: a key block or a
    ``password:`` with its value on the next line spans lines.
    """
    lines = [public_text(root, line, limit) for line in mask_secrets(str(text or "")).splitlines()]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    clean = "\n".join(kept).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def public_text(root: Path, text: Any, limit: int = 200) -> str:
    """Machine-made text (failure reasons, errors) made fit to leave the machine.

    Failure reasons can hold the tail of a pipe's stderr or git's output. Before
    they go to the chat app: one line, clipped, secret-looking values masked,
    and the repository and home paths shortened, so no raw output, credential
    or directory layout of this server is posted.
    """
    clean = " ".join(str(text or "").split())
    for pattern, replacement in SECRET_PATTERNS:
        clean = pattern.sub(replacement, clean)
    for prefix, short in ((str(root.resolve()), "."), (str(root), "."), (str(Path.home()), "~")):
        if len(prefix) > 1:
            clean = re.sub(re.escape(prefix) + r"(?![\w.-])", short, clean)
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _epic_of(root: Path, key: str) -> str | None:
    """The epic whose thread ``key`` is, in the current run (run IDs may contain hyphens)."""
    state = read_json_lenient(ensure_state_dir(root) / "state.json")
    if not isinstance(state, dict):
        return None
    prefix = driver.run_id(state) + "-"
    epic = key[len(prefix):] if key.startswith(prefix) else ""
    return epic if epic in state.get("epics", {}) else None


def _digest(messages: list[dict[str, Any]]) -> dict[str, Any]:
    lines = [f"{len(messages)} updates (folded to stay under the posting limit):"]
    for message in messages:
        first = " ".join(message["text"].split())[:200]
        lines.append(f"• {chat.author_label(message['author'])}: {first}")
    last = messages[-1]
    return {**last, "author": CONDUCTOR, "kind": "event", "status": False, "text": "\n".join(lines),
            "mention_owner": any(m.get("mention_owner") for m in messages)}


def _approval_reply(gate: str, verb: str, code: int, out: dict[str, Any]) -> str:
    if code != 0 and not out.get("verdict"):
        guess = out.get("did_you_mean")
        if guess:
            return (f"That is not the current run. Did you mean **{guess}**? Nothing was recorded; "
                    f"to {verb} it, reply `{verb} {gate} {guess}`.")
        return f"Could not {verb} the {gate}: {out.get('error') or 'unknown error'}"
    if verb == "reject":
        return (f"The {gate} is rejected for run {out.get('run_id')}. "
                "Nothing more happens until the conductor revises it.")
    if gate == "plan":
        drive = out.get("drive") or {}
        if drive.get("started") or drive.get("already_running"):
            return f"Plan approved for run {out.get('run_id')}: the team starts now."
        return f"Plan approved, but the drive did not start: {drive.get('error', 'unknown error')}"
    landed = out.get("land") or {}
    if landed.get("landed"):
        return f"Final merge approved and landed at `{str(landed.get('commit'))[:12]}`."
    return f"Final merge approved, but landing failed: {landed.get('reason')}"


def status_text(root: Path) -> str:
    status = driver.run_status(root)
    if "epics" not in status:
        return f"Stage: {status['stage']}."
    lines = [f"Run {status.get('run_id')}: {status['stage']}, agent calls ≈ {status.get('agent_calls_used')}."]
    lines += [f"• {e['id']}: {e['status']}" + (f" ({public_text(root, e['reason'], 120)})" if e.get("reason") else "")
              for e in status["epics"]]
    if status.get("questions_for_human"):
        lines.append("Questions for you: " + ", ".join(q["id"] for q in status["questions_for_human"]))
    return "\n".join(lines)


def _message(thread: str, author: str, text: str, kind: str = "event", mention: bool = False,
             **meta: Any) -> dict[str, Any]:
    return {"thread": thread, "author": author, "text": text, "kind": kind, "mention_owner": mention, "meta": meta}


def _status(thread: str, author: str, text: str, limit: int, mention: bool = False, **meta: Any) -> dict[str, Any]:
    """A one-line status line: also shown in the channel (design/team-chat-v2.md §9)."""
    return {**_message(thread, author, progress.line(text, limit), "status", mention, **meta), "status": True}


def render_event(root: Path, config: dict[str, Any], state: dict[str, Any], event: dict[str, Any]) -> list[dict[str, Any]]:
    """Scheduler events (``log.jsonl``) as journal messages.

    The conductor speaks in the run thread and for decisions; each epic's
    developer (``dev-<EPIC>``) opens and reports in its own thread.
    """
    run = driver.run_id(state)
    name = event.get("event")
    epic_id = event.get("epic")
    epic = state["epics"].get(epic_id) if epic_id else None
    run_key = chat.run_thread(run)
    epic_key = chat.epic_thread(run, epic_id) if epic else ""
    dev = f"dev-{epic_id}"
    reason = public_text(root, event.get("reason", ""), 300)  # may hold pipe stderr: never post it raw
    note = public_text(root, event.get("note", ""), 600)
    meta = {"run": run, "event": name, "epic": epic_id}
    limit = progress.limit_of(config)
    if name == "planned" and event.get("run") == run:
        return [_message(run_key, CONDUCTOR, plan_text(config, state, root), "plan", True, **meta)]
    if name in ("approved", "rejected"):
        via = event.get("via", "")
        if via == "verified":
            merged = sum(1 for e in state["epics"].values() if e["status"] == "merged")
            return [_status(run_key, CONDUCTOR, f"🏁 Merging {run} into {state['base_branch']} without you: {merged} "
                            "epics, tests green, reviews and the final review passed, nothing owner-only",
                            limit, **meta)]
        text = f"The {event.get('gate')} was {name} by the product owner" + (f" ({via})." if via else ".")
        return [_message(run_key, CONDUCTOR, text, "approval", **meta)]
    if name == "final-review":
        word = "passed" if event.get("verdict") == "pass" else "found problems"
        return [_message(run_key, CONDUCTOR, f"🔍 My final review of the whole change against the specs {word}.",
                         "review", **meta)]
    if name == "land-needs-owner":
        reasons = [public_text(root, str(r), 200) for r in event.get("reasons") or []]
        first = reasons[0] if reasons else "it could not be verified"
        detail = "The final merge needs you:\n" + "\n".join(f"• {r}" for r in reasons[:6])
        return [_status(run_key, CONDUCTOR, f"🛑 Merge into {state['base_branch']} needs you: {first}", limit,
                        mention=True, **meta),
                _message(run_key, CONDUCTOR, detail + f"\nReply in your own words, or `approve land {run}`.", **meta)]
    if name == "drive":
        return [_message(run_key, CONDUCTOR, f"The team is starting: {event.get('epics')} epic(s), up to "
                         f"{event.get('max_parallel')} at a time. Each developer opens a thread for their epic; "
                         "I decide what happens when an attempt fails and answer the developers' questions.", **meta)]
    if name == "halt":
        return [_message(run_key, CONDUCTOR, f"No new epics start: {reason}.", mention=True, **meta)]
    if name == "resumed":
        return [_message(run_key, CONDUCTOR, "The stop was withdrawn; epics start again.", **meta)]
    if name == "drive-finished":
        return [_message(run_key, CONDUCTOR, report_text(root, state), "report", True, **meta)]
    if name == "landed":
        return [_message(run_key, CONDUCTOR, f"Landed on `{state['base_branch']}` at `{str(event.get('commit'))[:12]}`.",
                         **meta)]
    if not epic:
        return []
    label = f"{epic_id} ({epic['title']})"
    if name == "start":
        attempt = event.get("attempt") or 1
        if event.get("after_quota"):
            return [_status(epic_key, dev, f"▶️ {epic_id} resuming after the agent's usage limit reset", limit, **meta)]
        if event.get("resumed"):
            return [_status(epic_key, dev, f"▶️ {epic_id} resuming with the product owner's answer", limit, **meta)]
        if attempt == 1:
            return [_status(epic_key, dev, f"🛠️ {epic_id} started: {epic['title']}", limit, **meta),
                    _message(epic_key, dev, intro_text(epic, state), **meta)]
        return [_status(epic_key, dev, f"🔁 {epic_id} attempt {attempt} started", limit, **meta),
                _message(epic_key, dev, f"Starting attempt {attempt}. I read this thread first, so I know what "
                         "went wrong last time.", **meta)]
    if name == "quota-wait":
        return [_status(epic_key, dev, f"⏸️ {epic_id} paused: agent usage limit, resumes about "
                        f"{event.get('until_hm', 'later')}", limit, **meta)]
    if name == "passed":
        return [_message(epic_key, dev, f"✅ The gate and the independent review passed after "
                         f"{event.get('iterations')} iteration(s). Handing it over to be merged.", **meta)]
    if name == "merged":
        summary = event.get("summary")
        if isinstance(summary, list) and summary:
            # The developer's last word: at most 5 short lines, the detail in a linked report.
            text = "\n".join(public_text(root, str(line), 200) for line in summary[:5])
            done = {**_message(epic_key, dev, text, "report", **meta), "status": True}
        else:
            done = _status(epic_key, dev, f"🎉 {epic_id} merged: {epic['title']}", limit, **meta)
        out = [done]
        report = ensure_state_dir(root) / "reports" / run / f"{epic_id}.md"
        if report.is_file():
            try:
                staged = tools.stage_file(root, root, report.relative_to(root).as_posix())
                out.append(_message(epic_key, dev, f"📎 {epic_id} report", "file", **meta, file=staged,
                                    name=f"{epic_id}-report.md"))
            except tools.ToolError:
                pass  # the summary already names the report's path
        return [*out, _message(run_key, CONDUCTOR, f"🟢 {label} merged.", **meta)]
    if name == "attempt-failed":
        if event.get("kind") == "quota":
            return []  # the quota-wait line follows: nothing failed that a person must look at
        step = f" at {event.get('step')}" if event.get("step") else ""
        return [_status(epic_key, dev, f"⚠️ {epic_id} attempt {event.get('attempt')} failed{step}: "
                        f"{KIND_LINES.get(event.get('kind'), 'error')}; the conductor decides", limit, **meta),
                _message(epic_key, dev, failure_text(root, event), **meta),
                _message(run_key, CONDUCTOR, f"⚠️ {label}: attempt {event.get('attempt')} failed "
                         f"({KIND_LINES.get(event.get('kind'), 'error')}). I'm deciding what to do; "
                         "the epics that build on it wait.", **meta)]
    if name == "retry":
        who = "Automatic decision" if event.get("by") == "policy" else "Decision"
        return [_message(epic_key, CONDUCTOR, f"🔁 {who}: try again (attempt {event.get('attempt')}). {note}".rstrip(),
                         **meta)]
    if name in ("failed", "escalated", "blocked"):
        if name == "blocked":
            # Only the dependencies that ended badly, not ones still on their way.
            deps = ", ".join(d for d in epic["depends_on"]
                             if state["epics"].get(d, {}).get("status") in ("failed", "escalated", "blocked"))
            text = (f"⚫ Not started: this epic builds on {deps or 'a dependency'}, which did not merge. "
                    f"When {deps or 'it'} is fixed and reset (`reset <EPIC>`), this epic is reset with it and starts.")
            return [_status(epic_key, CONDUCTOR, f"⚫ {epic_id} blocked: {deps or 'a dependency'} did not merge",
                            limit, **meta),
                    _message(epic_key, CONDUCTOR, text, **meta),
                    _message(run_key, CONDUCTOR, f"⚫ {label} waits on {deps or 'a dependency'}, which did not merge.",
                             **meta)]
        head = "🛑 Stopped: I'm giving up on this epic" if name == "failed" else "🙋 This epic needs you"
        why = note or reason
        text = f"{head}. {why}" + (f"\nLast failure: {reason}" if note and reason else "")
        if event.get("by") == "policy":
            text += "\n_(Decided by the fixed policy: no conductor session was open.)_"
        line = (f"🛑 {epic_id} stopped: {why}" if name == "failed" else f"🙋 {epic_id} needs you: {why}")
        return [_status(epic_key, CONDUCTOR, line, limit, mention=True, **meta),
                _message(epic_key, CONDUCTOR, text, **meta),
                _message(run_key, CONDUCTOR, f"{'🛑' if name == 'failed' else '🙋'} {label} "
                         f"{'failed' if name == 'failed' else 'needs you'}: {why[:200]}", **meta)]
    if name == "question":
        return [_message(run_key, CONDUCTOR, f"{epic_id} waits for a product decision; see its thread.", **meta)]
    if name == "answered":
        return [_message(epic_key, CONDUCTOR, "Answered by the product owner: the developer resumes.", **meta)]
    return []


KIND_LINES = {
    "quota": "the agent hit its usage limit",
    "infra": "the agent stopped without a result", "permissions": "the agent was not allowed to write files",
    "timeout": "it ran out of time", "paused": "the workflow paused", "gate-failed": "the gate failed it",
    "gate-escalated": "the gate handed it to a human",
}


def intro_text(epic: dict[str, Any], state: dict[str, Any]) -> str:
    """The developer's first message in its epic's thread: what it will build."""
    paragraphs = [p.strip() for p in str(epic.get("brief", "")).split("\n\n") if p.strip()]
    goal = " ".join(paragraphs[1].split()) if len(paragraphs) > 1 else ""
    if len(goal) > 400:
        goal = goal[:399].rstrip() + "…"
    lines = [f"👋 I'm the developer for **{epic['id']} · {epic['title']}**."]
    if goal:
        lines += ["", goal]
    deps = epic.get("depends_on") or []
    lines += ["", f"Builds on: {', '.join(deps)} (merged)." if deps else "Builds on: nothing, I start from the base branch."]
    provides = "; ".join(epic.get("provides") or [])
    if provides:
        lines.append(f"Provides to the team: {provides[:300]}")
    lines += ["", "Starting with the spec. I'll ask the conductor when a guess would be costly, and report here."]
    return "\n".join(lines)


def failure_text(root: Path, event: dict[str, Any]) -> str:
    step = event.get("step")
    lines = [f"⚠️ Attempt {event.get('attempt')} failed" + (f" at step `{step}`" if step else "") + "."]
    lines.append(f"Reason: {public_text(root, event.get('reason', ''), 300)}")
    detail = public_block(root, event.get("detail", ""), 1500)
    if detail:
        lines += ["", "What I reported:", detail]
    if event.get("kind") == "permissions":
        lines += ["", "I was not allowed to write files or run commands, so trying again the same way will not help."]
    lines += ["", "Waiting for the conductor's decision."]
    return "\n".join(lines)


def plan_text(config: dict[str, Any], state: dict[str, Any], root: Path | None = None) -> str:
    run = driver.run_id(state)
    epics = [state["epics"][i] for i in state["order"]]
    title = driver.run_title(root, state) if root is not None else state.get("title") or ""
    lines = [f"**{run}**" + (f" · {title}" if title else ""),
             f"I'm the conductor. Here is the plan: {len(epics)} epic(s) "
             f"on `{state['base_branch']}`, each built by its own developer.", ""]
    for epic in epics[:30]:
        deps = ", ".join(epic["depends_on"]) or "nothing"
        provides = "; ".join(epic.get("provides", []))[:160]
        lines.append(f"• **{epic['id']}** {epic['title']} (after {deps})" + (f": provides {provides}" if provides else ""))
    if len(epics) > 30:
        lines.append(f"• … and {len(epics) - 30} more")
    worst = driver.worst_case_calls(config) * len(epics)
    lines += [
        "",
        f"Worst case ≈ {worst} agent calls (budget {config['run']['max_agent_calls']}), up to "
        f"{config['run']['max_parallel']} in parallel. Full plan and team handbook: `.specify/autopilot/dag.md`.",
        "",
        f"Reply `approve plan {run}` to start the team, or `reject plan {run} <why>`.",
    ]
    return "\n".join(lines)


def conductor_live(root: Path) -> bool:
    from .conductor import is_live

    return is_live(root)


def _land_approval(root: Path) -> str:
    try:
        return str(driver.load_config(root)["run"].get("land_approval", "owner"))
    except Exception:  # noqa: BLE001 - the report must render whatever the config says
        return "owner"


def report_text(root: Path, state: dict[str, Any]) -> str:
    run = driver.run_id(state)
    summary = driver.status_summary(state)
    counts = ", ".join(f"{n} {s}" for s, n in sorted(summary["counts"].items()))
    lines = [f"**{driver.run_title(root, state)}**: the run ({run}) finished: {counts}."
             + (f" Halted: {summary['halted']}." if summary["halted"] else "")]
    stuck = [e for e in summary["epics"] if e["status"] in ("failed", "escalated", "blocked")]
    for epic in stuck:
        lines.append(f"• {epic['id']} {epic['status']}: {public_text(root, epic['reason'], 200)}")
    if summary["counts"].get("merged"):
        lines += ["", f"Merged work is on `{state['integration_branch']}`. Report: `.specify/autopilot/report.md`."]
        if _land_approval(root) == "verified":
            lines.append(f"I merge it into `{state['base_branch']}` myself once my final review passes and nothing "
                         f"needs you; otherwise I ask you. To stop it, reply `reject land {run} <why>`.")
        else:
            lines.append(f"Reply `approve land {run}` to merge it into `{state['base_branch']}`, "
                         f"or `reject land {run} <why>`.")
    else:
        lines.append("Nothing merged, so there is nothing to land.")
    return "\n".join(lines)


# ── process control ──────────────────────────────────────────────────────────


def serve(root: Path, config: dict[str, Any], connector: Connector | None = None, once: bool = False,
          sleep=time.sleep) -> tuple[int, dict[str, Any]]:
    """Run the bridge until stopped, or the run is over and everything is delivered."""
    lock = chat.bridge_lock(root)
    try:
        lock.acquire()
    except LockHeld as exc:
        return 0, {"started": False, "already_running": True, **exc.owner}
    try:
        stop_path(root).unlink(missing_ok=True)
        injected = connector is not None  # tests: an in-memory app, never a real socket
        try:
            connector = connector or _connect(root, config, sleep)
        except ConnectorError as exc:
            _write_start_health(root, config, exc)
            return 1, {"ok": False, "error": str(exc)}
        roles: dict[str, Connector] = {}
        role_error = ""
        try:
            roles = make_role_connectors(config)
        except ConnectorError as exc:
            role_error = f"role apps: {exc}"  # the Conductor's app carries on alone, under the roles' names
        bridge = Bridge(root, config, connector, roles=roles)
        if role_error:
            bridge.soft_errors.append(role_error)
        bridge.socket = None if injected else _socket_mode(config, bridge)
        result: dict[str, Any] = {}
        refetched = False
        last_poll = 0.0
        while True:
            try:
                if bridge.socket is not None:
                    # Pushed: the owner's messages arrive within a second. Poll Slack only to catch up
                    # after a (re)connect, every 10 minutes as a safety net, or while the socket is down.
                    for event in bridge.socket.poll(SOCKET_TICK_SECONDS):
                        bridge.on_event(event)
                    connected = bridge.socket.ws is not None
                    catch_up = not connected or not bridge.socket.caught_up or time.time() - last_poll > 600
                    result = bridge.tick(listen=catch_up)
                    if catch_up and result.get("listened"):
                        last_poll = time.time()
                        bridge.socket.caught_up = connected  # only a poll that really ran catches up
                else:
                    result = bridge.tick()
                refetched = False  # the (possibly re-read) token works
            except ConnectorError as exc:
                provider = config["chat"]["provider"]
                if not (exc.auth and uses_openbao(provider, config["chat"])) or refetched:
                    return 1, {"ok": False, "error": str(exc)}
                # The chat app rejected the token: it may have been rotated in OpenBao. Read it
                # again, once per rejection; a rejection right after a re-read stops the bridge.
                refetched = True
                try:
                    bridge.connector = _connect(root, config, sleep)
                except ConnectorError as again:
                    bridge.last_error = str(again)
                    bridge.write_health()
                    return 1, {"ok": False, "error": str(again)}
                continue
            if once or stop_path(root).exists():
                break
            stage = driver.run_status(root)["stage"]
            if stage in FINAL_STAGES and result.get("pending", 0) == 0 and driver.drive_owner(root) is None:
                break
            if bridge.socket is not None and bridge.socket.ws is not None:
                continue  # the socket wait above paced this loop
            for _ in range(max(1, int(config["chat"]["poll_seconds"]))):
                if stop_path(root).exists():
                    break
                sleep(1)
        if bridge.socket is not None:
            bridge.socket.close()
        stop_path(root).unlink(missing_ok=True)
        return 0, {"ok": True, **result}
    finally:
        lock.release()


SOCKET_TICK_SECONDS = 5  # with Socket Mode, the journal is delivered this often


def _socket_mode(config: dict[str, Any], bridge: "Bridge") -> Any:
    """Socket Mode for the Conductor's app, when the transport allows it and an app-level token exists."""
    chat_cfg = config["chat"]
    if chat_cfg["provider"] != "slack" or chat_cfg.get("transport", "auto") == "poll":
        return None
    from .connector import app_token, urllib_http
    from .socketmode import SocketMode

    try:
        token = app_token(chat_cfg)
    except ConnectorError as exc:
        bridge.soft_errors.append(f"socket mode: {exc}")
        return None
    if not token:
        if chat_cfg.get("transport") == "socket":
            bridge.soft_errors.append("socket mode: no app-level token (SLACK_APP_TOKEN or slack-app-token)")
        return None
    return SocketMode(token, urllib_http)


def _connect(root: Path, config: dict[str, Any], sleep=time.sleep) -> Connector:
    """A connector with a fresh token. A transient failure (OpenBao sealed or unreachable,
    a network error) is waited out with backoff instead of ending the bridge; a stop
    request or a finished run ends the wait."""
    delay = 5
    while True:
        try:
            return make_connector(config)
        except ConnectorError as exc:
            if not exc.retryable:
                raise
            _write_start_health(root, config, exc)
            for _ in range(delay):
                if stop_path(root).exists() or driver.run_status(root)["stage"] in FINAL_STAGES:
                    raise
                sleep(1)
            delay = min(delay * 2, 300)


def _write_start_health(root: Path, config: dict[str, Any], exc: ConnectorError) -> None:
    provider = config["chat"]["provider"]
    write_json(chat.chat_dir(root) / "health.json", {
        "provider": provider, "ok": False, "last_error": str(exc), "retrying": exc.retryable,
        "token_source": token_source(provider, config["chat"]), "checked_at": now_iso()})


def ensure_running(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Start the bridge in the background when a chat app is configured and it is not running."""
    if config["chat"]["provider"] == "none":
        return {"chat": "off"}
    owner = chat.bridge_lock(root).owner()
    if owner is not None:
        return {"chat": config["chat"]["provider"], "bridge_running": True, "pid": owner.get("pid")}
    import subprocess

    out_path = chat.chat_dir(root) / "bridge.out"
    kwargs: dict[str, Any] = {"cwd": str(root), "stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    with out_path.open("ab") as out:
        process = subprocess.Popen([sys.executable, str(CLI), "chat", "bridge"], stdout=out, **kwargs)
    return {"chat": config["chat"]["provider"], "bridge_running": True, "pid": process.pid, "started": True}


def stop(root: Path) -> dict[str, Any]:
    owner = chat.bridge_lock(root).owner()
    if owner is None:
        return {"stopped": False, "running": False}
    stop_path(root).write_text("stop\n", encoding="utf-8")
    return {"stopped": True, "pid": owner.get("pid")}


def confirm_replay(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Allow a provider with no delivery state to post the whole journal (marked as replayed)."""
    provider = config["chat"]["provider"]
    if provider == "none":
        return {"ok": False, "error": "chat.provider is none"}
    path = state_path(root, provider)
    existing = read_json_lenient(path)
    if isinstance(existing, dict) and existing.get("threads"):
        return {"ok": True, "replay": False, "reason": "this provider already has delivery state; nothing to replay"}
    write_json(path, {"provider": provider, "log_offset": _log_size(root), "threads": {}, "top_cursor": None,
                      "connected_at": now_iso(), "replay_confirmed": True})
    threads = chat.thread_keys(root)
    return {"ok": True, "replay": True, "threads": len(threads),
            "messages": sum(len(chat.load_thread(root, k)) for k in threads)}


def _log_size(root: Path) -> int:
    path = ensure_state_dir(root) / "log.jsonl"
    return path.stat().st_size if path.is_file() else 0


def check(root: Path, config: dict[str, Any], connector: Connector | None = None, hello: bool = False) -> tuple[int, dict[str, Any]]:
    """Verify credentials, permissions and the owner ID; optionally post a hello message."""
    provider = config["chat"]["provider"]
    if provider == "none":
        return 1, {"ok": False, "error": "chat.provider is none: set slack or discord first"}
    problems = []
    if not str(config["chat"][provider].get("owner_id", "")).strip():
        problems.append(f"chat.{provider}.owner_id is empty: the bridge would ignore every reply")
    try:
        connector = connector or make_connector(config)
        report = connector.check()
    except ConnectorError as exc:
        return 1, {"ok": False, "provider": provider, "problems": problems + [str(exc)],
                   "token_source": token_source(provider, config["chat"])}
    problems += report.pop("problems", [])
    report["token_source"] = token_source(provider, config["chat"])
    if provider == "slack":
        report["roles"] = {}
        try:
            for role, app in make_role_connectors(config).items():
                identity = app.check()
                problems += [f"{role} app: {p}" for p in identity.get("problems", [])]
                report["roles"][role] = {"bot_user": identity.get("bot_user"),
                                         "token_source": role_token_source(role, config["chat"])}
        except ConnectorError as exc:
            problems.append(f"role apps: {exc}")
        for role in ("reviewer", "developer"):
            report["roles"].setdefault(role, {"own_app": False, "note": "posts through the Conductor's app"})
        from .connector import app_token

        transport = config["chat"].get("transport", "auto")
        try:
            has_app_token = bool(app_token(config["chat"])) if transport != "poll" else False
        except ConnectorError as exc:
            problems.append(f"socket mode: {exc}")
            has_app_token = False
        report["transport"] = ("socket mode (app-level token found)" if has_app_token
                               else f"polling every {config['chat']['poll_seconds']} s")
        if transport == "socket" and not has_app_token:
            problems.append("chat.transport is socket but there is no app-level token "
                            "($SLACK_APP_TOKEN, ~/.config/specify/autopilot/slack-app-token or OpenBao)")
    if getattr(connector, "token_warning", ""):
        report["token_warning"] = connector.token_warning  # type: ignore[attr-defined]
    if hello and not problems:
        try:
            ref = connector.open_thread("Autopilot connected", "", ["run"], Out(
                author=display_name(CONDUCTOR), text="The spec-kit autopilot can post here. Threads for runs and epics will appear "
                "in this place; only the product owner's replies count.", mention_owner=True))
            report["hello"] = ref
        except ConnectorError as exc:
            problems.append(f"posting failed: {exc}")
    return (1 if problems else 0), {"ok": not problems, "provider": provider, "problems": problems, **report}
