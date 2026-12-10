"""The conductor's deterministic scheduler.

The conductor agent plans epics once (``/speckit.autopilot.epics``). From then
on plain code runs the show, as the design memo asks:

* ``plan_check``  validate the DAG, serialise overlapping epics, pre-assign
                  ``specs/NNN-slug`` directories and branches, render dag.md
* ``drive``       event-driven DAG execution: start each ready epic in its
                  own git worktree as soon as a slot is free, run the
                  ``autopilot-epic`` workflow there, merge passed epics one
                  at a time into an integration branch, re-verify after each
                  merge, block dependents of epics that did not make it
* ``approve``     record the product owner's verdict on a gate (the plan, the
                  final merge); ``drive`` and ``land`` refuse without it
* ``land``        after the human approves, merge the integration branch
                  into the base branch (verifying the combination first when
                  the base branch moved meanwhile)

Caps: parallel pipes, wall time for the run and per pipe, agent-call budget
(a cost proxy: integration CLIs do not report spend uniformly), attempts.
A ``.specify/autopilot/STOP`` file stops new pipes from starting.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import secrets as _secrets

from . import chat
from . import conductor
from . import dag as dag_mod
from . import progress
from . import team
from .config import ConfigError, configured_checks, load_config, write_snapshot
from .gate import LOOP_END, checks_only
from .util import (
    mask_secrets,
    GitError,
    LockHeld,
    ProcessLock,
    append_jsonl,
    commit_all,
    dirty_paths,
    ensure_state_dir,
    git,
    git_ok,
    identity_args,
    kill_group,
    now_iso,
    pid_alive,
    read_json,
    read_json_lenient,
    record_synced,
    run,
    runtime_paths_between,
    write_json,
)

EPIC_WORKFLOW = "autopilot-epic"
FINAL = {"merged", "failed", "escalated", "blocked"}
SYNC_EXCLUDES = (".specify/autopilot", ".specify/workflows/runs", ".specify/feature.json")
SETUP_MARKER = "setup.done"
WORKER_FILE = "worker.json"
GATES = ("plan", "land")
# Charged for an attempt that crashed before its pipe recorded any work
# (specify, plus the spec consult that may follow it).
UNRECORDED_ATTEMPT_CALLS = 3
# How often the drive looks for the conductor's decision on a failed attempt.
TRIAGE_POLL_SECONDS = 10


def _waiting_for_quota(state: dict[str, Any], now: float | None = None) -> bool:
    """An epic is waiting for its agent's usage limit to reset."""
    now = time.time() if now is None else now
    return any(e["status"] == "pending" and float(e.get("not_before") or 0) > now for e in state["epics"].values())


def _triaging(state: dict[str, Any]) -> bool:
    return any(e["status"] == "triage" for e in state["epics"].values())


class DriverError(RuntimeError):
    pass


def _state_path(root: Path) -> Path:
    return ensure_state_dir(root) / "state.json"


def load_state(root: Path) -> dict[str, Any]:
    state = read_json(_state_path(root))
    if state is None:
        raise DriverError("no autopilot plan: run `autopilot.py plan-check` after /speckit.autopilot.epics")
    return state


def save_state(root: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    write_json(_state_path(root), state)


def log(root: Path, event: str, **fields: Any) -> None:
    append_jsonl(ensure_state_dir(root) / "log.jsonl", {"event": event, **fields})
    detail = " ".join(f"{k}={v}" for k, v in fields.items() if k not in ("detail",))
    print(f"[autopilot] {event} {detail}".rstrip(), file=sys.stderr, flush=True)


def _lock(root: Path) -> ProcessLock:
    return ProcessLock(ensure_state_dir(root) / "drive.lock")


def drive_owner(root: Path) -> dict[str, Any] | None:
    """The live drive holding the lock, or None (the OS drops a crashed holder's lock)."""
    return _lock(root).owner()


def run_id(state: dict[str, Any]) -> str:
    return state.get("run_id") or ("r" + str(state.get("created_at", ""))[:10].replace("-", ""))


def worst_case_calls(config: dict[str, Any]) -> int:
    # specify + plan + tasks, then implement + converge + review per iteration.
    # Plus a team-lead consult after specify, after design and in each iteration.
    return 5 + 4 * config["pipe"]["max_iterations"]


# ── preflight ────────────────────────────────────────────────────────────────


def preflight(root: Path, config: dict[str, Any], requirements: str, baseline: bool) -> tuple[int, dict[str, Any]]:
    problems: list[str] = []
    warnings: list[str] = []
    if not git_ok(root, "rev-parse", "--verify", "HEAD"):
        problems.append("not a git repository with at least one commit; the autopilot needs git worktrees")
        return 1, {"ok": False, "problems": problems}
    if not configured_checks(config):
        problems.append(
            "no gate checks configured in .specify/extensions/autopilot/autopilot-config.yml; "
            "run /speckit.autopilot.setup (or fill gate.checks with your test and lint commands)"
        )
    # Untracked Spec Kit / agent files are fine: they are copied into each worktree.
    dirty = dirty_paths(root, config["run"]["sync_paths"])
    if dirty:
        problems.append(
            "working tree has uncommitted changes (" + ", ".join(dirty[:5]) + (", ..." if len(dirty) > 5 else "")
            + "); pipes run in worktrees created from commits, so commit the requirements and any setup first"
        )
    if shutil.which(config["run"]["specify_command"]) is None:
        problems.append(f"`{config['run']['specify_command']}` is not on PATH (set run.specify_command)")
    if not (root / ".specify" / "workflows" / EPIC_WORKFLOW / "workflow.yml").is_file():
        problems.append(f"workflow '{EPIC_WORKFLOW}' is not installed: run `specify workflow add {EPIC_WORKFLOW}`")
    if requirements:
        req = root / requirements
        if not req.exists() or (req.is_dir() and not any(req.iterdir())):
            problems.append(f"requirements path '{requirements}' is missing or empty")
    state = read_json(root / ".specify" / "autopilot" / "state.json")
    if state and any(e["status"] not in ("pending",) for e in state["epics"].values()):
        warnings.append("an earlier autopilot run exists; plan-check will refuse to replace it without --reset")
    checks: list[dict[str, Any]] = []
    if baseline and not problems:
        checks = checks_only(root, config, None)
        failing = [c["name"] for c in checks if not c["passed"]]
        if failing:
            problems.append(
                "gate checks fail on the base commit before any change: " + ", ".join(failing)
                + ". The gate must be green on main first, or no epic can ever pass."
            )
    return (1 if problems else 0), {"ok": not problems, "problems": problems, "warnings": warnings, "baseline": checks}


# ── plan-check ───────────────────────────────────────────────────────────────


def _plan_title(plan: Any, program: str) -> str:
    """The plan's ``title``, else the handbook's first heading."""
    title = plan.get("title") if isinstance(plan, dict) else None
    if not (isinstance(title, str) and title.strip()):
        title = next((line[2:] for line in program.splitlines() if line.startswith("# ")), "")
    return " ".join(title.split())[:120]


def run_title(root: Path, state: dict[str, Any]) -> str:
    """What this run builds, for people: never just the run ID."""
    title = state.get("title")
    if not (isinstance(title, str) and title.strip()):
        program = root / ".specify" / "autopilot" / "program.md"
        try:
            title = _plan_title(None, program.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            title = ""
    return title or f"Autopilot run {run_id(state)}"


def _default_worktree_root(root: Path) -> Path:
    return root.parent / f"{root.name}.worktrees" / "autopilot"


RUN_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RUN_NAME_MAX = 30


def run_name_problem(name: str) -> str:
    """Why ``name`` cannot name a run, or "" when it can."""
    if not RUN_NAME_RE.match(name):
        return (f"run name {name!r} must be kebab-case: lowercase letters and digits in words joined by "
                "single hyphens, for example market-data")
    if len(name) > RUN_NAME_MAX:
        return f"run name {name!r} is {len(name)} characters; keep it to {RUN_NAME_MAX}"
    return ""


def _run_id_taken(root: Path, config: dict[str, Any], candidate: str, current: str | None) -> bool:
    """Whether a run with this ID already left a trace: its state, archive, chat threads or branches."""
    if candidate == current:
        return True
    state_dir = ensure_state_dir(root)
    if (state_dir / "runs" / candidate).exists() or chat.thread_path(root, chat.run_thread(candidate)).exists():
        return True
    run_cfg = config["run"]
    integration = run_cfg["integration_branch"]
    if "{run}" in integration and git_ok(root, "show-ref", "--verify", "--quiet",
                                         f"refs/heads/{integration.replace('{run}', candidate)}"):
        return True
    prefix = run_cfg["branch_prefix"]
    if "{run}" in prefix and git(root, "branch", "--list", f"{prefix.replace('{run}', candidate)}*"):
        return True
    return False


def new_run_id_for(root: Path, config: dict[str, Any], name: str = "", current: str | None = None) -> str:
    """``r<MMDD>-<name>``, or ``r<MMDD>-<random>`` without a name; a random suffix settles a collision."""
    stem = f"r{datetime.now(timezone.utc):%m%d}"
    if name:
        candidate = f"{stem}-{name}"
        if not _run_id_taken(root, config, candidate, current):
            return candidate
        stem = candidate
    for _ in range(20):
        candidate = f"{stem}-{_secrets.token_hex(2)}"
        if not _run_id_taken(root, config, candidate, current):
            return candidate
    return f"{stem}-{_secrets.token_hex(4)}"


def match_run(given: str, current: str) -> tuple[bool, str]:
    """Whether ``given`` names the current run, and if not, a hint when it looks like a typo of it.

    The full run ID counts, and so does its part after the date (``market-data`` for
    ``r1202-market-data``): that part is unique to the run, so neither can name another one.
    """
    text = given.strip().strip("`'\"").lower()
    if text in (current.lower(), current.split("-", 1)[-1].lower()):
        return True, ""
    close = max(difflib.SequenceMatcher(None, text, current.lower()).ratio(),
                difflib.SequenceMatcher(None, text, current.split("-", 1)[-1].lower()).ratio())
    return False, current if close >= 0.75 else ""


def plan_check(root: Path, config: dict[str, Any], reset: bool = False,
               name: str = "") -> tuple[int, dict[str, Any]]:
    name = name.strip()
    if name:
        problem = run_name_problem(name)
        if problem:
            return 1, {"ok": False, "problems": [problem]}
    state_dir = ensure_state_dir(root)
    plan_path = state_dir / "epics.json"
    if not plan_path.is_file():
        return 1, {"ok": False, "problems": [f"{plan_path.relative_to(root)} not found; run /speckit.autopilot.epics"]}
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        epics = dag_mod.parse_plan(data)
    except json.JSONDecodeError as exc:
        return 1, {"ok": False, "problems": [f"epics.json is not valid JSON: {exc}"]}
    except dag_mod.PlanError as exc:
        return 1, {"ok": False, "problems": exc.problems}

    existing = read_json_lenient(state_dir / "state.json")
    if existing and existing.get("landed_commit"):
        return 1, {"ok": False, "problems": [
            "the previous run is landed; start the next one with `autopilot.py new-run` (archives it), "
            "then plan fresh epics with /speckit.autopilot.epics"
        ]}
    if existing and drive_owner(root) is not None:
        return 1, {"ok": False, "problems": ["a drive is running; stop it before re-planning"]}
    if existing and not reset and any(e["status"] != "pending" for e in existing["epics"].values()):
        return 1, {"ok": False, "problems": [
            "an autopilot run is already in progress or finished; re-run with --reset to discard its state "
            "(its branches and worktrees are left in place; the new plan gets fresh ones)"
        ]}

    notes = dag_mod.serialise_overlaps(epics)
    feature_dirs = dag_mod.assign_feature_dirs(epics, root / "specs")
    run_cfg = config["run"]
    new_run_id = new_run_id_for(root, config, name, existing.get("run_id") if isinstance(existing, dict) else None)
    base_branch = run_cfg["base_branch"] or git(root, "branch", "--show-current")
    if not base_branch:
        return 1, {"ok": False, "problems": ["HEAD is detached; check out the base branch or set run.base_branch"]}
    base_commit = git(root, "rev-parse", base_branch)
    worktree_root = Path(run_cfg["worktree_root"]).expanduser() if run_cfg["worktree_root"] else _default_worktree_root(root)
    if not worktree_root.is_absolute():
        worktree_root = (root / worktree_root).resolve()
    worktree_root = worktree_root / new_run_id
    prefix = run_cfg["branch_prefix"].replace("{run}", new_run_id)

    problems = []
    program = state_dir / "program.md"
    if not program.is_file() or not program.read_text(encoding="utf-8").strip():
        problems.append(
            "program.md (the lead's team handbook) is missing; every developer reads it before working, "
            "so /speckit.autopilot.epics must write it"
        )
    epic_states: dict[str, dict[str, Any]] = {}
    for epic in epics:
        dir_name = Path(feature_dirs[epic.id]).name
        branch = f"{prefix}{dir_name}"
        # Never reuse another run's branch or worktree: it may hold old work or old pipe state.
        if git_ok(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
            problems.append(f"branch {branch} already exists; put {{run}} in run.branch_prefix or delete it")
        if (worktree_root / dir_name).exists():
            problems.append(f"worktree path {worktree_root / dir_name} already exists")
        epic_states[epic.id] = {
            "id": epic.id,
            "slug": epic.slug,
            "title": epic.title,
            "brief": epic.brief(),
            "depends_on": epic.depends_on,
            "added_dependencies": epic.added_dependencies,
            "touches": epic.touches,
            "provides": epic.provides,
            "feature_dir": feature_dirs[epic.id],
            "branch": branch,
            "worktree": str(worktree_root / dir_name),
            "status": "pending",
            "attempts": 0,
            "run_id": None,
            "base_commit": None,
            "iterations": 0,
            "agent_calls": 0,
            "reason": "",
            "started_at": None,
            "finished_at": None,
            "merged_commit": None,
        }
    integration_branch = run_cfg["integration_branch"].replace("{run}", new_run_id)
    if git_ok(root, "show-ref", "--verify", "--quiet", f"refs/heads/{integration_branch}"):
        problems.append(f"integration branch {integration_branch} already exists; put {{run}} in "
                        "run.integration_branch or delete it")
    if problems:
        return 1, {"ok": False, "problems": problems}

    order = [epic.id for epic in dag_mod.topological_order(epics)]
    state = {
        "schema": 1,
        "run_id": new_run_id,
        "created_at": now_iso(),
        "started_at": None,
        "base_branch": base_branch,
        "base_commit": base_commit,
        "integration_branch": integration_branch,
        "integration_worktree": str(worktree_root / "_integration"),
        "worktree_root": str(worktree_root),
        "agent_calls_used": 0,
        # What the team is building: the run thread's title in the team chat.
        "title": _plan_title(data, program.read_text(encoding="utf-8")),
        "notes": notes,
        "order": order,
        "epics": epic_states,
    }
    save_state(root, state)
    (state_dir / "approvals.json").unlink(missing_ok=True)  # a new plan needs a new approval
    (state_dir / "dag.md").write_text(
        render_dag(state, dag_mod.waves(epics), program.read_text(encoding="utf-8")), encoding="utf-8"
    )
    log(root, "planned", run=new_run_id, epics=len(order))
    return 0, {"ok": True, "run_id": new_run_id, "epics": len(order), "waves": dag_mod.waves(epics),
               "notes": notes, "dag": str((state_dir / "dag.md").relative_to(root)),
               "approve_with": f"approve plan {new_run_id}"}


def render_dag(state: dict[str, Any], wave_list: list[list[str]], program: str = "") -> str:
    epics = state["epics"]
    lines = [
        "# Autopilot epic plan",
        "",
        f"Run `{run_id(state)}`. Base: `{state['base_branch']}` @ `{state['base_commit'][:12]}` → integration branch "
        f"`{state['integration_branch']}`. Worktrees under `{state['worktree_root']}`.",
        "",
        "Approve to let the pipes run unattended. Nothing reaches the base branch until the final merge gate.",
        "",
        "| Wave | Epic | Title | Feature dir | Depends on | Touches |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for number, wave in enumerate(wave_list, start=1):
        for epic_id in wave:
            epic = epics[epic_id]
            deps = ", ".join(
                f"{d}{' (added)' if d in epic['added_dependencies'] else ''}" for d in epic["depends_on"]
            ) or "—"
            touches = ", ".join(f"`{t}`" for t in epic["touches"]) or "_undeclared_"
            lines.append(f"| {number} | {epic_id} | {epic['title']} | `{epic['feature_dir']}` | {deps} | {touches} |")
    if state["notes"]:
        lines += ["", "## Dependencies added to keep overlapping epics apart", ""]
        lines += [f"- {note}" for note in state["notes"]]
    if program.strip():
        handbook = program.strip().splitlines()
        lines += ["", "## Team handbook (program.md)", "",
                  "Every developer reads this before every step.", ""]
        lines += [("#" + line if line.startswith("#") else line) for line in handbook]
    lines += ["", "```mermaid", "graph LR"]
    for epic_id in state["order"]:
        lines.append(f"  {epic_id}[\"{epic_id}: {epics[epic_id]['title'][:40]}\"]")
        for dep in epics[epic_id]["depends_on"]:
            lines.append(f"  {dep} --> {epic_id}")
    lines += ["```", ""]
    for epic_id in state["order"]:
        lines += [f"## {epic_id} brief", "", "```text", epics[epic_id]["brief"], "```", ""]
    return "\n".join(lines)


# ── worktrees ────────────────────────────────────────────────────────────────


def _sync_untracked(root: Path, worktree: Path, paths: list[str]) -> int:
    """Copy agent/Spec Kit files the worktree lacks (untracked or ignored in git).

    The copied files are recorded so that exactly these, and not new files an
    epic creates under the same directories, stay out of the epic's commits.
    """
    copied: set[str] = set()
    for rel in paths:
        source = root / rel
        if not source.exists():
            continue
        files = [source] if source.is_file() else [p for p in source.rglob("*") if p.is_file()]
        for path in files:
            relative = path.relative_to(root).as_posix()
            if path.is_symlink() or any(relative == ex or relative.startswith(ex + "/") for ex in SYNC_EXCLUDES):
                continue
            target = worktree / relative
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                copied.add(relative)
    record_synced(worktree, copied)
    return len(copied)


def _setup_done(path: Path) -> bool:
    return (path / ".specify" / "autopilot" / SETUP_MARKER).is_file()


def _initialise_worktree(root: Path, path: Path, config: dict[str, Any], label: str) -> None:
    """Sync setup files and run ``run.setup``; mark success, so a failed setup is retried."""
    _sync_untracked(root, path, config["run"]["sync_paths"])
    ensure_state_dir(path)
    _setup_worktree(root, path, config, label)
    (path / ".specify" / "autopilot" / SETUP_MARKER).write_text(now_iso() + "\n", encoding="utf-8")


def ensure_integration(root: Path, state: dict[str, Any], config: dict[str, Any]) -> Path:
    branch = state["integration_branch"]
    path = Path(state["integration_worktree"])
    if not git_ok(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
        git(root, "branch", branch, state["base_commit"])
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git(root, "worktree", "add", "-q", str(path), branch)
    if not _setup_done(path):
        _initialise_worktree(root, path, config, "integration")
    return path


def _setup_worktree(root: Path, path: Path, config: dict[str, Any], label: str) -> None:
    command = str(config["run"].get("setup") or "").strip()
    if command:
        result = run(command, path, shell=True, timeout=config["gate"]["check_timeout_seconds"])
        if result.returncode != 0:
            raise DriverError(f"run.setup failed in {label} worktree ({result.returncode}): {(result.stderr or result.stdout)[-800:]}")


def prepare_epic_worktree(root: Path, state: dict[str, Any], epic: dict[str, Any], config: dict[str, Any]) -> None:
    path = Path(epic["worktree"])
    integration_head = git(root, "rev-parse", state["integration_branch"])
    if not git_ok(root, "show-ref", "--verify", "--quiet", f"refs/heads/{epic['branch']}"):
        git(root, "branch", epic["branch"], integration_head)
        epic["base_commit"] = integration_head
    elif not epic.get("base_commit"):
        epic["base_commit"] = git(root, "merge-base", epic["branch"], state["integration_branch"])
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git(root, "worktree", "add", "-q", str(path), epic["branch"])
    if not _setup_done(path):
        _initialise_worktree(root, path, config, epic["id"])


# ── pipes ────────────────────────────────────────────────────────────────────


def _pipe_state(epic: dict[str, Any]) -> dict[str, Any] | None:
    return read_json(Path(epic["worktree"]) / ".specify" / "autopilot" / "pipes" / Path(epic["feature_dir"]).name / "pipe.json")


def _latest_run(worktree: Path) -> tuple[str | None, str | None]:
    runs = worktree / ".specify" / "workflows" / "runs"
    best: tuple[float, str, str] | None = None
    if runs.is_dir():
        for state_file in runs.glob("*/state.json"):
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("workflow_id") == EPIC_WORKFLOW:
                stamp = state_file.stat().st_mtime
                if best is None or stamp > best[0]:
                    best = (stamp, data.get("run_id"), data.get("status"))
    return (best[1], best[2]) if best else (None, None)


def _runs_in(pid: int, worktree: Path) -> bool:
    """Guard against PID reuse: on Linux, check the process still works in this worktree."""
    cwd = Path(f"/proc/{pid}/cwd")
    if not Path("/proc").is_dir():
        return True
    try:
        return cwd.resolve() == worktree.resolve()
    except OSError:
        return False


def _stop_orphaned_worker(worktree: Path) -> None:
    """A pipe process left over from a drive that died: stop it before relaunching.

    Only the lock holder launches pipes, so a recorded worker that is still alive
    belongs to a dead drive and would keep editing this worktree.
    """
    worker = read_json_lenient(worktree / ".specify" / "autopilot" / WORKER_FILE)
    if isinstance(worker, dict) and isinstance(worker.get("pid"), int) and worker["pid"] != os.getpid():
        if pid_alive(worker["pid"]) and _runs_in(worker["pid"], worktree):
            kill_group(worker["pid"])
    (worktree / ".specify" / "autopilot" / WORKER_FILE).unlink(missing_ok=True)


def agent_env(config: dict[str, Any]) -> dict[str, str]:
    """Environment for the unattended agents: the permission mode they work in.

    Claude Code in ``-p`` mode cannot ask anyone for approval: without a mode
    that allows edits, every file write is refused and the developer stops.
    An operator's own ``--permission-mode`` (or skip flag) in the variable wins.
    """
    mode = config["run"].get("agent_permission_mode", "")
    name = "SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS"
    extra = os.environ.get(name, "").strip()
    if not mode or "--permission-mode" in extra or "--dangerously-skip-permissions" in extra:
        return {}
    return {name: f"{extra} --permission-mode {mode}".strip()}


def explanation(stderr: str, limit: int = 2000) -> str:
    """The end of what the agents printed: usually the developer saying what stopped it.

    Masked before it is stored (log.jsonl, the conductor's triage file), not only before it is posted.
    """
    lines = [line for line in stderr.strip().splitlines() if not line.startswith("Warning: this sign-in ends")]
    text = mask_secrets("\n".join(lines)).strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def run_pipe(root: Path, epic: dict[str, Any], config: dict[str, Any], integration: str) -> dict[str, Any]:
    """Run (or resume) one epic's workflow in its worktree. Thread-safe: touches only its worktree."""
    worktree = Path(epic["worktree"])
    existing = _pipe_state(epic)
    if existing and existing.get("status") in LOOP_END:
        return {"pipe": existing, "exit_code": 0, "run_id": epic.get("run_id"), "run_status": "completed", "skipped": True}
    _stop_orphaned_worker(worktree)
    workflow_run, run_status = _latest_run(worktree)
    specify = config["run"]["specify_command"]
    feature = worktree / epic["feature_dir"]
    if workflow_run and run_status in ("paused", "failed") and not epic.get("fresh_build"):
        # The engine replays completed steps and retries the unfinished one.
        command = [specify, "workflow", "resume", workflow_run, "--json"]
    else:
        # A new run (also replacing a checkpoint left "running" by a killed worker,
        # which the engine cannot resume), starting at the first missing artifact
        # so the work already on disk is kept.
        # /speckit.specify never overwrites an existing spec (after a reset, an
        # answered question, or a crash before the run was recorded).
        if (feature / "tasks.md").is_file():
            phase = "build"
        elif (feature / "spec.md").is_file():
            phase = "design"
        else:
            phase = "full"
        command = [specify, "workflow", "run", EPIC_WORKFLOW, "--json",
                   "--input", f"brief={epic['brief']}", "--input", f"phase={phase}"]
        if integration:
            command += ["--input", f"integration={integration}"]
        for key in ("reviewer_model", "lead_model"):
            if config["run"][key]:
                command += ["--input", f"{key}={config['run'][key]}"]
    snapshot = write_snapshot(config, ensure_state_dir(root) / "run-config.json")
    env = {
        # The project is this worktree, whatever the caller's environment says.
        "SPECIFY_INIT_DIR": str(worktree),
        # Every pipe uses the conductor's current settings, not a stale worktree copy.
        "AUTOPILOT_CONFIG": str(snapshot),
        "SPECIFY_FEATURE_DIRECTORY": epic["feature_dir"],
        "SPECIFY_FEATURE": epic["branch"],
        "GIT_BRANCH_NAME": epic["branch"],
        "AUTOPILOT_EPIC": epic["id"],
        # The run ID names the epic's thread in the team journal.
        "AUTOPILOT_RUN": str(epic.get("_run", "")),
        "AUTOPILOT_BASE": epic["base_commit"] or "",
        # The lead's handbook and the shared decision log live in the main checkout.
        "AUTOPILOT_ROOT": str(root),
        **agent_env(config),
    }
    worker_file = ensure_state_dir(worktree) / WORKER_FILE

    def started(pid: int) -> None:
        write_json(worker_file, {"pid": pid, "started_at": now_iso(), "drive_pid": os.getpid()})

    result = run(command, worktree, timeout=config["pipe"]["timeout_minutes"] * 60, env=env, on_start=started)
    worker_file.unlink(missing_ok=True)
    logs = ensure_state_dir(root) / "logs"
    logs.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    (logs / f"{epic['id']}-{stamp}.log").write_text(
        f"$ {' '.join(command[:4])} ...\nexit {result.returncode}\n\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n",
        encoding="utf-8",
    )
    payload: dict[str, Any] = {}
    for line in reversed(result.stdout.strip().splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and "run_id" in candidate:
            payload = candidate
            break
    if not payload:
        start = result.stdout.find("{")
        try:
            payload = json.loads(result.stdout[start:]) if start >= 0 else {}
        except json.JSONDecodeError:
            payload = {}
    latest_id, latest_status = _latest_run(worktree)
    attempt_calls = (_pipe_state(epic) or {}).get("agent_calls")
    step = payload.get("current_step_id")
    return {
        "step": step if isinstance(step, str) else "",
        # What the agents said: the developer's own explanation of what went wrong.
        "detail": explanation(result.stderr) if result.returncode else "",
        "pipe": _pipe_state(epic),
        "exit_code": result.returncode,
        "run_id": payload.get("run_id") or latest_id,
        "run_status": payload.get("status") or latest_status,
        "timed_out": result.returncode == -1,
        "calls_before": (existing or {}).get("agent_calls", 0),
        "calls_after": attempt_calls,
        # Masked before it is cut: a cut can remove the prefix (api_key=, BEGIN ...) that identifies a secret.
        "error": mask_secrets(str(payload.get("error") or "")) or (mask_secrets(result.stderr).strip()[-500:]
                                                                   if result.returncode else ""),
    }


# ── merge discipline ─────────────────────────────────────────────────────────


def _verify(path: Path, config: dict[str, Any], feature_dir: str) -> list[str]:
    results = checks_only(path, config, path / feature_dir)
    return [f"{r['name']}: {r['summary']}" for r in results if not r["passed"]]


def merge_epic(root: Path, state: dict[str, Any], epic: dict[str, Any], config: dict[str, Any]) -> tuple[bool, str]:
    """Merge one passed epic into the integration branch, re-verifying after."""
    integration = ensure_integration(root, state, config)
    worktree = Path(epic["worktree"])
    leaked = runtime_paths_between(root, state["integration_branch"], epic["branch"])
    if leaked:
        return False, ("the epic branch commits checkout-local runtime files ("
                       + ", ".join(leaked[:5]) + "); remove them from the branch and reset the epic")
    message = f"autopilot: merge {epic['id']} {epic['title']} ({epic['feature_dir']})"
    before = git(integration, "rev-parse", "HEAD")

    def attempt() -> bool:
        ok = git_ok(integration, *identity_args(integration), "merge", "--no-ff", "--no-edit", "-m", message, epic["branch"])
        if not ok:
            git(integration, "merge", "--abort", check=False)
        return ok

    if not attempt():
        # Rebase the epic onto the moved integration branch, re-verify it, retry once.
        # --autostash: checkout-local files (feature.json) may be modified in the worktree.
        if not git_ok(worktree, *identity_args(worktree), "rebase", "-q", "--autostash", state["integration_branch"]):
            git(worktree, "rebase", "--abort", check=False)
            return False, f"merge conflict with {state['integration_branch']} and rebase failed; resolve in {worktree}"
        failing = _verify(worktree, config, epic["feature_dir"])
        if failing:
            return False, "checks fail after rebasing onto the integration branch: " + "; ".join(failing)
        if not attempt():
            return False, "merge still conflicts after a clean rebase"
    failing = _verify(integration, config, epic["feature_dir"])
    if failing:
        git(integration, "reset", "-q", "--hard", before)
        return False, "integration checks failed after merge (merge reverted): " + "; ".join(failing)
    epic["merged_commit"] = git(integration, "rev-parse", "HEAD")
    return True, f"merged at {epic['merged_commit'][:12]}"


# ── drive ────────────────────────────────────────────────────────────────────


def _block_dependents(root: Path, state: dict[str, Any]) -> None:
    changed = True
    while changed:
        changed = False
        for epic in state["epics"].values():
            if epic["status"] != "pending":
                continue
            bad = [d for d in epic["depends_on"] if state["epics"][d]["status"] in ("failed", "escalated", "blocked")]
            if bad:
                epic["status"] = "blocked"
                epic["reason"] = "dependency did not merge: " + ", ".join(bad)
                epic["finished_at"] = now_iso()
                log(root, "blocked", epic=epic["id"], reason=epic["reason"])
                changed = True


def _resume_answered(root: Path, state: dict[str, Any]) -> None:
    """Epics whose product-owner questions are all answered go back in the queue."""
    for epic in state["epics"].values():
        if epic["status"] != "awaiting-human" or not team.all_answered(Path(epic["worktree"]), epic["feature_dir"]):
            continue
        pipe_file = Path(epic["worktree"]) / ".specify" / "autopilot" / "pipes" / Path(epic["feature_dir"]).name / "pipe.json"
        pipe = read_json(pipe_file)
        if pipe and pipe.get("status") == "awaiting-human":
            pipe.update(status="running", reason="answered by the product owner")
            write_json(pipe_file, pipe)
        # Not a new attempt: nothing failed (pipe.max_attempts counts failures the conductor retries).
        epic.update(status="pending", reason="answered by the product owner", fresh_build=True, resumed=True)
        log(root, "answered", epic=epic["id"])


def checkouts(root: Path) -> list[tuple[str | None, Path]]:
    """Every checkout that can hold pipe questions: epic worktrees, then this one."""
    state = read_json(ensure_state_dir(root) / "state.json")
    epics = [(e["id"], Path(e["worktree"])) for e in state["epics"].values()] if state else []
    return [*epics, (None, root)]


def human_questions(root: Path) -> list[dict[str, Any]]:
    return team.open_human_questions(checkouts(root))


def answer(root: Path, question_id: str, text: str) -> tuple[int, dict[str, Any]]:
    try:
        result = team.answer_question(checkouts(root), question_id, text)
    except team.TeamError as exc:
        return 1, {"ok": False, "error": str(exc)}
    still_open = [q["id"] for q in human_questions(root)]
    return 0, {**result, "drive_running": drive_owner(root) is not None, "still_open": still_open}


def _ready(state: dict[str, Any], epic: dict[str, Any]) -> bool:
    if float(epic.get("not_before") or 0) > time.time():
        return False  # waiting for the agent's usage limit to reset
    return epic["status"] in ("pending", "running") and all(
        state["epics"][d]["status"] == "merged" for d in epic["depends_on"]
    )


# ── approvals ────────────────────────────────────────────────────────────────


def _approvals_path(root: Path) -> Path:
    return ensure_state_dir(root) / "approvals.json"


def approval(root: Path, state: dict[str, Any], gate: str) -> dict[str, Any] | None:
    """The recorded verdict on a gate for this run, or None."""
    data = read_json_lenient(_approvals_path(root), {}) or {}
    if not isinstance(data, dict) or data.get("run_id") != run_id(state):
        return None
    verdict = data.get(gate)
    return verdict if isinstance(verdict, dict) else None


def _evidence_problem(root: Path, state: dict[str, Any], gate: str, message_id: str,
                      approvals: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """A free-form approval must cite a message the product owner wrote, in this run's thread,
    after the gate opened, not used for another verdict. ("" and the cited message when it does.)"""
    run_key = chat.run_thread(run_id(state))
    messages = chat.load_thread(root, run_key)
    index = next((i for i, m in enumerate(messages) if m.get("id") == message_id), None)
    if index is None:
        return f"message {message_id} is not in this run's thread", {}
    message = messages[index]
    if message.get("author") != "owner" or not message.get("origin"):
        return "only a message the product owner wrote in the chat counts (not a bot's, a peer's or an agent's)", {}
    opener = "plan" if gate == "plan" else "report"
    opened = [i for i, m in enumerate(messages) if m.get("kind") == opener]
    if not opened or index < opened[-1]:
        return f"the message was written before the {gate} was put to the owner", {}
    used = {v.get("evidence", {}).get("id") for v in approvals.values() if isinstance(v, dict)}
    if message_id in used:
        return "that message was already used for another verdict", {}
    return "", {"id": message_id, "text": message["text"][:500], "ref": message["origin"].get("ref", ""),
                "at": message.get("at", "")}


def approved(root: Path, state: dict[str, Any], gate: str) -> bool:
    verdict = approval(root, state, gate)
    return bool(verdict and verdict.get("verdict") == "approved")


def approve(
    root: Path,
    config: dict[str, Any],
    gate: str,
    *,
    accept: bool,
    by: str = "product owner",
    via: str = "agent chat",
    note: str = "",
    expected_run: str = "",
    cli: Path | None = None,
    act: bool = True,
    evidence: str = "",
) -> tuple[int, dict[str, Any]]:
    """Record the product owner's verdict on a gate; on approval, act on it.

    Approving the plan starts the drive (detached when ``cli`` is given);
    approving the final merge lands. ``expected_run`` must match the current
    run ID when given (chat approvals name the run, so an old message cannot
    approve a new plan).
    """
    if gate not in GATES:
        return 1, {"ok": False, "error": f"unknown gate {gate!r} (expected plan or land)"}
    state = load_state(root)
    current = run_id(state)
    if expected_run:
        matches, guess = match_run(expected_run, current)
        if not matches:
            if guess:
                return 1, {"ok": False, "did_you_mean": guess,
                           "error": f"run {expected_run} is not the current run. Did you mean {guess}? "
                                    f"Nothing was recorded; send it again with {guess}."}
            return 1, {"ok": False, "error": f"run {expected_run} is not the current run ({current})"}
    status = run_status(root)
    allowed = {"plan": {"awaiting-plan-approval"}, "land": {"awaiting-land", "finished-nothing-merged"}}[gate]
    if status["stage"] not in allowed:
        return 1, {"ok": False, "error": f"the {gate} gate is not open (stage: {status['stage']})"}
    data = read_json_lenient(_approvals_path(root), {}) or {}
    if not isinstance(data, dict) or data.get("run_id") != current:
        data = {"run_id": current}
    cited: dict[str, Any] = {}
    if evidence:
        problem, cited = _evidence_problem(root, state, gate, evidence, data)
        if problem:
            return 1, {"ok": False, "error": f"not recorded: {problem}"}
        by, via = "product owner (in their own words, read by the conductor)", f"{via} (free-form)"
    verdict = "approved" if accept else "rejected"
    data[gate] = {"verdict": verdict, "by": by, "via": via, "note": note.strip(), "at": now_iso(),
                  **({"evidence": cited} if cited else {})}
    write_json(_approvals_path(root), data)
    log(root, verdict, gate=gate, run=current, via=via)
    result: dict[str, Any] = {"ok": True, "gate": gate, "run_id": current, "verdict": verdict}
    if not accept or not act:
        return 0, result
    if gate == "plan":
        if cli is not None:
            code, started = drive_detached(root, cli, "")
            return code, {**result, "drive": started}
        return 0, result
    code, landed = land(root, config)
    return code, {**result, "land": landed}


# ── drive ────────────────────────────────────────────────────────────────────


def drive(root: Path, config: dict[str, Any], integration: str = "", pipe_runner=run_pipe) -> tuple[int, dict[str, Any]]:
    """Run the DAG to completion. Only one drive per checkout: an OS-held lock guards it."""
    state = load_state(root)  # fail before locking when there is no plan
    if not approved(root, state, "plan"):
        verdict = approval(root, state, "plan")
        why = "rejected" if verdict else "not approved yet"
        raise DriverError(f"the plan for run {run_id(state)} is {why}; the product owner approves it with "
                          f"`autopilot.py approve plan` (or `approve plan {run_id(state)}` in the team chat)")
    lock = _lock(root)
    try:
        lock.acquire()
    except LockHeld as exc:
        raise DriverError(f"a drive is already running (pid {exc.owner.get('pid')}, since {exc.owner.get('started_at')})") from exc
    try:
        code, summary = _drive(root, config, integration, pipe_runner)
    finally:
        lock.release()
    if config["run"].get("land_approval") == "verified" and run_status(root)["stage"] == "awaiting-land":
        # Outside the drive's lock: land refuses while a drive runs.
        if conductor.is_live(root):
            summary["land"] = {"landed": False, "reason": "the conductor's session does the final review, "
                               "then `land --verified`"}
        else:
            summary["land"] = verified_land(root, config)[1]
    return code, summary


def drive_detached(root: Path, cli: Path, integration: str) -> tuple[int, dict[str, Any]]:
    """Start ``drive`` as a background process that outlives the calling agent's shell."""
    import subprocess

    state = load_state(root)
    owner = drive_owner(root)
    if owner is not None:
        return 0, {"started": False, "already_running": True, **owner}
    if not approved(root, state, "plan"):
        return 1, {"started": False, "error": f"the plan for run {run_id(state)} is not approved"}
    out_path = ensure_state_dir(root) / "drive.out"
    command = [sys.executable, str(cli), "drive"]
    if integration:
        command += ["--integration", integration]
    kwargs: dict[str, Any] = {"cwd": str(root), "stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    with out_path.open("ab") as out:
        process = subprocess.Popen(command, stdout=out, **kwargs)
    # Give the child a moment to take the lock or fail fast (no plan, bad config).
    for _ in range(40):
        if drive_owner(root) is not None or process.poll() is not None:
            break
        time.sleep(0.25)
    if process.poll() not in (None, 0):
        return 1, {"started": False, "error": f"drive exited with {process.returncode}; see {out_path.relative_to(root)}"}
    return 0, {"started": True, "pid": process.pid, "output": str(out_path.relative_to(root))}


STOP_REASON = "STOP file present"


def stop_file(root: Path) -> Path:
    return root / ".specify" / "autopilot" / "STOP"


def unstop(root: Path) -> dict[str, Any]:
    """Withdraw a stop request; clear the matching halt when no drive is running."""
    stop_file(root).unlink(missing_ok=True)
    state = read_json_lenient(ensure_state_dir(root) / "state.json")
    if isinstance(state, dict) and state.get("halted") == STOP_REASON and drive_owner(root) is None:
        state.pop("halted", None)
        save_state(root, state)
    return {"stop_requested": False}


def _drive(root: Path, config: dict[str, Any], integration: str, pipe_runner) -> tuple[int, dict[str, Any]]:
    state = load_state(root)
    if state["started_at"] is None:
        state["started_at"] = now_iso()
    started = datetime.fromisoformat(state["started_at"])
    deadline = started.timestamp() + config["run"]["timeout_minutes"] * 60
    integration = integration if integration and integration != "auto" else config["run"]["integration"]
    ensure_integration(root, state, config)
    # A new drive starts unhalted: an earlier STOP, deadline or budget halt is
    # re-evaluated below against the current situation.
    state.pop("halted", None)
    save_state(root, state)
    log(root, "drive", epics=len(state["order"]), max_parallel=config["run"]["max_parallel"])

    stop = stop_file(root)
    reserved: dict[str, int] = {}
    running: dict[Future, str] = {}
    halted = ""
    with ThreadPoolExecutor(max_workers=config["run"]["max_parallel"]) as pool:
        while True:
            if _decide_triage(root, state, config):
                save_state(root, state)  # a later `conductor decide` must see the epic is no longer waiting
            _block_dependents(root, state)
            _resume_answered(root, state)
            if stop.exists():
                halted = halted or STOP_REASON
            elif halted == STOP_REASON:
                halted = ""  # the stop request was withdrawn: start pipes again
                state.pop("halted", None)
                log(root, "resumed")
            if not stop.exists() and time.time() > deadline:
                halted = halted or f"run timeout ({config['run']['timeout_minutes']} min)"
            if not halted:
                for epic_id in state["order"]:
                    if len(running) >= config["run"]["max_parallel"]:
                        break
                    epic = state["epics"][epic_id]
                    if epic_id in running.values() or not _ready(state, epic):
                        continue
                    cost = worst_case_calls(config)
                    if state["agent_calls_used"] + sum(reserved.values()) + cost > config["run"]["max_agent_calls"]:
                        if not running:
                            # Nothing running can release a reservation: the budget is spent.
                            halted = f"agent-call budget ({config['run']['max_agent_calls']}) would be exceeded"
                        break  # otherwise wait: a finishing pipe may use less than it reserved
                    try:
                        prepare_epic_worktree(root, state, epic, config)
                    except (GitError, DriverError, OSError) as exc:
                        epic.update(status="escalated", reason=f"worktree setup failed: {exc}", finished_at=now_iso())
                        log(root, "escalated", epic=epic_id, reason=epic["reason"])
                        continue
                    resumed = bool(epic.pop("resumed", False))
                    after_quota = bool(epic.pop("not_before", None))
                    epic["launched_at"] = time.time()  # the silence watchdog counts from here
                    if epic["status"] == "pending":
                        if not resumed or not epic["attempts"]:
                            epic["attempts"] += 1
                        epic["started_at"] = epic["started_at"] or now_iso()
                    epic["status"] = "running"
                    # Onboarding brief, regenerated at every launch so it shows who is
                    # working in parallel now and the latest decisions.
                    team.write_epic_context(root, Path(epic["worktree"]), state, epic_id)
                    reserved[epic_id] = cost
                    running[pool.submit(pipe_runner, root, dict(epic, _run=run_id(state)), config, integration)] = epic_id
                    log(root, "start", epic=epic_id, attempt=epic["attempts"], worktree=epic["worktree"],
                        **({"resumed": True} if resumed else {}), **({"after_quota": True} if after_quota else {}))
                save_state(root, state)
            if halted and halted != state.get("halted"):
                state["halted"] = halted
                log(root, "halt", reason=halted)
                save_state(root, state)
            if not running:
                if _triaging(state) or (_waiting_for_quota(state) and not halted):
                    save_state(root, state)
                    time.sleep(TRIAGE_POLL_SECONDS)  # waiting for the conductor's decision, or a usage limit
                    continue
                break
            done, _ = wait(list(running), timeout=TRIAGE_POLL_SECONDS if _triaging(state) else 60,
                           return_when=FIRST_COMPLETED)
            for future in done:
                epic_id = running.pop(future)
                reserved.pop(epic_id, None)
                epic = state["epics"][epic_id]
                try:
                    outcome = future.result()
                except Exception as exc:  # noqa: BLE001 - a crashed runner must not stop the others
                    outcome = {"pipe": None, "exit_code": 1, "error": f"pipe runner crashed: {exc}"}
                _settle(root, state, epic, outcome, config)
                save_state(root, state)
            try:
                progress.watch(root, state, config)  # no running epic goes quiet for long
            except Exception as exc:  # noqa: BLE001 - status lines must never stop the drive
                log(root, "watchdog-error", error=str(exc)[:300])

    _block_dependents(root, state)
    save_state(root, state)
    summary = status_summary(state)
    log(root, "drive-finished", **{k: v for k, v in summary["counts"].items()})
    return 0, summary


def _settle(root: Path, state: dict[str, Any], epic: dict[str, Any], outcome: dict[str, Any], config: dict[str, Any]) -> None:
    progress.flush(root, epic=epic["id"])  # the developer's last held line goes out before the outcome
    # Usage-limit waits count in a row: an attempt that ended any other way clears the streak.
    quota_streak = epic.pop("quota_waits", 0)
    pipe = outcome.get("pipe") or {}
    epic.pop("fresh_build", None)
    epic["run_id"] = outcome.get("run_id") or epic.get("run_id")
    epic["iterations"] = pipe.get("iteration", epic["iterations"])
    # Charge this attempt: what its pipe recorded, or a conservative amount when it
    # crashed before recording anything (every attempt costs, retries included).
    before = outcome.get("calls_before", epic.get("agent_calls", 0)) or 0
    after = outcome.get("calls_after", pipe.get("agent_calls"))
    if outcome.get("skipped"):
        spent = 0
    elif isinstance(after, int) and after > before:
        spent = after - before
    else:
        spent = UNRECORDED_ATTEMPT_CALLS
    state["agent_calls_used"] += spent
    epic["agent_calls"] = epic.get("agent_calls", 0) + spent
    pipe_status = pipe.get("status")
    if pipe_status == "passed":
        try:
            committed = commit_all(Path(epic["worktree"]), f"autopilot: {epic['id']} {epic['title']}",
                                   config["run"]["sync_paths"])
        except GitError as exc:
            epic.update(status="escalated", reason=f"commit failed (hooks?): {exc}", finished_at=now_iso())
            log(root, "escalated", epic=epic["id"], reason=epic["reason"])
            return
        epic["status"] = "passed"
        log(root, "passed", epic=epic["id"], iterations=epic["iterations"], committed=committed)
        merged, reason = merge_epic(root, state, epic, config)
        epic["status"] = "merged" if merged else "escalated"
        epic["reason"] = reason
        epic["finished_at"] = now_iso()
        extra: dict[str, Any] = {}
        if merged:
            try:
                extra["summary"] = epic_summary(root, state, epic)
            except (OSError, ValueError, KeyError) as exc:
                extra["summary_error"] = str(exc)[:200]
        log(root, epic["status"], epic=epic["id"], reason=reason, **extra)
        return
    if pipe_status == "awaiting-human":
        # Only this developer waits; the slot frees and the rest of the team continues.
        epic.update(status="awaiting-human", reason=pipe.get("reason", ""))
        log(root, "question", epic=epic["id"], reason=epic["reason"])
        return
    detail = outcome.get("detail") or ""
    if pipe_status in ("failed", "escalated"):
        kind, reason = f"gate-{pipe_status}", pipe.get("reason", "")
    elif outcome.get("timed_out"):
        kind, reason = "timeout", f"pipe timeout ({config['pipe']['timeout_minutes']} min)"
    elif outcome.get("run_status") == "paused":
        kind, reason = "paused", "pipe workflow paused for input"
    else:
        error = outcome.get("error") or "pipe exited without a gate decision"
        kind = conductor.classify(error, detail)
        reason = (f"step {outcome['step']} failed: {error}" if outcome.get("step") else error)
        if kind == "quota" and quota_streak:
            epic["quota_waits"] = quota_streak
    _open_triage(root, epic, kind, reason, detail, outcome.get("step") or "")


def _open_triage(root: Path, epic: dict[str, Any], kind: str, reason: str, detail: str, step: str) -> None:
    """A failed attempt waits for the conductor's decision; its dependents wait too."""
    reason, detail = mask_secrets(reason), mask_secrets(detail)  # stored in log.jsonl and the triage file
    if kind == "timeout":
        epic["timeouts"] = epic.get("timeouts", 0) + 1  # the policy retries a timeout once
    record = {"attempt": epic["attempts"], "kind": kind, "step": step, "reason": reason, "since": time.time()}
    epic.update(status="triage", reason=reason, triage=record)
    conductor.open_triage(root, epic, {**record, "detail": detail})
    log(root, "attempt-failed", epic=epic["id"], attempt=epic["attempts"], kind=kind, step=step, reason=reason,
        detail=detail)


def _reopen_pipe(epic: dict[str, Any], config: dict[str, Any], why: str) -> bool:
    """Re-open an ended pipe with a fresh iteration allowance. True when a pipe exists."""
    pipe_file = Path(epic["worktree"]) / ".specify" / "autopilot" / "pipes" / Path(epic["feature_dir"]).name / "pipe.json"
    pipe = read_json(pipe_file)
    if pipe and pipe.get("status") in LOOP_END:
        # The marker stops stuck-detection comparing against old failures.
        pipe.update(status="running", reason=why, max_iterations=pipe["iteration"] + config["pipe"]["max_iterations"])
        pipe.setdefault("history", []).append({"reset": True, "at": now_iso()})
        write_json(pipe_file, pipe)
    return pipe is not None


def _decide_triage(root: Path, state: dict[str, Any], config: dict[str, Any], now: float | None = None) -> bool:
    """Apply the conductor's decision on each failed attempt, or the fixed policy when none comes.

    True when an epic left triage.
    """
    now = time.time() if now is None else now
    changed = False
    for epic in state["epics"].values():
        if epic["status"] != "triage":
            continue
        record = epic.get("triage") or {}
        decision = conductor.take_decision(root, epic["id"], record.get("attempt", epic["attempts"]))
        if decision is None and record.get("kind") == "quota":
            # Mechanical: wait for the reset. A decision the conductor already made still wins.
            changed |= _wait_for_quota(root, epic, record, config, now)
            continue
        if decision is None:
            waited = now - float(record.get("since", now))
            if conductor.is_live(root, now) and waited < config["conductor"]["decide_minutes"] * 60:
                continue  # the conductor session is open: let it decide
            action, note = conductor.policy(record.get("kind", "infra"), epic["attempts"], config["pipe"]["max_attempts"],
                                            epic.get("timeouts", 0))
            decision = {"action": action, "note": note, "by": "policy"}
        action, note, by = decision["action"], decision.get("note", ""), decision.get("by", "conductor")
        if action == "retry" and epic["attempts"] >= config["pipe"]["max_attempts"]:
            action, note = "give-up", f"{note} (no attempts left: pipe.max_attempts is {config['pipe']['max_attempts']})"
        conductor.close_triage(root, epic["id"])
        epic.pop("triage", None)
        changed = True
        if action == "retry":
            # A new workflow run from the first missing artifact: resuming would replay the failed step as it was.
            epic.update(status="pending", reason=f"retrying: {note}", fresh_build=True)
            _reopen_pipe(epic, config, "retried by the conductor")
            log(root, "retry", epic=epic["id"], attempt=epic["attempts"] + 1, by=by, note=note)
            continue
        status = "failed" if action == "give-up" else "escalated"
        epic.update(status=status, reason=f"{epic.get('reason', '')}; {note}".strip("; "), finished_at=now_iso())
        log(root, status, epic=epic["id"], reason=epic["reason"], by=by, note=note)
    return changed


def _wait_for_quota(root: Path, epic: dict[str, Any], record: dict[str, Any], config: dict[str, Any],
                    now: float) -> bool:
    """The agent hit its usage limit: wait for the reset, then resume. Not a failed attempt."""
    waits = int(epic.get("quota_waits", 0))
    detail = conductor.triage_detail(root, epic["id"])
    conductor.close_triage(root, epic["id"])
    epic.pop("triage", None)
    if waits >= config["pipe"]["max_quota_waits"]:
        note = (f"the agent hit its usage limit {waits + 1} times in a row; check the plan's limits, "
                "then reset the epic")
        epic.update(status="escalated", reason=f"{epic.get('reason', '')}; {note}".strip("; "), finished_at=now_iso())
        log(root, "escalated", epic=epic["id"], reason=epic["reason"], by="policy", note=note)
        return True
    resume = conductor.quota_resume_at(f"{record.get('reason', '')}\n{detail}", now,
                                       config["pipe"]["quota_wait_minutes"])
    # The failed step resumes as it was; the attempt it used is given back.
    epic.update(status="pending", reason="waiting for the agent's usage limit to reset", not_before=resume,
                quota_waits=waits + 1, attempts=max(0, epic["attempts"] - 1))
    until = datetime.fromtimestamp(resume, timezone.utc)
    log(root, "quota-wait", epic=epic["id"], until=until.isoformat(timespec="minutes"),
        until_hm=until.strftime("%H:%M UTC"), waits=waits + 1)
    return True


def epic_summary(root: Path, state: dict[str, Any], epic: dict[str, Any]) -> list[str]:
    """The developer's last word on a merged epic: at most 5 short lines, the detail in a report file."""
    feature = Path(epic["worktree"]) / epic["feature_dir"]
    done, total = progress.task_counts(feature / "tasks.md")
    pipe = _pipe_state(epic) or {}
    history = pipe.get("history") or []
    loops = int(pipe.get("iteration") or epic.get("iterations") or 0)
    findings = sum(int((h.get("review") or {}).get("blocking", 0) or 0) for h in history)
    decisions = team.decisions_for(root, epic["id"])
    by_owner = sum(1 for d in decisions if d.get("decided_by") in ("product owner", "owner"))
    report_dir = ensure_state_dir(root) / "reports" / run_id(state)
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"{epic['id']}.md"
    lines = [f"# {epic['id']} · {epic['title']}", "", f"- Branch: `{epic['branch']}`",
             f"- Merged: `{str(epic.get('merged_commit') or '')[:12]}`", f"- Tasks: {done} of {total} done",
             f"- Attempts: {epic['attempts']}, build loops: {loops}", "", "## Gate and review, loop by loop", ""]
    for entry in history:
        review = entry.get("review") or {}
        gate_word = "green" if entry.get("checks_passed") else "red"
        review_word = (f", review: {review.get('blocking', 0)} blocking of {review.get('findings', 0)} findings"
                       if review.get("valid") else "")
        lines.append(f"- Loop {entry.get('iteration', '?')}: gate {gate_word}{review_word}")
    lines += ["", "## Decisions", ""]
    lines += [f"- **{d['id']}** ({d.get('decided_by', 'conductor')}): {d.get('question', '')} → {d.get('answer', '')}"
              for d in decisions] or ["- none"]
    report_path.write_text(mask_secrets("\n".join(lines)) + "\n", encoding="utf-8")
    shown = report_path.relative_to(root)
    review = f"review: {findings} findings fixed" if findings else "review: passed first time"
    summary = [
        f"🎉 {epic['id']} merged: {epic['title']}",
        f"Built: {done} of {total} tasks" if total else "Built: see the report",
        f"Checks: gate green on loop {max(loops, 1)} · {review}",
        f"Decisions: {len(decisions)} ({by_owner} by the owner)",
        f"Detail: `{shown}` · branch `{epic['branch']}`",
    ]
    return [progress.line(mask_secrets(text), 160) for text in summary]


# ── status, report, land, reset ──────────────────────────────────────────────


def run_status(root: Path) -> dict[str, Any]:
    """Everything an agent needs to decide the next step, in one call."""
    state = read_json(ensure_state_dir(root) / "state.json")
    owner = drive_owner(root)
    if state is None:
        has_plan = (root / ".specify" / "autopilot" / "epics.json").is_file()
        return {"stage": "planned-unchecked" if has_plan else "no-plan", "drive_running": False}
    summary = status_summary(state)
    questions = human_questions(root)
    halted = state.get("halted", "")
    # A halt whose cause was lifted (the stop request withdrawn) is not an ending.
    halt_stands = bool(halted) and not (halted == STOP_REASON and not stop_file(root).exists())
    plan_verdict = approval(root, state, "plan")
    land_verdict = approval(root, state, "land")
    if state.get("landed_commit"):
        stage = "landed"
    elif land_verdict and land_verdict.get("verdict") == "rejected":
        stage = "land-rejected"
    elif plan_verdict and plan_verdict.get("verdict") == "rejected":
        stage = "plan-rejected"
    elif owner is not None:
        stage = "driving"
    elif questions:
        stage = "awaiting-human"
    elif summary["finished"] or halt_stands:
        stage = "awaiting-land" if summary["counts"].get("merged") else "finished-nothing-merged"
    elif state["started_at"] is None:
        stage = "awaiting-plan-approval" if not plan_verdict else "interrupted"
    else:
        stage = "interrupted"  # started, not finished, no live drive
    log_path = root / ".specify" / "autopilot" / "log.jsonl"
    recent = log_path.read_text(encoding="utf-8").splitlines()[-15:] if log_path.is_file() else []
    return {
        "stage": stage,
        "run_id": run_id(state),
        "approvals": {gate: approval(root, state, gate) for gate in GATES},
        "drive_running": owner is not None,
        "drive_pid": owner["pid"] if owner else None,
        "stop_requested": stop_file(root).exists(),
        "questions_for_human": questions,
        # The conductor's work: failed attempts to decide on, developer questions to answer.
        "triage": [{k: v for k, v in t.items() if k != "detail"} for t in conductor.triage_items(root, state)],
        # Only epics at work: a failed or merged epic's leftover question never gets an answer.
        "questions_for_conductor": [q for q in conductor.open_questions(checkouts(root))
                                    if q["epic"] is None or state["epics"].get(q["epic"], {}).get("status") == "running"],
        "conductor_live": conductor.is_live(root),
        **summary,
        "recent_events": [_brief(json.loads(line)) for line in recent if line.strip()],
        "chat": _chat_health(root),
    }


def _brief(event: Any) -> Any:
    return {k: v for k, v in event.items() if k != "detail"} if isinstance(event, dict) else event


def watch(root: Path, timeout: float = 540, poll: float = 15) -> dict[str, Any]:
    """The conductor's loop step: keep the session marked open, return when something needs it.

    Returns at once when a failed attempt waits for a decision, a developer
    question waits for an answer, a question waits for the product owner, or the
    stage is no longer ``driving``; otherwise after ``timeout`` seconds with the
    events since the last look.
    """
    deadline = time.time() + timeout
    while True:
        conductor.heartbeat(root)
        status = run_status(root)
        # Only what still waits on the conductor: not a decided triage item, not an owner question already shown.
        undecided = [t for t in status.get("triage", []) if not t.get("decided")]
        owner_ids = {q["id"] for q in status.get("questions_for_human", [])}
        new_owner = owner_ids - conductor.seen_owner_questions(root)
        # The product owner's messages for the conductor (a mention of it, or its run thread).
        from .tools import mark_read

        said = mark_read(root, "conductor", chat.thread_keys(root))
        needs = bool(undecided or status.get("questions_for_conductor") or new_owner or said)
        if needs or status["stage"] != "driving" or time.time() >= deadline:
            conductor.mark_owner_questions_seen(root, owner_ids)
            events = conductor.new_events(root)
            state = read_json_lenient(ensure_state_dir(root) / "state.json")
            return {
                "stage": status["stage"], "run_id": status.get("run_id"),
                "needs_you": needs,
                # With the developer's own explanation (``detail``): what the conductor diagnoses from.
                "triage": conductor.triage_items(root, state if isinstance(state, dict) else None),
                "questions_for_conductor": status.get("questions_for_conductor", []),
                "questions_for_human": status.get("questions_for_human", []),
                # Answer each in its thread: `chat reply --to <id> "<text>"` (short), and act on it.
                "owner_messages": said,
                "counts": status.get("counts", {}),
                "events": events,  # at most 40; the rest come with the next call
                "next": "decide each triage item, answer each question, reply to each owner message, "
                        "then run `conductor watch` again"
                        if needs else ("run `conductor watch` again" if status["stage"] == "driving"
                                       else "the drive is not running: act on the stage (run Step 1)"),
            }
        time.sleep(min(poll, max(0.0, deadline - time.time())))


def _chat_health(root: Path) -> dict[str, Any]:
    try:
        return chat.health(root, load_config(root))
    except ConfigError as exc:
        return {"error": str(exc)}


def status_summary(state: dict[str, Any]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for epic in state["epics"].values():
        counts[epic["status"]] = counts.get(epic["status"], 0) + 1
    return {
        "counts": counts,
        "agent_calls_used": state["agent_calls_used"],
        "halted": state.get("halted", ""),
        "epics": [
            {k: state["epics"][i][k] for k in ("id", "status", "feature_dir", "branch", "iterations", "reason")}
            for i in state["order"]
        ],
        "finished": all(e["status"] in FINAL for e in state["epics"].values()),
    }


def report(root: Path, config: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    state = load_state(root)
    summary = status_summary(state)
    merged = [e for e in summary["epics"] if e["status"] == "merged"]
    lines = [
        "# Autopilot run report",
        "",
        f"Base `{state['base_branch']}` · integration `{state['integration_branch']}` · "
        f"agent calls used ≈ {state['agent_calls_used']} / {config['run']['max_agent_calls']}",
        "",
    ]
    if summary["halted"]:
        lines += [f"> Halted early: {summary['halted']}", ""]
    lines += ["| Epic | Status | Iterations | Feature dir | Branch | Note |", "| --- | --- | --- | --- | --- | --- |"]
    for epic in summary["epics"]:
        lines.append(
            f"| {epic['id']} | **{epic['status']}** | {epic['iterations']} | `{epic['feature_dir']}` | "
            f"`{epic['branch']}` | {epic['reason'].replace('|', '/')[:200]} |"
        )
    lines += ["", "## Final merge", ""]
    if merged:
        lines.append(
            f"Approving merges `{state['integration_branch']}` ({len(merged)} epic(s)) into `{state['base_branch']}` "
            "with a merge commit. Inspect it first with "
            f"`git log --oneline {state['base_branch']}..{state['integration_branch']}`."
        )
    else:
        lines.append("No epic merged, so there is nothing to land. Reject to end the run.")
    questions = human_questions(root)
    if questions:
        lines += ["", "## Questions for the product owner", "",
                  "These developers wait for a product decision; the rest of the team continued. Answer each "
                  "(`autopilot.py answer <id> --text ...`, or `/speckit.autopilot.run` in chat), then drive again.", ""]
        for question in questions:
            options = "; ".join(question["options"]) or "open"
            lines.append(f"- **{question['id']}** ({question['epic']}): {question['question']} Options: {options}. "
                         f"Lead recommends: {question['lead_recommendation'] or '—'}.")
    stuck = [e for e in summary["epics"] if e["status"] in ("failed", "escalated", "blocked")]
    if stuck:
        lines += [
            "",
            "## Needs a human",
            "",
            "Each pipe's worktree, gate reports (`.specify/autopilot/pipes/<feature>/gate-N.md`) and reviews are kept. "
            "After fixing the cause, `autopilot.py reset <EPIC>` puts an epic (and the epics it blocked) back to "
            "pending and `autopilot.py drive` continues the run.",
            "",
        ]
        for epic in stuck:
            lines.append(f"- **{epic['id']}** ({epic['status']}): {epic['reason']}")
    path = ensure_state_dir(root) / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0, {**summary, "report": str(path.relative_to(root))}


def land(root: Path, config: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Merge the integration branch into the base branch, after the product owner approved.

    When the base branch moved since the run started, the combination of its new
    tip and the integration branch never passed any gate: it is merged and
    verified in a scratch worktree first, and the base branch only fast-forwards
    to that verified commit.
    """
    state = load_state(root)
    if not approved(root, state, "land"):
        return 1, {"landed": False, "reason": f"the final merge of run {run_id(state)} is not approved; the product "
                   f"owner approves it with `autopilot.py approve land` (or `approve land {run_id(state)}` in chat)"}
    if drive_owner(root) is not None:
        return 1, {"landed": False, "reason": "a drive is still running"}
    merged = [e for e in state["epics"].values() if e["status"] == "merged"]
    if not merged:
        return 0, {"landed": False, "reason": "no merged epics"}
    current = git(root, "branch", "--show-current")
    if current != state["base_branch"]:
        return 1, {"landed": False, "reason": f"check out {state['base_branch']} first (on {current or 'detached HEAD'})"}
    # Untracked Spec Kit / agent setup is fine here too; git itself refuses real overwrites.
    dirty = dirty_paths(root, config["run"]["sync_paths"])
    if dirty:
        return 1, {"landed": False, "reason": "working tree has uncommitted changes: " + ", ".join(dirty[:5])}
    message = f"autopilot: land run {run_id(state)}, {len(merged)} epic(s): " + ", ".join(e["id"] for e in merged)
    base_tip = git(root, "rev-parse", "HEAD")
    integration = state["integration_branch"]
    if git_ok(root, "merge-base", "--is-ancestor", base_tip, integration):
        # The base has not moved past what the integration branch was verified on.
        if not git_ok(root, *identity_args(root), "merge", "--no-ff", "-m", message, integration):
            git(root, "merge", "--abort", check=False)
            return 1, {"landed": False, "reason": f"merge of {integration} failed; merge it by hand"}
    else:
        candidate, problem = _verified_candidate(root, state, config, base_tip, message)
        if candidate is None:
            return 1, {"landed": False, "reason": problem}
        if not git_ok(root, "merge", "--ff-only", candidate):
            return 1, {"landed": False, "reason": f"{state['base_branch']} moved again during verification; land again"}
    state["landed_commit"] = git(root, "rev-parse", "HEAD")
    save_state(root, state)
    log(root, "landed", run=run_id(state), commit=state["landed_commit"])
    # The team journal is not committed: it stays local (see STATE_GITIGNORE).
    return 0, {"landed": True, "commit": state["landed_commit"], "epics": [e["id"] for e in merged]}


def _verified_candidate(
    root: Path, state: dict[str, Any], config: dict[str, Any], base_tip: str, message: str
) -> tuple[str | None, str]:
    """Merge integration into the moved base in a scratch worktree and run every check there."""
    scratch = Path(state["worktree_root"]) / "_land"
    if scratch.exists():
        git(root, "worktree", "remove", "--force", str(scratch), check=False)
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-q", "--detach", str(scratch), base_tip)
    try:
        if not git_ok(scratch, *identity_args(scratch), "merge", "--no-ff", "-m", message, state["integration_branch"]):
            return None, (f"{state['base_branch']} moved since the run started and merging "
                          f"{state['integration_branch']} into it conflicts; merge it by hand")
        _initialise_worktree(root, scratch, config, "land")
        failing = [f"{r['name']}: {r['summary']}" for r in checks_only(scratch, config, None) if not r["passed"]]
        if failing:
            return None, (f"{state['base_branch']} moved since the run started and the combined tree fails the "
                          "gate checks: " + "; ".join(failing))
        return git(scratch, "rev-parse", "HEAD"), ""
    finally:
        git(root, "worktree", "remove", "--force", str(scratch), check=False)


# ── gate 2 without the owner: a verified merge (design/team-chat-v2.md §7a) ─────

DEPENDENCY_FILES = ("pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt", "requirements*.in", "Pipfile",
                    "Pipfile.lock", "poetry.lock", "uv.lock", "package.json", "package-lock.json", "yarn.lock",
                    "pnpm-lock.yaml", "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "Gemfile", "Gemfile.lock",
                    "composer.json", "composer.lock", "pom.xml", "build.gradle", "build.gradle.kts")
OWNER_ONLY_DEFAULTS = ("migrations/*", "*/migrations/*", "*.sql", "*openapi*.yaml", "*openapi*.yml",
                       "*openapi*.json", "*.proto", "*schema*.json")
FINAL_REVIEW = "final-review.json"


def owner_only_changes(root: Path, state: dict[str, Any], config: dict[str, Any]) -> list[str]:
    """What in the run's whole change only the product owner may accept: new dependencies,
    deleted files, public interfaces and schemas."""
    import fnmatch

    span = f"{state['base_commit']}...{state['integration_branch']}"
    patterns = [*OWNER_ONLY_DEFAULTS, *config["run"].get("owner_only_paths", [])]
    reasons: list[str] = []
    for line in git(root, "diff", "--name-status", "--no-renames", span).splitlines():
        status, _, path = line.partition("\t")
        name = path.rsplit("/", 1)[-1]
        if status.startswith("D"):
            reasons.append(f"deletes {path}")
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in DEPENDENCY_FILES):
            added = [l for l in git(root, "diff", span, "--", path).splitlines()
                     if l.startswith("+") and not l.startswith("+++") and l[1:].strip()]
            if added:
                reasons.append(f"changes dependencies in {path}")
            continue
        if any(fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern) for pattern in patterns):
            reasons.append(f"changes {path} (a public interface or schema)")
    return reasons


def record_final_review(root: Path, verdict: str, summary: str) -> tuple[int, dict[str, Any]]:
    """The conductor's review of the whole integration diff against the specs (condition 4)."""
    if verdict not in ("pass", "fail"):
        return 1, {"ok": False, "error": "the verdict is pass or fail"}
    if not summary.strip():
        return 1, {"ok": False, "error": "say what you checked: --summary"}
    state = load_state(root)
    data = {"run_id": run_id(state), "verdict": verdict, "summary": mask_secrets(summary.strip())[:2000],
            "integration_head": git(root, "rev-parse", state["integration_branch"]), "by": "conductor", "at": now_iso()}
    write_json(ensure_state_dir(root) / FINAL_REVIEW, data)
    log(root, "final-review", run=data["run_id"], verdict=verdict)
    return 0, {"ok": True, **data}


def verification_problems(root: Path, state: dict[str, Any], config: dict[str, Any]) -> list[str]:
    """Why the final merge is not verified (empty: it is). Checked by the engine, not taken on an agent's word."""
    problems: list[str] = []
    for epic in state["epics"].values():
        if epic["status"] != "merged":
            problems.append(f"{epic['id']} is {epic['status']}, not merged")
            continue
        pipe = _pipe_state(epic) or {}
        last = (pipe.get("history") or [{}])[-1]
        if pipe.get("status") != "passed" or not last.get("checks_passed"):
            problems.append(f"{epic['id']} has no passing gate on record")
        elif config["gate"].get("require_review", True) and ((last.get("review") or {}).get("blocking", 1) != 0
                                                              or not (last.get("review") or {}).get("valid")):
            problems.append(f"{epic['id']} has no passing review on record")
    if human_questions(root):
        problems.append("a question waits for the product owner")
    if conductor.open_questions(checkouts(root)):
        problems.append("a developer question is unanswered")
    final = read_json_lenient(ensure_state_dir(root) / FINAL_REVIEW, {}) or {}
    head = git(root, "rev-parse", state["integration_branch"])
    if final.get("run_id") != run_id(state) or final.get("verdict") != "pass":
        problems.append("the conductor's final review of the whole change has not passed")
    elif final.get("integration_head") != head:
        problems.append("the integration branch changed after the final review")
    problems += owner_only_changes(root, state, config)
    return problems


def verified_land(root: Path, config: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Gate 2 without the owner (``run.land_approval: verified``): land only when every condition holds."""
    if config["run"].get("land_approval") != "verified":
        return 1, {"landed": False, "reason": "run.land_approval is owner: the product owner approves the final merge"}
    state = load_state(root)
    if run_status(root)["stage"] != "awaiting-land":
        return 1, {"landed": False, "reason": f"the final merge is not open (stage: {run_status(root)['stage']})"}
    if approval(root, state, "land"):
        return 1, {"landed": False, "reason": "the product owner already decided on the final merge"}
    problems = verification_problems(root, state, config)
    if problems:
        log(root, "land-needs-owner", run=run_id(state), reasons=problems[:6])
        return 1, {"landed": False, "verified": False, "needs_owner": problems}
    evidence = {"final_review": read_json_lenient(ensure_state_dir(root) / FINAL_REVIEW, {}),
                "epics": [e["id"] for e in state["epics"].values()], "owner_only_changes": []}
    data = read_json_lenient(_approvals_path(root), {}) or {}
    if not isinstance(data, dict) or data.get("run_id") != run_id(state):
        data = {"run_id": run_id(state)}
    data["land"] = {"verdict": "approved", "by": "conductor (verified)", "via": "verified", "note": "",
                    "evidence": evidence, "at": now_iso()}
    write_json(_approvals_path(root), data)
    log(root, "approved", gate="land", run=run_id(state), via="verified")
    code, out = land(root, config)
    if code != 0 or not out.get("landed"):
        # Never leave a standing approval behind: a later plain `land` would merge unverified work.
        data = read_json_lenient(_approvals_path(root), {}) or {}
        if isinstance(data, dict) and (data.get("land") or {}).get("via") == "verified":
            data.pop("land", None)
            write_json(_approvals_path(root), data)
        log(root, "land-needs-owner", run=run_id(state), reasons=[f"verified, but landing failed: {out.get('reason')}"])
    return code, {**out, "verified": True}


ARCHIVED = ("state.json", "epics.json", "epics.md", "program.md", "dag.md", "report.md", "approvals.json",
            "log.jsonl", "run-config.json", FINAL_REVIEW)


def new_run(root: Path) -> tuple[int, dict[str, Any]]:
    """Archive a finished run so the next one is planned from scratch (fresh epics and handbook).

    The decision log stays: product decisions outlive a run.
    """
    state_dir = ensure_state_dir(root)
    state = read_json_lenient(state_dir / "state.json")
    if not isinstance(state, dict):
        return 1, {"ok": False, "error": "no run to archive"}
    if drive_owner(root) is not None:
        return 1, {"ok": False, "error": "a drive is running"}
    stage = run_status(root)["stage"]
    if stage not in ("landed", "land-rejected", "plan-rejected", "finished-nothing-merged", "awaiting-plan-approval"):
        return 1, {"ok": False, "error": f"the current run is not finished (stage: {stage}); "
                   "finish, land or reject it first"}
    target = state_dir / "runs" / run_id(state)
    target.mkdir(parents=True, exist_ok=True)
    moved = []
    for name in ARCHIVED:
        source = state_dir / name
        if source.exists():
            os.replace(source, target / name)
            moved.append(name)
    stop_file(root).unlink(missing_ok=True)
    return 0, {"ok": True, "archived": str(target.relative_to(root)), "files": moved}


def reset_epic(root: Path, config: dict[str, Any], epic_id: str) -> tuple[int, dict[str, Any]]:
    state = load_state(root)
    if epic_id not in state["epics"]:
        return 1, {"ok": False, "reason": f"unknown epic {epic_id}"}
    if state["epics"][epic_id]["status"] == "merged":
        return 1, {"ok": False, "reason": f"{epic_id} is already merged"}
    # The epic itself plus every blocked epic downstream of it.
    targets = [epic_id]
    for candidate in state["order"]:
        epic = state["epics"][candidate]
        if epic["status"] == "blocked" and any(dep in targets for dep in epic["depends_on"]):
            targets.append(candidate)
    for target in targets:
        epic = state["epics"][target]
        has_pipe = _reopen_pipe(epic, config, "reset by human")
        conductor.close_triage(root, target)
        epic.pop("triage", None)
        epic.pop("timeouts", None)
        epic.pop("quota_waits", None)
        epic.pop("not_before", None)
        epic.update(status="pending", reason="reset by human", attempts=0, finished_at=None, fresh_build=has_pipe)
    reset = targets
    state.pop("halted", None)
    save_state(root, state)
    return 0, {"ok": True, "reset": reset}
