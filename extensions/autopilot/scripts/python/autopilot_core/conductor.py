"""The conductor: the agent session that planned the run, and its stand-ins.

The conductor is the team's decision maker. While its session is open (it runs
``autopilot.py conductor watch`` in a loop, which keeps ``live.json`` fresh),
the developers' questions and every failed attempt wait for it:

* a developer's question waits up to ``conductor.answer_minutes`` for
  ``autopilot.py conductor answer``; then the headless conductor (the
  ``speckit.autopilot.lead`` command) answers it instead;
* a failed attempt puts the epic in ``triage``. Its dependents wait (they are
  not blocked). The conductor reads the failure and runs
  ``autopilot.py conductor decide EPIC retry|give-up|escalate --note ...``;
  after ``conductor.decide_minutes`` without a decision, or at once when no
  conductor session is open, the fixed policy (:func:`policy`) decides.

Everything here is local state under ``.specify/autopilot/conductor/``. Only
the drive changes ``state.json``: a decision is a file the drive applies.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .util import ensure_state_dir, now_iso, read_json_lenient, safe_id, write_json

LIVE_FILE = "live.json"
# A conductor session counts as open while it refreshed live.json this recently. Every
# conductor command refreshes it; the window covers diagnosing a failure between calls
# (the drive still stops waiting after conductor.decide_minutes). `conductor detach` ends it.
LIVE_SECONDS = 900
ACTIONS = ("retry", "give-up", "escalate")
# What Claude Code's agent says when its permission mode stopped it from writing files or
# running commands. Matched only against the end of its output (PERMISSION_TAIL_LINES), so
# a tool's own "Permission denied (publickey)" or "blocked by rate limiter" is not taken for it.
# Only refusal phrases: never flag names such as --permission-mode, which a usage or argv
# echo carries (the drive itself passes --permission-mode to the agents).
PERMISSION_RE = re.compile(
    r"(?i)(?:needs? (?:your |an? )?approval (?:for|to)|(?:were|was) (?:all )?held for approval"
    r"|approval (?:for|to) (?:every|each) (?:file|write|edit|shell)|not (?:been )?(?:granted|given) permission to"
    r"|permission to (?:write|edit|create|run|use|modify)\b[^\n]*?(?:was|were|has been|have been) denied"
    r"|requested permissions? to [^\n]*?(?:haven't|have not) (?:been )?granted"
    r"|(?:don't|do not|didn't|did not) have permission to (?:write|edit|create|run|modify|make|use)"
    r"|(?:run|running|re-run|rerun)(?: it| me| this)?(?: again)? (?:with|in) `?(?:--permission-mode|acceptEdits)"
    r"|permissions? prompt (?:blocked|was not answered))"
)
PERMISSION_TAIL_LINES = 25
# What an agent CLI says when its usage quota or rate limit stopped it (Claude Code: "usage
# limit reached", "5-hour limit reached ∙ resets 2pm", "You've hit your limit · resets 3am").
# Also matched only against the end of the output.
QUOTA_RE = re.compile(
    r"(?i)(?:usage limit (?:reached|exceeded|hit)|(?:hit|reached) your (?:usage |rate )?limit"
    r"|\b\d+-hour limit reached|weekly limit reached|rate_limit_error|insufficient_quota"
    r"|quota (?:exceeded|exhausted|reached)|limit will reset)"
)
RESET_EPOCH_RE = re.compile(r"limit reached\|(\d{10})\b", re.IGNORECASE)
RESET_CLOCK_RE = re.compile(r"(?i)\bresets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b")
# Failure kinds the drive records (see driver._settle).
KINDS = ("infra", "permissions", "timeout", "paused", "gate-failed", "gate-escalated", "quota")


def conductor_dir(root: Path) -> Path:
    path = ensure_state_dir(root) / "conductor"
    path.mkdir(exist_ok=True)
    return path


# ── presence ─────────────────────────────────────────────────────────────────


def heartbeat(root: Path) -> None:
    write_json(conductor_dir(root) / LIVE_FILE, {"at": now_iso(), "ts": time.time(), "pid": os.getppid()})


def is_live(root: Path, now: float | None = None) -> bool:
    data = read_json_lenient(root / ".specify" / "autopilot" / "conductor" / LIVE_FILE)
    if not isinstance(data, dict) or not isinstance(data.get("ts"), (int, float)):
        return False
    return (now if now is not None else time.time()) - data["ts"] < LIVE_SECONDS


def detach(root: Path) -> dict[str, Any]:
    (conductor_dir(root) / LIVE_FILE).unlink(missing_ok=True)
    return {"live": False}


# ── failures ─────────────────────────────────────────────────────────────────


def classify(error: str, detail: str) -> str:
    """``permissions`` when the agent says its permission mode stopped it, ``quota`` when its
    usage limit did, else ``infra``."""
    tail = "\n".join(detail.strip().splitlines()[-PERMISSION_TAIL_LINES:])
    if PERMISSION_RE.search(f"{error}\n{tail}"):
        return "permissions"
    return "quota" if QUOTA_RE.search(f"{error}\n{tail}") else "infra"


def quota_resume_at(text: str, now: float, default_minutes: int) -> float:
    """When an agent's usage limit resets, from its own message; ``default_minutes`` from now otherwise.

    Understands an epoch ("limit reached|1733824800") and a clock time ("resets 2pm",
    "resets at 14:30", read in this machine's time zone). Never more than 6 hours ahead.
    """
    from datetime import datetime, timedelta

    fallback = now + default_minutes * 60
    found: float | None = None
    epoch = RESET_EPOCH_RE.search(text)
    if epoch:
        found = float(epoch.group(1))
    else:
        clock = None
        for clock in RESET_CLOCK_RE.finditer(text):
            pass  # the last mention is the agent's latest word
        if clock:
            hour, minute, half = int(clock.group(1)), int(clock.group(2) or 0), (clock.group(3) or "").lower()
            if half == "pm" and hour < 12:
                hour += 12
            elif half == "am" and hour == 12:
                hour = 0
            if hour < 24 and minute < 60:
                base = datetime.fromtimestamp(now)
                target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if target.timestamp() <= now:
                    target += timedelta(days=1)
                found = target.timestamp()
    if found is None or found <= now:
        return fallback
    return min(found + 60, now + 6 * 3600)  # a minute's margin past the reset


def policy(kind: str, attempts: int, max_attempts: int, timeouts: int = 0) -> tuple[str, str]:
    """The fixed decision when no conductor session decides: (action, note).

    ``timeouts`` counts this epic's timed-out attempts, this one included.
    """
    if kind == "permissions":
        return "escalate", ("the agent was not allowed to write files or run commands, so another attempt fails "
                            "the same way: set run.agent_permission_mode (for example \"auto\") in "
                            "autopilot-config.yml, then reset the epic")
    if kind == "paused":
        return "escalate", "the workflow paused for input; resume it in the worktree"
    if kind == "timeout":
        # One more try can outlast a slow service; a second timeout means the epic is too big for
        # pipe.timeout_minutes, and each attempt costs hours and a full set of agent calls.
        if timeouts <= 1 and attempts < max_attempts:
            return "retry", f"one retry after a timeout ({attempts} of {max_attempts} attempts used)"
        why = "it timed out again" if timeouts > 1 else f"it timed out with all {max_attempts} attempts used"
        return "escalate", (f"{why}: the epic is probably too big for pipe.timeout_minutes; "
                            "split it, or raise the limit, then reset it")
    if kind in ("gate-failed", "gate-escalated"):
        verdict = "failed" if kind == "gate-failed" else "escalated"
        return ("give-up" if kind == "gate-failed" else "escalate"), f"the gate {verdict} it; no automatic retry"
    if attempts < max_attempts:
        return "retry", f"automatic retry after an infrastructure failure ({attempts} of {max_attempts} attempts used)"
    return "give-up", f"all {max_attempts} attempts failed"


def _triage_path(root: Path, epic_id: str) -> Path:
    path = conductor_dir(root) / "triage"
    path.mkdir(exist_ok=True)
    return path / f"{epic_id}.json"


def _decision_path(root: Path, epic_id: str) -> Path:
    path = conductor_dir(root) / "decisions"
    path.mkdir(exist_ok=True)
    return path / f"{epic_id}.json"


def open_triage(root: Path, epic: dict[str, Any], record: dict[str, Any]) -> None:
    """Write what the conductor needs to diagnose a failed attempt (local only)."""
    _decision_path(root, epic["id"]).unlink(missing_ok=True)  # a decision for an older attempt
    write_json(_triage_path(root, epic["id"]), {
        "epic": epic["id"], "title": epic.get("title", ""), "worktree": epic.get("worktree", ""),
        "feature_dir": epic.get("feature_dir", ""), "branch": epic.get("branch", ""), **record,
    })


def take_decision(root: Path, epic_id: str, attempt: int) -> dict[str, Any] | None:
    """The conductor's decision for this attempt, or None. Consumed when read."""
    path = _decision_path(root, epic_id)
    data = read_json_lenient(path)
    if not isinstance(data, dict):
        return None
    if data.get("attempt") != attempt or data.get("action") not in ACTIONS:
        path.unlink(missing_ok=True)  # stale or malformed: the policy or a new decision takes over
        return None
    path.unlink(missing_ok=True)
    return data


def triage_detail(root: Path, epic_id: str) -> str:
    """The failed attempt's recorded output (masked), for reading a reset time."""
    data = read_json_lenient(_triage_path(root, epic_id))
    return str(data.get("detail", "")) if isinstance(data, dict) else ""


def close_triage(root: Path, epic_id: str) -> None:
    _triage_path(root, epic_id).unlink(missing_ok=True)
    _decision_path(root, epic_id).unlink(missing_ok=True)


def triage_items(root: Path, state: dict[str, Any] | None) -> list[dict[str, Any]]:
    items = []
    for epic in (state or {}).get("epics", {}).values():
        if epic.get("status") != "triage":
            continue
        record = read_json_lenient(_triage_path(root, epic["id"]))
        item = record if isinstance(record, dict) else {"epic": epic["id"], **(epic.get("triage") or {})}
        item["decided"] = _decision_path(root, epic["id"]).is_file()  # the drive applies it shortly
        items.append(item)
    return items


def decide(root: Path, state: dict[str, Any], epic_id: str, action: str, note: str, max_attempts: int) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError(f"the action must be one of {', '.join(ACTIONS)}")
    epic = state["epics"].get(epic_id) if safe_id(epic_id) else None
    if epic is None:
        raise ValueError(f"unknown epic {epic_id}")
    if epic.get("status") != "triage" or not _triage_path(root, epic_id).is_file():
        # The file goes when the drive applies a decision (perhaps the fixed policy's), before it saves state.
        raise ValueError(f"{epic_id} is not waiting for a decision (status {epic.get('status')}); run `status`")
    if not note.strip():
        raise ValueError("a decision needs a --note: what you found and what happens next (it goes to the team)")
    attempt = (epic.get("triage") or {}).get("attempt", epic.get("attempts"))
    if action == "retry" and epic.get("attempts", 0) >= max_attempts:
        raise ValueError(f"{epic_id} used all {max_attempts} attempts (pipe.max_attempts); give up or escalate, "
                         "or ask the product owner to raise the limit")
    decision = {"action": action, "note": note.strip()[:1500], "attempt": attempt, "by": "conductor", "at": now_iso()}
    write_json(_decision_path(root, epic_id), decision)
    return {"ok": True, "epic": epic_id, **decision, "applied_by": "the drive, within a minute"}


# ── developer questions ──────────────────────────────────────────────────────


def question_dirs(worktrees: list[tuple[str | None, Path]]) -> list[tuple[str | None, Path]]:
    found = []
    for epic_id, worktree in worktrees:
        pipes = worktree / ".specify" / "autopilot" / "pipes"
        if pipes.is_dir():
            found += [(epic_id, qdir) for qdir in sorted(pipes.glob("*/questions"))]
    return found


def open_questions(worktrees: list[tuple[str | None, Path]]) -> list[dict[str, Any]]:
    """Developer questions no one answered yet (the conductor's to answer)."""
    from .questions import answered, load_questions, needs_human

    found = []
    for epic_id, qdir in question_dirs(worktrees):
        for question in load_questions(qdir):
            if question.get("applied") or answered(question) or needs_human(question):
                continue
            if not question.get("posted", True):
                continue  # queued behind this developer's open question: asked when that one is answered
            found.append({
                "id": question["id"], "epic": epic_id, "question": question["question"],
                "context": question.get("context", ""), "options": question.get("options", []),
                "developer_recommendation": question.get("recommendation", ""),
                "worktree": str(qdir.parents[4]) if len(qdir.parents) > 4 else "",
                "path": str(qdir / f"{question['id']}.answer.json"),
            })
    return found


def answer(worktrees: list[tuple[str | None, Path]], question_id: str, text: str, rationale: str,
           applies_to: str, owner: bool, why: str, options: list[str]) -> dict[str, Any]:
    """Write the conductor's answer file, the same one the headless conductor writes."""
    if not safe_id(question_id):
        raise ValueError(f"invalid question ID {question_id!r}")
    for question in open_questions(worktrees):
        if question["id"] != question_id:
            continue
        if owner:
            if not why.strip():
                raise ValueError("handing a question to the product owner needs --why")
            body: dict[str, Any] = {"needs_human": True, "why": why.strip(), "options": options,
                                    "recommendation": text.strip(), "decided_by": "conductor"}
        else:
            if not text.strip():
                raise ValueError("the answer is empty")
            body = {"answer": text.strip(), "rationale": rationale.strip(), "decided_by": "conductor",
                    "applies_to": "epic" if applies_to == "epic" else "program"}
        write_json(Path(question["path"]), body)
        return {"ok": True, "id": question_id, "epic": question["epic"], "to_owner": owner}
    raise ValueError(f"no open developer question {question_id} (answered already, or waiting for the product owner)")


# ── watch ────────────────────────────────────────────────────────────────────


def seen_owner_questions(root: Path) -> set[str]:
    data = read_json_lenient(conductor_dir(root) / "seen.json")
    return {q for q in data if isinstance(q, str)} if isinstance(data, list) else set()


def mark_owner_questions_seen(root: Path, ids: set[str]) -> None:
    write_json(conductor_dir(root) / "seen.json", sorted(ids))


def new_events(root: Path, limit: int = 40) -> list[dict[str, Any]]:
    """Scheduler events since the conductor's last look, oldest first; the rest wait for the next look."""
    log_path = root / ".specify" / "autopilot" / "log.jsonl"
    cursor_path = conductor_dir(root) / "watch.json"
    cursor = read_json_lenient(cursor_path)
    offset = cursor.get("offset", 0) if isinstance(cursor, dict) and isinstance(cursor.get("offset"), int) else 0
    if not log_path.is_file():
        return []
    size = log_path.stat().st_size
    if offset > size:
        offset = 0  # a new run replaced the log
    with log_path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read()
    end = data.rfind(b"\n") + 1  # a line still being written waits for the next look
    lines = data[:end].splitlines(keepends=True)[:limit]
    write_json(cursor_path, {"offset": offset + sum(len(line) for line in lines)})
    events = []
    for line in (raw.decode("utf-8", errors="replace") for raw in lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append({k: (v[:300] if isinstance(v, str) else v) for k, v in event.items() if k != "detail"})
    return events
