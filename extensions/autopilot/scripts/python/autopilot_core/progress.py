"""Progress lines: a running epic keeps the product owner posted, one short line at a time.

Three sources feed the epic's thread (design/team-chat-v2.md §10):

1. **Engine hooks** at every pipe step and loop (``autopilot.py progress --step``,
   the gate, the review decision).
2. **The developer itself** (``autopilot.py chat post --status``), after a task.
3. **The silence watchdog** in the drive: when an epic has had no status line for
   ``chat.progress_silence_minutes``, it posts one built from facts (the step,
   tasks ticked, files changed). It also reports an epic that looks stuck.

Every line is one line of at most ``chat.status_max_chars`` characters, masked,
and marked ``status`` in the journal so the bridge also sends it to the channel.
The engine's step and loop lines always go out (every step and loop has its line).
The developer's own lines go out at most one a minute: a quicker one is held, and
the latest held line is posted when the minute is up or the epic ends.

State per epic lives in the conductor's checkout:
``.specify/autopilot/progress/<EPIC>.json``.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from . import chat
from .util import ensure_state_dir, mask_secrets, read_json_lenient, write_json

FOLD_SECONDS = 60
DEFAULT_LIMIT = 140
STEP_LINES = {
    "specify": "📝 {epic} writing the spec",
    "plan": "📐 {epic} planning the design",
    "tasks": "🗂️ {epic} breaking the plan into tasks",
    "implement": "🔨 {epic} implement loop {loop}: {tasks}",
    "converge": "🧭 {epic} converge loop {loop}: checking the code against the spec",
    "review": "🔍 {epic} review loop {loop}: independent review started",
}
STEP_NAMES = tuple(STEP_LINES)
TASK_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]", re.MULTILINE)


def line(text: str, limit: int = DEFAULT_LIMIT) -> str:
    """One line, at most ``limit`` characters, cut at a word boundary with "…"."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:·-") + "…"


def limit_of(config: dict[str, Any] | None) -> int:
    try:
        return int((config or {}).get("chat", {}).get("status_max_chars", DEFAULT_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def _path(root: Path, epic: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in epic) or "epic"
    return ensure_state_dir(root) / "progress" / f"{safe}.json"


def read(root: Path, epic: str) -> dict[str, Any]:
    data = read_json_lenient(_path(root, epic), {})
    return data if isinstance(data, dict) else {}


def _save(root: Path, epic: str, data: dict[str, Any]) -> None:
    path = _path(root, epic)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)


def _post(root: Path, thread: str, author: str, text: str, meta: dict[str, Any], mention: bool) -> None:
    chat.post(root, thread, author, text, kind="status", meta=meta, mention_owner=mention, status=True)


def say(root: Path, thread: str, author: str, text: str, *, epic: str, step: str = "", loop: str = "",
        source: str = "engine", urgent: bool = False, mention: bool = False, limit: int = DEFAULT_LIMIT,
        now: float | None = None) -> bool:
    """Post one status line for ``epic`` (or hold it, inside the one-a-minute window). True when posted.

    Never raises: progress must not fail a gate, a consult or the drive.
    """
    now = time.time() if now is None else now
    try:
        text = mask_secrets(line(text, limit))
        data = read(root, epic)
        if step:
            data["step"] = step
        if loop:
            data["loop"] = loop
        meta = {"epic": epic, "step": step or data.get("step", ""), "loop": loop, "source": source}
        if source == "developer" and not urgent and now - float(data.get("last_dev_at", 0)) < FOLD_SECONDS:
            data["held"] = {"thread": thread, "author": author, "text": text, "meta": meta}
            _save(root, epic, data)
            return False
        _post(root, thread, author, text, meta, mention)
        if source == "developer":
            data.pop("held", None)
            data["last_dev_at"] = now
        data.update(last_at=now, last_text=text, thread=thread, author=author)
        _save(root, epic, data)
        return True
    except OSError:
        return False


def flush(root: Path, now: float | None = None, epic: str | None = None) -> int:
    """Post every held line whose minute is up, or ``epic``'s held line at once (it ended).

    Returns how many were posted.
    """
    now = time.time() if now is None else now
    directory = ensure_state_dir(root) / "progress"
    posted = 0
    if not directory.is_dir():
        return 0
    paths = [_path(root, epic)] if epic else sorted(directory.glob("*.json"))
    for path in paths:
        data = read_json_lenient(path, {})
        held = data.get("held") if isinstance(data, dict) else None
        if not isinstance(held, dict) or (not epic and now - float(data.get("last_dev_at", 0)) < FOLD_SECONDS):
            continue
        try:
            _post(root, held["thread"], held["author"], held["text"], held.get("meta", {}), False)
        except (OSError, KeyError):
            continue
        data.pop("held", None)
        data.update(last_at=now, last_dev_at=now, last_text=held["text"])
        write_json(path, data)
        posted += 1
    return posted


# ── facts about a running epic ───────────────────────────────────────────────


def task_counts(tasks_md: Path) -> tuple[int, int]:
    """(done, total) checkbox tasks in tasks.md; (0, 0) when there is none."""
    try:
        marks = TASK_RE.findall(tasks_md.read_text(encoding="utf-8"))
    except OSError:
        return 0, 0
    return sum(1 for m in marks if m in "xX"), len(marks)


def tasks_phrase(tasks_md: Path) -> str:
    done, total = task_counts(tasks_md)
    return f"{done} of {total} tasks done" if total else "working through the tasks"


def changed_files(worktree: Path) -> list[str]:
    """Files changed in the worktree since its last commit, autopilot state excluded."""
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=worktree,
                             capture_output=True, text=True, timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    files = []
    for raw in out.splitlines():
        name = raw[3:].strip().strip('"')
        if " -> " in name:
            name = name.split(" -> ", 1)[1]
        if name and not name.startswith((".specify/autopilot/", ".specify/workflows/runs/")):
            files.append(name)
    return files


def fingerprint(worktree: Path, feature_dir: str) -> tuple[str, dict[str, Any]]:
    """What the developer has done so far, as a hash (to see change) and as facts (to report)."""
    tasks_md = worktree / feature_dir / "tasks.md"
    done, total = task_counts(tasks_md)
    files = changed_files(worktree)
    stamps = []
    for name in files[:200]:
        try:
            stamps.append(f"{name}:{(worktree / name).stat().st_mtime_ns}")
        except OSError:
            stamps.append(f"{name}:gone")
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=worktree, capture_output=True, text=True,
                              timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = ""
    digest = hashlib.sha256("\n".join([head, f"{done}/{total}", *stamps]).encode()).hexdigest()[:16]
    return digest, {"done": done, "total": total, "files": len(files)}


def _minutes(seconds: float) -> str:
    minutes = max(1, int(seconds // 60))
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def watch(root: Path, state: dict[str, Any], config: dict[str, Any], now: float | None = None) -> list[str]:
    """The drive's silence watchdog and stuck check, for every running epic. Returns what it posted."""
    from .driver import run_id  # the driver imports this module

    now = time.time() if now is None else now
    chat_cfg = config.get("chat", {})
    silence = int(chat_cfg.get("progress_silence_minutes", 15)) * 60
    stuck_after = int(chat_cfg.get("stuck_minutes", 30)) * 60
    limit = limit_of(config)
    posted: list[str] = []
    run = run_id(state)
    for epic in state["epics"].values():
        if epic.get("status") != "running":
            continue
        epic_id = epic["id"]
        thread = chat.epic_thread(run, epic_id)
        author = f"dev-{epic_id}"
        worktree = Path(epic["worktree"])
        if not worktree.is_dir():
            continue
        digest, facts = fingerprint(worktree, epic["feature_dir"])
        data = read(root, epic_id)
        launched = float(epic.get("launched_at") or 0)
        if data.get("fp") != digest or float(data.get("fp_at", 0)) < launched:
            data.update(fp=digest, fp_at=now, stuck_reported=False)
            _save(root, epic_id, data)
        _nudge_unread(root, thread, epic_id, data, now)
        step = str(data.get("step") or "work")
        loop = f" (loop {data['loop']})" if data.get("loop") else ""
        quiet_since = max(float(data.get("last_at", 0)), launched)
        unchanged = now - float(data.get("fp_at", now))
        if unchanged >= stuck_after and not data.get("stuck_reported"):
            text = f"🧱 {epic_id} looks stuck in {step}{loop}: no change for {_minutes(unchanged)}"
            if say(root, thread, author, text, epic=epic_id, source="watchdog", urgent=True, limit=limit, now=now):
                posted.append(text)
            data = read(root, epic_id)
            data["stuck_reported"] = True
            _save(root, epic_id, data)
            from .driver import log  # noqa: PLC0415 - avoids an import cycle

            log(root, "stuck", epic=epic_id, step=step, minutes=int(unchanged // 60))
            continue
        if now - quiet_since >= silence:
            work = (f"{facts['done']} of {facts['total']} tasks" if facts["total"] else "no tasks yet")
            change = f"last change {_minutes(unchanged)} ago" if unchanged >= 60 else "changing files now"
            text = f"⏳ {epic_id} still in {step}{loop}: {work}, {facts['files']} files changed, {change}"
            if say(root, thread, author, text, epic=epic_id, source="watchdog", urgent=True, limit=limit, now=now):
                posted.append(text)
    flush(root, now)
    return posted


def pipe_say(project_root: Path, pipe_state: dict[str, Any], config: dict[str, Any] | None, text: str, *,
             step: str = "", loop: str = "", source: str = "engine", urgent: bool = False,
             mention: bool = False) -> bool:
    """A status line from inside an epic's pipe (its worktree), into its thread in the conductor's journal."""
    epic = str(pipe_state.get("epic_id") or Path(str(pipe_state.get("feature_dir") or "feature")).name)
    return say(chat.main_root(project_root), chat.pipe_thread(pipe_state), chat.developer(pipe_state), text,
               epic=epic, step=step, loop=loop, source=source, urgent=urgent, mention=mention,
               limit=limit_of(config))


def loop_label(pipe_state: dict[str, Any], next_loop: bool = False) -> str:
    """``2/5``: the build loop this step belongs to, out of the pipe's allowance."""
    iteration = int(pipe_state.get("iteration", 0) or 0) + (1 if next_loop else 0)
    ceiling = pipe_state.get("max_iterations")
    return f"{max(iteration, 1)}/{ceiling}" if ceiling else str(max(iteration, 1))


UNREAD_NUDGE_SECONDS = 30 * 60


def _nudge_unread(root: Path, thread: str, epic_id: str, data: dict[str, Any], now: float) -> None:
    """An owner note the developer has not read in 30 minutes: the conductor says when it will."""
    from .tools import unread_owner_notes

    late = unread_owner_notes(root, f"dev-{epic_id}", thread, UNREAD_NUDGE_SECONDS, now)
    nudged = set(data.get("nudged", []))
    fresh = [m for m in late if m["id"] not in nudged]
    if not fresh:
        return
    step = data.get("step") or "its current step"
    chat.post(root, thread, "conductor", f"Developer {epic_id} is mid-task in {step}; it reads your note at its "
              "next step.", kind="reply", meta={"epic": epic_id})
    data["nudged"] = sorted(nudged | {m["id"] for m in fresh})
    _save(root, epic_id, data)


def step_line(step: str, epic: str, loop: str, tasks_md: Path) -> str:
    template = STEP_LINES.get(step, "▶️ {epic} " + step + " started")
    return template.format(epic=epic, loop=loop or "1", tasks=tasks_phrase(tasks_md))


def _pipe(project_root: Path, config: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    """This checkout's pipe state, without creating one (a step may run before check-spec)."""
    import os

    from . import spec as spec_mod
    from .gate import _rel, load_pipe

    feature_dir = spec_mod.resolve_feature_dir(project_root)
    state = load_pipe(project_root, feature_dir) or {
        "epic_id": os.environ.get("AUTOPILOT_EPIC", "").strip() or None,
        "feature_dir": _rel(project_root, feature_dir), "iteration": 0,
        "max_iterations": config.get("pipe", {}).get("max_iterations"),
    }
    return feature_dir, state


def step(project_root: Path, config: dict[str, Any], name: str) -> dict[str, Any]:
    """``autopilot.py progress --step``: a pipe step starts. Never fails the pipe."""
    try:
        feature_dir, state = _pipe(project_root, config)
        loop = loop_label(state, next_loop=name in ("implement", "converge")) if name in (
            "implement", "converge", "review") else ""
        epic = str(state.get("epic_id") or feature_dir.name)
        text = step_line(name, epic, loop, feature_dir / "tasks.md")
        posted = pipe_say(project_root, state, config, text, step=name, loop=loop)
        return {"ok": True, "posted": posted, "line": text}
    except Exception as exc:  # noqa: BLE001 - a status line must never stop the work
        return {"ok": False, "posted": False, "error": str(exc)[:300]}


def post_from_pipe(project_root: Path, config: dict[str, Any], text: str) -> dict[str, Any]:
    """``chat post --status``: the developer's own line, in its epic's thread."""
    if not " ".join(text.split()):
        return {"ok": False, "error": "the line is empty"}
    try:
        _, state = _pipe(project_root, config)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:300]}
    posted = pipe_say(project_root, state, config, text, source="developer")
    return {"ok": True, "posted": posted,
            "note": "posted" if posted else "held: at most one line a minute; it goes out when the minute is up"}
