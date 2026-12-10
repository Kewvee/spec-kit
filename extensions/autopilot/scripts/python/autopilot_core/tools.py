"""Channel tools for agents: reply, post, react, upload, inbox, ping (design/team-chat-v2.md §8).

None of them touches the network. Each one appends to the team journal, and the
bridge, the only process holding a chat token, delivers it. An agent never
sees a token or a chat ID.

**Who speaks** is not an argument: it comes from the environment the drive set
for the pipe (``AUTOPILOT_EPIC`` → ``dev-<EPIC>``). Without it, the caller is
the conductor's session in the main checkout. A developer therefore cannot post
as the conductor or as another epic, and may only touch its own epic's thread
and the run thread.

**Uploads** are the one way data could leave the machine, so they are guarded:
the file must be inside this checkout, not git-ignored (except the autopilot's
own reports), not on the secret deny-list, at most 1 MiB, and an image or UTF-8
text. Text is uploaded as a masked copy staged in ``.specify/autopilot/chat/outbox/``.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import chat, progress
from .util import ensure_state_dir, mask_secrets, read_json_lenient, write_json

EMOJI = {"✅": "white_check_mark", "👀": "eyes", "⚠️": "warning", "🛑": "octagonal_sign", "👍": "+1", "❓": "question"}
EMOJI_NAMES = {**{name: name for name in EMOJI.values()}, **EMOJI}
MAX_UPLOAD = 1024 * 1024
IMAGE_SUFFIXES = {".png": b"\x89PNG", ".jpg": b"\xff\xd8", ".jpeg": b"\xff\xd8", ".gif": b"GIF8"}
DENY = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_*", "*token*", "*secret*", "*credential*",
        "*.kdbx", ".netrc", ".npmrc", ".pypirc")
DENY_PARTS = (".git", ".ssh", ".gnupg")
ALLOWED_IGNORED = (".specify/autopilot/reports/",)
POSTS_PER_HOUR = 30


class ToolError(ValueError):
    pass


# ── who is speaking, and where ───────────────────────────────────────────────


def caller(project_root: Path) -> dict[str, Any]:
    """The role this process speaks as, from the drive's environment."""
    epic = os.environ.get("AUTOPILOT_EPIC", "").strip()
    if epic:
        return {"role": f"dev-{epic}", "epic": epic, "run": os.environ.get("AUTOPILOT_RUN", "").strip()}
    return {"role": "conductor", "epic": "", "run": ""}


def _state(root: Path) -> dict[str, Any] | None:
    data = read_json_lenient(ensure_state_dir(root) / "state.json")
    return data if isinstance(data, dict) else None


def _run_id(root: Path, who: dict[str, Any]) -> str:
    if who["run"]:
        return who["run"]
    state = _state(root)
    if not state:
        return ""
    from .driver import run_id

    return run_id(state)


def _home_thread(project_root: Path, root: Path, who: dict[str, Any], epic: str = "") -> str:
    """The caller's own thread: its epic's (developers), or the run's or a named epic's (conductor)."""
    run = _run_id(root, who)
    if who["epic"]:
        if epic and epic != who["epic"]:
            raise ToolError(f"you work on {who['epic']}; you can only post in its thread")
        if run:
            return chat.epic_thread(run, who["epic"])
        return _standalone_thread(project_root)
    if not run:
        return _standalone_thread(project_root)
    if epic:
        state = _state(root) or {}
        if epic not in state.get("epics", {}):
            raise ToolError(f"unknown epic {epic}")
        return chat.epic_thread(run, epic)
    return chat.run_thread(run)


def _standalone_thread(project_root: Path) -> str:
    from . import spec as spec_mod

    try:
        return spec_mod.resolve_feature_dir(project_root).name
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"no run and no feature to post to: {exc}") from exc


def _allowed_threads(root: Path, who: dict[str, Any]) -> set[str] | None:
    """The threads this caller may reply or react in; None means every thread (the conductor)."""
    if not who["epic"]:
        return None
    run = _run_id(root, who)
    return {chat.epic_thread(run, who["epic"]), chat.run_thread(run)} if run else set()


def find_message(root: Path, message_id: str) -> tuple[str, dict[str, Any]]:
    for key in chat.thread_keys(root):
        for message in chat.load_thread(root, key):
            if message.get("id") == message_id:
                return key, message
    raise ToolError(f"no message {message_id} in the team journal")


def _rate_guard(root: Path, role: str, now: float) -> None:
    path = chat.chat_dir(root) / "tool-posts.json"
    data = read_json_lenient(path, {}) or {}
    recent = [t for t in data.get(role, []) if now - float(t) < 3600]
    if len(recent) >= POSTS_PER_HOUR:
        raise ToolError(f"{role} already posted {POSTS_PER_HOUR} messages this hour; "
                        "put the rest in one message, or wait")
    data[role] = [*recent, now]
    write_json(path, data)


# ── the tools ────────────────────────────────────────────────────────────────


def post(project_root: Path, config: dict[str, Any], text: str, epic: str = "", status: bool = False,
         now: float | None = None) -> dict[str, Any]:
    root = chat.main_root(project_root)
    who = caller(project_root)
    body = " ".join(text.split()) if status else text.strip()
    if not body:
        raise ToolError("the message is empty")
    thread = _home_thread(project_root, root, who, epic)
    now = time.time() if now is None else now
    if status:
        posted = progress.say(root, thread, who["role"], body, epic=who["epic"] or epic or "run",
                              source="developer", limit=progress.limit_of(config), now=now)
        return {"ok": True, "thread": thread, "posted": posted,
                "note": "posted" if posted else "held: at most one line a minute; it goes out when the minute is up"}
    _rate_guard(root, who["role"], now)
    record = chat.post(root, thread, who["role"], mask_secrets(body[:3000]), kind="note",
                       meta={"epic": who["epic"] or epic, "source": "tool"})
    return {"ok": True, "thread": thread, "id": record["id"]}


def reply(project_root: Path, config: dict[str, Any], message_id: str, text: str,
          now: float | None = None) -> dict[str, Any]:
    root = chat.main_root(project_root)
    who = caller(project_root)
    key, target = find_message(root, message_id)
    allowed = _allowed_threads(root, who)
    if allowed is not None and key not in allowed:
        raise ToolError("you can only reply in your epic's thread or the run thread")
    if not text.strip():
        raise ToolError("the reply is empty")
    _rate_guard(root, who["role"], time.time() if now is None else now)
    record = chat.post(root, key, who["role"], mask_secrets(text.strip()[:3000]), kind="reply",
                       meta={"reply_to": message_id, "epic": who["epic"], "source": "tool"})
    return {"ok": True, "thread": key, "id": record["id"], "reply_to": target["id"]}


def react(project_root: Path, config: dict[str, Any], message_id: str, emoji: str) -> dict[str, Any]:
    root = chat.main_root(project_root)
    who = caller(project_root)
    name = EMOJI_NAMES.get(emoji.strip())
    if not name:
        raise ToolError("allowed reactions: " + " ".join(EMOJI))
    key, target = find_message(root, message_id)
    allowed = _allowed_threads(root, who)
    if allowed is not None and key not in allowed:
        raise ToolError("you can only react in your epic's thread or the run thread")
    if not target.get("origin"):
        raise ToolError("only the product owner's messages can get a reaction")
    record = _react(root, key, who["role"], message_id, name)
    return {"ok": True, "thread": key, "id": record["id"] if record else None}


def _react(root: Path, key: str, role: str, target_id: str, name: str) -> dict[str, Any] | None:
    for message in chat.load_thread(root, key):
        meta = message.get("meta", {})
        if message.get("kind") == "react" and meta.get("target") == target_id and meta.get("emoji") == name:
            return None  # already reacted
    return chat.post(root, key, role, f"({name})", kind="react", meta={"target": target_id, "emoji": name})


def upload(project_root: Path, config: dict[str, Any], path: str, epic: str = "", title: str = "",
           now: float | None = None) -> dict[str, Any]:
    root = chat.main_root(project_root)
    who = caller(project_root)
    thread = _home_thread(project_root, root, who, epic)
    staged = stage_file(project_root, root, path)
    _rate_guard(root, who["role"], time.time() if now is None else now)
    label = " ".join((title or Path(path).name).split())[:120]
    record = chat.post(root, thread, who["role"], f"📎 {label}", kind="file",
                       meta={"file": staged, "name": Path(path).name, "epic": who["epic"] or epic, "source": "tool"})
    return {"ok": True, "thread": thread, "id": record["id"], "staged": staged}


def _ignored(repo: Path, relative: str) -> bool:
    try:
        result = subprocess.run(["git", "check-ignore", "-q", "--", relative], cwd=repo, capture_output=True,
                                timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: treat as private
    return result.returncode == 0


def guard_problem(base: Path, path: str) -> tuple[str, Path | None]:
    """Why ``path`` (inside ``base``) may not leave the machine, or "" with its resolved path."""
    raw = Path(path)
    candidate = raw if raw.is_absolute() else base / raw
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return f"{path} does not exist", None
    base_resolved = base.resolve()
    if base_resolved != resolved and base_resolved not in resolved.parents:
        return f"{path} is outside this checkout", None
    if not resolved.is_file():
        return f"{path} is not a file", None
    relative = resolved.relative_to(base_resolved).as_posix()
    parts = relative.split("/")
    if any(part in DENY_PARTS for part in parts) or relative.startswith(".specify/autopilot/chat/"):
        return f"{path} is private (repository or chat internals)", None
    name = parts[-1].lower()
    if any(fnmatch.fnmatch(name, pattern) for pattern in DENY):
        return f"{path} looks like it holds a secret; it never leaves the machine", None
    if not relative.startswith(ALLOWED_IGNORED) and _ignored(base_resolved, relative):
        return f"{path} is git-ignored, so it is private to this machine", None
    if resolved.stat().st_size > MAX_UPLOAD:
        return f"{path} is larger than 1 MiB; attach a summary instead", None
    return "", resolved


def stage_file(project_root: Path, root: Path, path: str) -> str:
    """Check a file and copy it (text masked) into the outbox. Returns the staged path, relative to ``root``."""
    problem, resolved = guard_problem(project_root, path)
    if problem and project_root.resolve() != root.resolve():
        problem2, resolved2 = guard_problem(root, path)  # the conductor's reports live in the main checkout
        if not problem2:
            problem, resolved = "", resolved2
    if problem or resolved is None:
        raise ToolError(problem)
    data = resolved.read_bytes()
    suffix = resolved.suffix.lower()
    outbox = chat.chat_dir(root) / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    target = outbox / f"{time.time_ns():x}-{resolved.name}"
    if suffix in IMAGE_SUFFIXES:
        if not data.startswith(IMAGE_SUFFIXES[suffix]):
            raise ToolError(f"{path} is not really a {suffix[1:]} image")
        shutil.copyfile(resolved, target)
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(f"{path} is neither text nor a png/jpg/gif image") from exc
        target.write_text(mask_secrets(text), encoding="utf-8")
    return target.relative_to(root).as_posix()


# ── reading: inbox and receipts ──────────────────────────────────────────────


def _inbox_threads(root: Path, who: dict[str, Any]) -> list[str]:
    allowed = _allowed_threads(root, who)
    if allowed is not None:
        return sorted(allowed)
    return chat.thread_keys(root)


def mark_read(root: Path, role: str, keys: list[str]) -> list[dict[str, Any]]:
    """Owner messages in ``keys`` that ``role`` has not read yet; marks them read (a ✅ in the chat)."""
    path = chat.chat_dir(root) / "inbox" / f"{chat._safe_name(role)}.json"
    seen = read_json_lenient(path, {}) or {}
    fresh: list[dict[str, Any]] = []
    for key in keys:
        messages = chat.load_thread(root, key)
        start = int(seen.get(key, 0))
        for message in messages[start:]:
            if message.get("author") == "owner" and message.get("kind") in ("note", "answer") \
                    and chat.addressed(message, role):
                fresh.append({"id": message["id"], "at": message.get("at"), "thread": key, "text": message["text"]})
                if message.get("origin"):
                    _react(root, key, role, message["id"], "white_check_mark")
        seen[key] = len(messages)  # a message appended meanwhile is read next time, never skipped
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, seen)
    return fresh


def inbox(project_root: Path, config: dict[str, Any]) -> dict[str, Any]:
    root = chat.main_root(project_root)
    who = caller(project_root)
    messages = mark_read(root, who["role"], _inbox_threads(root, who))
    return {"ok": True, "role": who["role"], "messages": messages,
            "note": "The product owner's notes bind like team decisions." if messages else "nothing new"}


def ping(project_root: Path, config: dict[str, Any]) -> dict[str, Any]:
    root = chat.main_root(project_root)
    health = chat.health(root, config)
    keep = ("provider", "bridge_running", "ok", "last_ok_at", "pending", "transport")
    return {"ok": True, "pong": True, **{k: health[k] for k in keep if k in health}}


def unread_owner_notes(root: Path, role: str, key: str, older_than: float, now: float) -> list[dict[str, Any]]:
    """Owner notes in ``key`` that ``role`` has not read for ``older_than`` seconds (for the conductor's nudge)."""
    path = chat.chat_dir(root) / "inbox" / f"{chat._safe_name(role)}.json"
    seen = read_json_lenient(path, {}) or {}
    from datetime import datetime

    late = []
    for message in chat.load_thread(root, key)[int(seen.get(key, 0)):]:
        if message.get("author") != "owner" or message.get("kind") != "note" or not chat.addressed(message, role):
            continue
        try:
            at = datetime.fromisoformat(str(message.get("at"))).timestamp()
        except ValueError:
            continue
        if now - at >= older_than:
            late.append(message)
    return late

