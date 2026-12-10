"""The conductor: triage after a failed attempt, the fixed policy, live decisions and answers, chat voices."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from tests.extensions.autopilot.test_autopilot_driver import _cli, _epic, _plan, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, conductor, driver
from autopilot_core.config import ConfigError, load_config
from autopilot_core.connector import Out
from autopilot_core.slack import SlackConnector

PERMISSION_DETAIL = (
    "I couldn't write the spec: this session needs approval for every file write, and none came through. "
    "The writes to specs/003-market-foundation/spec.md were all held for approval."
)


def _configure(root: Path, pipe: str = "", run: str = "", extra: str = "") -> None:
    path = root / ".specify" / "extensions" / "autopilot" / "autopilot-config.yml"
    text = path.read_text().replace("timeout_minutes: 10", "timeout_minutes: 10\n" + pipe if pipe else "timeout_minutes: 10")
    if run:
        text = text.replace("run:\n", "run:\n" + run)
    path.write_text(text + extra, encoding="utf-8")


def _state(root: Path) -> dict:
    return json.loads((root / ".specify" / "autopilot" / "state.json").read_text())


def _events(root: Path) -> list[dict]:
    return [json.loads(line) for line in (root / ".specify" / "autopilot" / "log.jsonl").read_text().splitlines()]


def _wait_for(predicate, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.05)
    raise AssertionError("condition not reached")


def _crash(detail: str = "the model API returned 529 overloaded", step: str = "plan"):
    return {"pipe": None, "exit_code": 1, "error": "Shell command exited with code 1.", "step": step, "detail": detail}


# ── the fixed policy (no conductor session open) ─────────────────────────────


def test_a_dependent_waits_while_its_dependency_is_retried(make_project):
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta", ["E1"])])
    _configure(root, pipe="  max_attempts: 2")
    _plan(root)
    seen = []

    def runner(project_root, epic, config, integration):
        seen.append((epic["id"], epic["attempts"], _state(project_root)["epics"]["E2"]["status"]))
        return _crash()

    _, summary = driver.drive(root, load_config(root), pipe_runner=runner)
    # E2 was never blocked while E1 still had an attempt left; only after E1 was given up.
    assert seen == [("E1", 1, "pending"), ("E1", 2, "pending")]
    statuses = {e["id"]: e["status"] for e in summary["epics"]}
    assert statuses == {"E1": "failed", "E2": "blocked"}
    events = _events(root)
    failed = [e for e in events if e["event"] == "attempt-failed"]
    assert [e["attempt"] for e in failed] == [1, 2] and failed[0]["step"] == "plan"
    assert "529 overloaded" in failed[0]["detail"]
    retry = next(e for e in events if e["event"] == "retry")
    assert retry["by"] == "policy" and retry["attempt"] == 2
    assert "all 2 attempts failed" in _state(root)["epics"]["E1"]["reason"]


def test_a_permission_problem_is_handed_to_the_owner_without_retrying(make_project):
    root = make_project([_epic("E1", "alpha")])
    _configure(root, pipe="  max_attempts: 3")
    _plan(root)
    attempts = []

    def runner(project_root, epic, config, integration):
        attempts.append(epic["attempts"])
        return _crash(PERMISSION_DETAIL, step="check-spec")

    _, summary = driver.drive(root, load_config(root), pipe_runner=runner)
    assert attempts == [1]
    epic = summary["epics"][0]
    assert epic["status"] == "escalated"
    assert "step check-spec failed" in epic["reason"] and "run.agent_permission_mode" in epic["reason"]
    assert next(e for e in _events(root) if e["event"] == "attempt-failed")["kind"] == "permissions"


def test_the_policy_steps_in_when_the_open_session_does_not_decide(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = load_config(root)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    epic.update(status="running", attempts=1)
    driver._open_triage(root, epic, "infra", "step plan failed: crash", "it crashed", "plan")
    conductor.heartbeat(root)
    driver._decide_triage(root, state, config)
    assert epic["status"] == "triage"  # the session is open and still has time
    later = time.time() + config["conductor"]["decide_minutes"] * 60 + 1
    driver._decide_triage(root, state, config, now=later)
    assert epic["status"] == "pending" and epic["fresh_build"] is True
    assert not (root / ".specify/autopilot/conductor/triage/E1.json").exists()


# ── the open conductor session ───────────────────────────────────────────────


def test_the_open_conductor_session_decides_and_the_team_hears_why(make_project, monkeypatch):
    monkeypatch.setattr(driver, "TRIAGE_POLL_SECONDS", 0.05)
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta", ["E1"])])
    _configure(root, pipe="  max_attempts: 3")
    _plan(root)
    conductor.heartbeat(root)
    calls = []

    def runner(project_root, epic, config, integration):
        calls.append((epic["id"], epic["attempts"], bool(epic.get("fresh_build"))))
        return _crash()

    result: dict = {}
    worker = threading.Thread(target=lambda: result.update(out=driver.drive(root, load_config(root), pipe_runner=runner)))
    worker.start()
    try:
        _wait_for(lambda: _state(root)["epics"]["E1"]["status"] == "triage")
        time.sleep(0.3)
        assert _state(root)["epics"]["E1"]["status"] == "triage", "the policy must wait for the open session"
        assert _state(root)["epics"]["E2"]["status"] == "pending"

        code, seen, _ = _cli(root, "conductor", "watch", "--timeout", "5")
        assert code == 0 and seen["needs_you"] is True
        item = seen["triage"][0]
        assert item["epic"] == "E1" and item["step"] == "plan" and "529 overloaded" in item["detail"]

        code, out, _ = _cli(root, "conductor", "decide", "E2", "retry", "--note", "x")
        assert code == 1 and "not waiting for a decision" in out["error"]
        code, out, _ = _cli(root, "conductor", "decide", "E1", "retry")
        assert code == 1 and "needs a --note" in out["error"]
        code, out, _ = _cli(root, "conductor", "say", "--epic", "E1", "--text", "Back off and retry the API calls.")
        assert code == 0
        code, out, _ = _cli(root, "conductor", "decide", "E1", "retry", "--note", "The API was overloaded; try again.")
        assert code == 0 and out["action"] == "retry"

        _wait_for(lambda: len(calls) == 2)
        assert calls[1] == ("E1", 2, True)
        _wait_for(lambda: _state(root)["epics"]["E1"]["status"] == "triage" and
                  _state(root)["epics"]["E1"]["triage"]["attempt"] == 2)
        code, out, _ = _cli(root, "conductor", "decide", "E1", "give-up", "--note", "The API stays down; stopping here.")
        assert code == 0
        worker.join(30)
    finally:
        conductor.detach(root)
        (root / ".specify" / "autopilot" / "STOP").write_text("stop")
        worker.join(30)
    assert not worker.is_alive()
    statuses = {e["id"]: e["status"] for e in result["out"][1]["epics"]}
    assert statuses == {"E1": "failed", "E2": "blocked"}
    retry = next(e for e in _events(root) if e["event"] == "retry")
    assert retry["by"] == "conductor" and retry["note"] == "The API was overloaded; try again."
    thread = chat.load_thread(root, chat.epic_thread(driver.run_id(_state(root)), "E1"))
    assert any(m["author"] == "conductor" and "Back off" in m["text"] for m in thread)


def test_a_retry_after_the_last_attempt_is_refused(make_project):
    root = make_project([_epic("E1", "alpha")])
    _configure(root, pipe="  max_attempts: 1")
    _plan(root)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    epic.update(status="running", attempts=1)
    driver._open_triage(root, epic, "infra", "crash", "", "")
    driver.save_state(root, state)
    code, out, _ = _cli(root, "conductor", "decide", "E1", "retry", "--note", "again")
    assert code == 1 and "used all 1 attempts" in out["error"]


def test_watch_marks_the_session_open_and_returns_each_owner_question_once(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    assert not conductor.is_live(root)
    question = {"id": "001-Q1", "epic": "E1", "question": "Which currency?"}
    monkeypatch.setattr(driver, "run_status", lambda r: {"stage": "driving", "run_id": "r", "triage": [],
                                                         "questions_for_conductor": [],
                                                         "questions_for_human": [question]})
    first = driver.watch(root, timeout=0.2, poll=0.05)
    assert conductor.is_live(root) and first["needs_you"] is True
    again = driver.watch(root, timeout=0.2, poll=0.05)
    assert again["needs_you"] is False  # already shown: the session is not woken for it again
    assert conductor.detach(root) == {"live": False} and not conductor.is_live(root)


# ── answering developers ─────────────────────────────────────────────────────


def _standalone_pipe(tmp_path: Path, monkeypatch) -> Path:
    from tests.extensions.autopilot import test_autopilot_team as team_tests
    from tests.extensions.autopilot.helpers import SPEC_TEMPLATE, init_repo, install_extension

    root = init_repo(tmp_path / "repo")
    install_extension(root, team_tests.CONFIG)
    feature = root / team_tests.FEATURE
    feature.mkdir(parents=True)
    (feature / "spec.md").write_text(SPEC_TEMPLATE, encoding="utf-8")
    (feature / "tasks.md").write_text("# Tasks\n\n## Phase 1: Build\n\n- [x] T001 Build\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("SPECIFY_FEATURE_DIRECTORY", team_tests.FEATURE)
    return root


def test_the_open_session_answers_a_developers_question(tmp_path, monkeypatch):
    from tests.extensions.autopilot import test_autopilot_team as team_tests
    from autopilot_core import team

    root = _standalone_pipe(tmp_path, monkeypatch)
    team_tests._ask(root, "a", "Which timestamp format?", options=["ISO", "epoch"])
    conductor.heartbeat(root)
    config = load_config(root)

    def conductor_answers(_seconds):
        out = conductor.answer([(None, root)], "003-Q1", "ISO-8601 in UTC.", "The handbook's conventions say so.",
                               "program", False, "", [])
        assert out["ok"]

    monkeypatch.setattr(team, "_sleep", conductor_answers)
    consult = team.collect(root, config, "build")
    assert consult["open"] == 0 and consult["lead_args"] == ""  # no headless conductor call
    record = team.record(root, config, "build")
    assert record["applied"] == ["003-Q1"]
    decision = json.loads((root / ".specify/autopilot/decisions/D-003-Q1.json").read_text())
    assert decision["decided_by"] == "conductor" and decision["answer"] == "ISO-8601 in UTC."


def test_no_open_session_means_no_wait(tmp_path, monkeypatch):
    from tests.extensions.autopilot import test_autopilot_team as team_tests
    from autopilot_core import team

    root = _standalone_pipe(tmp_path, monkeypatch)
    team_tests._ask(root, "a", "Which timestamp format?")
    monkeypatch.setattr(team, "_sleep", lambda s: pytest.fail("waited although no conductor session is open"))
    consult = team.collect(root, load_config(root), "build")
    assert consult["open"] == 1 and "ids=003-Q1" in consult["lead_args"]
    found = conductor.open_questions([(None, root)])
    assert [q["id"] for q in found] == ["003-Q1"]
    with pytest.raises(ValueError, match="needs --why"):
        conductor.answer([(None, root)], "003-Q1", "ISO", "", "program", True, "", [])
    out = conductor.answer([(None, root)], "003-Q1", "ISO", "", "program", True, "It changes the public API.", ["ISO", "epoch"])
    assert out["to_owner"] is True and conductor.open_questions([(None, root)]) == []


# ── permissions for unattended agents ────────────────────────────────────────


def test_agents_get_the_permission_mode(monkeypatch):
    config = {"run": {"agent_permission_mode": "auto"}}
    monkeypatch.delenv("SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS", raising=False)
    assert driver.agent_env(config) == {"SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS": "--permission-mode auto"}
    monkeypatch.setenv("SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS", "--effort high")
    assert driver.agent_env(config)["SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS"] == "--effort high --permission-mode auto"
    monkeypatch.setenv("SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS", "--permission-mode acceptEdits")
    assert driver.agent_env(config) == {}  # the operator's own choice wins
    assert driver.agent_env({"run": {"agent_permission_mode": ""}}) == {}


def test_config_defaults_and_rejects_an_unknown_permission_mode(make_project):
    root = make_project([_epic("E1", "alpha")])
    config = load_config(root)
    assert config["run"]["agent_permission_mode"] == "auto" and config["pipe"]["max_attempts"] == 3
    assert config["conductor"] == {"answer_minutes": 10, "decide_minutes": 15}
    _configure(root, run="  agent_permission_mode: yolo\n")
    with pytest.raises(ConfigError, match="agent_permission_mode"):
        load_config(root)


def test_a_failed_pipe_reports_what_the_agent_said(make_project, tmp_path, monkeypatch):
    import stat
    import sys

    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = load_config(root)
    script = tmp_path / "bin" / "explain-specify"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, pathlib\n"
        "pathlib.Path(os.environ['RECORD_TO']).write_text(os.environ.get('SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS', ''))\n"
        "print(json.dumps({'run_id': 'x', 'status': 'failed', 'current_step_id': 'check-spec',"
        " 'error': 'Shell command exited with code 1.'}))\n"
        "sys.stderr.write('Warning: this sign-in ends between 2026-12-07 and 2026-12-10.\\n'"
        " + 'I could not write the spec: this session needs approval for every file write.\\n')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    config["run"]["specify_command"] = str(script)
    record = tmp_path / "env.txt"
    monkeypatch.setenv("RECORD_TO", str(record))
    monkeypatch.delenv("SPECKIT_INTEGRATION_CLAUDE_EXTRA_ARGS", raising=False)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    driver.ensure_integration(root, state, config)
    driver.prepare_epic_worktree(root, state, epic, config)
    outcome = driver.run_pipe(root, epic, config, "")
    assert record.read_text() == "--permission-mode auto"
    assert outcome["step"] == "check-spec"
    assert outcome["detail"].startswith("I could not write the spec") and "sign-in" not in outcome["detail"]
    assert conductor.classify(outcome["error"], outcome["detail"]) == "permissions"


# ── voices in the team chat ──────────────────────────────────────────────────


def _render(root: Path, event: dict) -> list[dict]:
    return bridge_mod.render_event(root, load_config(root), driver.load_state(root), event)


def _talk(messages: list[dict]) -> list[dict]:
    """The thread's conversation, without the one-line status lines (tested in test_autopilot_progress)."""
    return [m for m in messages if not m.get("status")]


def test_developers_open_their_threads_and_report_failures_in_their_own_words(make_project):
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta", ["E1"])])
    _plan(root)
    run = driver.run_id(driver.load_state(root))

    intro = _talk(_render(root, {"event": "start", "epic": "E2", "attempt": 1}))
    assert intro[0]["author"] == "dev-E2" and intro[0]["thread"] == chat.epic_thread(run, "E2")
    assert "I'm the developer for **E2 · Epic beta**" in intro[0]["text"] and "Builds on: E1" in intro[0]["text"]

    home = str(Path.home())
    failed = _talk(_render(root, {"event": "attempt-failed", "epic": "E1", "attempt": 1, "kind": "permissions",
                                  "step": "check-spec",
                                  "reason": "step check-spec failed: Shell command exited with code 1.",
                                  "detail": f"I could not write {home}/secret/spec.md\napi_key=abc123 was set\n\n"
                                            "nothing on disk"}))
    dev, lead = failed
    assert dev["author"] == "dev-E1" and lead["author"] == "conductor" and lead["thread"] == chat.run_thread(run)
    assert "at step `check-spec`" in dev["text"] and "~/secret/spec.md" in dev["text"] and home not in dev["text"]
    assert "abc123" not in dev["text"] and "nothing on disk" in dev["text"]
    assert "trying again the same way will not help" in dev["text"]

    retry = _render(root, {"event": "retry", "epic": "E1", "attempt": 2, "by": "policy", "note": "automatic retry"})
    assert retry[0]["author"] == "conductor" and retry[0]["text"].startswith("🔁 Automatic decision")
    gave_up = _render(root, {"event": "failed", "epic": "E1", "by": "conductor", "reason": "crash",
                             "note": "The service is down; stopping."})
    # One line mentions the owner (also in the channel); the detail under it does not ping again.
    assert gave_up[0]["author"] == "conductor" and gave_up[0]["mention_owner"] is True and gave_up[0]["status"]
    assert "The service is down" in gave_up[0]["text"] and "The service is down" in gave_up[1]["text"]
    assert gave_up[1]["mention_owner"] is False
    blocked = _talk(_render(root, {"event": "blocked", "epic": "E2", "reason": "dependency did not merge: E1"}))
    assert "reset" in blocked[0]["text"] and blocked[0]["author"] == "conductor"


def test_threads_are_named_for_what_the_team_builds(make_project):
    root = make_project([_epic("E1", "alpha")])
    plan = root / ".specify" / "autopilot" / "epics.json"
    plan.write_text(json.dumps({**json.loads(plan.read_text()), "title": "Daily prices for AI agents"}))
    _plan(root)
    state = driver.load_state(root)
    assert state["title"] == "Daily prices for AI agents"
    from tests.extensions.autopilot.test_autopilot_chat import FakeApp, _enable_chat

    bridge = bridge_mod.Bridge(root, _enable_chat(root), FakeApp())
    title, status, tags = bridge.thread_header(chat.run_thread(state["run_id"]))
    assert title == "Daily prices for AI agents" and f"run {state['run_id']}" in status and "run" in tags
    title, status, _ = bridge.thread_header(chat.epic_thread(state["run_id"], "E1"))
    assert title == "E1 · Epic alpha" and state["run_id"] in status
    plan_message = _render(root, {"event": "planned", "run": state["run_id"]})[0]
    assert plan_message["author"] == "conductor" and plan_message["text"].startswith(
        f"**{state['run_id']}** · Daily prices for AI agents")
    # Without a title, the handbook's first heading names the run.
    del state["title"]
    assert driver.run_title(root, state) == "Demo Reports"


def test_slack_threads_are_started_by_their_first_speaker():
    calls = []

    def http(method, url, headers, body):
        payload = json.loads(body)
        calls.append(payload)
        return 200, {}, json.dumps({"ok": True, "ts": f"1.{len(calls)}"}).encode()

    slack = SlackConnector({"channel_id": "C0TEAM01", "owner_id": "U0OWNER1"}, "xoxb-test", http)
    slack.open_thread("E1 · Export", "🟡 in progress · run r1", ["epic"], Out("Developer E1", "I'm the developer"))
    assert calls[0]["username"] == "Developer E1" and calls[0]["icon_emoji"] == ":hammer_and_wrench:"
    slack.open_thread("Daily prices", "🟡 running", ["run"], Out("Conductor", "The plan"))
    assert calls[2]["username"] == "Conductor" and calls[2]["icon_emoji"] == ":compass:"


def test_speakers_have_names_people_understand():
    from autopilot_core.connector import display_name

    assert display_name("dev-E3") == "Developer E3" and chat.author_label("dev-E3") == "Developer E3"
    for old in ("conductor", "lead", "autopilot"):
        assert display_name(old) == "Conductor" and chat.author_label(old) == "Conductor"


def test_explanation_keeps_the_agents_words_and_drops_noise():
    text = "Warning: this sign-in ends soon\n" + "x" * 3000 + "\nthe end"
    out = driver.explanation(text, limit=100)
    assert out.startswith("…") and out.endswith("the end") and len(out) <= 101 and "sign-in" not in out


# ── review fixes ─────────────────────────────────────────────────────────────


def test_secrets_spanning_lines_are_masked_before_they_reach_the_chat(tmp_path):
    text = ("I could not finish.\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nQUJDREVGR0g=\n"
            "-----END OPENSSH PRIVATE KEY-----\npassword:\n  hunter2\nthe tests still fail")
    out = bridge_mod.public_block(tmp_path, text)
    for secret in ("b3BlbnNzaC1rZXktdjEAAAAA", "QUJDREVGR0g", "hunter2"):
        assert secret not in out
    assert out.startswith("I could not finish.") and out.endswith("the tests still fail")


def test_only_the_agents_own_permission_wording_counts():
    assert conductor.classify("x", PERMISSION_DETAIL) == "permissions"
    assert conductor.classify("x", "git fetch failed: Permission denied (publickey).") == "infra"
    assert conductor.classify("x", "request was blocked by rate limiter; the writes were blocked") == "infra"
    # Wording from early tool output, long before the agent's own last words, does not count.
    early = "this session needs approval for every file write\n" + "\n".join(f"line {i}" for i in range(40))
    assert conductor.classify("x", early) == "infra"


def test_every_conductor_command_keeps_the_session_open(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    assert not conductor.is_live(root)
    code, _, _ = _cli(root, "conductor", "say", "--text", "Looking into E1.")
    assert code == 0 and conductor.is_live(root)
    # Long enough to diagnose a failure between calls without the fixed policy stepping in.
    assert conductor.LIVE_SECONDS >= load_config(root)["conductor"]["decide_minutes"] * 60


def test_a_decision_already_applied_is_refused(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    epic.update(status="running", attempts=1)
    driver._open_triage(root, epic, "infra", "crash", "", "")
    driver.save_state(root, state)
    conductor.close_triage(root, "E1")  # the drive applied the policy; state.json not saved yet
    code, out, _ = _cli(root, "conductor", "decide", "E1", "retry", "--note", "again")
    assert code == 1 and "not waiting for a decision" in out["error"]


def test_questions_of_epics_no_longer_at_work_do_not_wake_the_conductor(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    state = driver.load_state(root)
    qdir = Path(state["epics"]["E1"]["worktree"]) / ".specify" / "autopilot" / "pipes" / "001-alpha" / "questions"
    qdir.mkdir(parents=True)
    (qdir / "001-Q1.json").write_text(json.dumps({"id": "001-Q1", "question": "Which format?"}))
    state["epics"]["E1"]["status"] = "running"
    driver.save_state(root, state)
    assert [q["id"] for q in driver.run_status(root)["questions_for_conductor"]] == ["001-Q1"]
    state["epics"]["E1"]["status"] = "escalated"
    driver.save_state(root, state)
    assert driver.run_status(root)["questions_for_conductor"] == []


def test_blocked_names_only_the_dependency_that_ended_badly(make_project):
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta"), _epic("E3", "gamma", ["E1", "E2"])])
    _plan(root)
    state = driver.load_state(root)
    state["epics"]["E1"]["status"] = "failed"
    state["epics"]["E2"]["status"] = "running"
    driver.save_state(root, state)
    text = _talk(_render(root, {"event": "blocked", "epic": "E3"}))[0]["text"]
    assert "builds on E1," in text and "E2" not in text


def test_events_beyond_one_look_wait_for_the_next(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    conductor.new_events(root, limit=1000)  # what planning logged
    for i in range(5):
        driver.log(root, "note", n=i)
    first = conductor.new_events(root, limit=3)
    second = conductor.new_events(root, limit=3)
    notes = [e.get("n") for e in first + second if e["event"] == "note"]
    assert notes == [0, 1, 2, 3, 4]


# ── fixes from the pricefeed review of v1.4.5-autopilot.5 ───────────────────


def test_a_timeout_gets_one_retry_then_goes_to_a_human():
    assert conductor.policy("timeout", 1, 3, timeouts=1)[0] == "retry"
    # The first timeout after an earlier infrastructure failure still gets its retry.
    assert conductor.policy("timeout", 2, 3, timeouts=1)[0] == "retry"
    action, note = conductor.policy("timeout", 2, 3, timeouts=2)
    assert action == "escalate" and "timed out again" in note and "pipe.timeout_minutes" in note
    action, note = conductor.policy("timeout", 1, 1, timeouts=1)
    assert action == "escalate" and "all 1 attempts used" in note


def test_the_drive_counts_timeouts(make_project):
    root = make_project([_epic("E1", "alpha")])
    _configure(root, pipe="  max_attempts: 5")
    _plan(root)
    attempts = []

    def runner(project_root, epic, config, integration):
        attempts.append(epic["attempts"])
        return {"pipe": None, "exit_code": -1, "timed_out": True, "error": "", "step": "implement", "detail": ""}

    _, summary = driver.drive(root, load_config(root), pipe_runner=runner)
    assert attempts == [1, 2]  # one retry, then a human, although 3 attempts were left
    assert summary["epics"][0]["status"] == "escalated"


def test_an_echoed_command_line_is_not_a_permission_problem():
    echo = "Error: unknown option '--bogus'\nUsage: claude -p --permission-mode auto [--permission-mode acceptEdits]"
    assert conductor.classify("crash", echo) == "infra"
    assert conductor.classify("crash", "The permission to write src/a.py was denied.") == "permissions"
    for refusal in (
        "Permission to write /home/me/proj/.worktrees/E1/specs/003-market-foundation/spec.md was denied.",
        "Claude requested permissions to write to /x/spec.md, but you haven't granted it yet.",
        "I don't have permission to write files in this session.",
        "Run again with --permission-mode acceptEdits so I can write the spec.",
    ):
        assert conductor.classify("crash", refusal) == "permissions", refusal


def test_agent_output_is_masked_before_it_is_stored(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    stderr = "Warning: this sign-in ends soon\nfailed with api_key=FAKE-KEY-123\npassword:\n  FAKE-PASS-456\n"
    detail = driver.explanation(stderr)
    assert "FAKE-KEY-123" not in detail and "FAKE-PASS-456" not in detail
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    epic.update(status="running", attempts=1)
    driver._open_triage(root, epic, "infra", "step plan failed: token=FAKE-TOK-789", "raw secret=FAKE-SEC-000", "plan")
    stored = (root / ".specify/autopilot/conductor/triage/E1.json").read_text()
    stored += (root / ".specify/autopilot/log.jsonl").read_text()
    for secret in ("FAKE-TOK-789", "FAKE-SEC-000"):
        assert secret not in stored


def test_a_cut_error_never_keeps_the_rest_of_a_secret(make_project, tmp_path, monkeypatch):
    import stat
    import sys

    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = load_config(root)
    script = tmp_path / "bin" / "noisy-specify"
    # No JSON result: the error falls back to the end of stderr, cut to 500 characters.
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('x' * 600 + ' api_key=' + 'S' * 490)\n"
                      "sys.exit(1)\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    config["run"]["specify_command"] = str(script)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    driver.ensure_integration(root, state, config)
    driver.prepare_epic_worktree(root, state, epic, config)
    outcome = driver.run_pipe(root, epic, config, "")
    assert "S" * 20 not in outcome["error"] and "S" * 20 not in outcome["detail"]


def test_stored_explanations_stay_readable():
    from autopilot_core.util import mask_secrets

    prose = "Run the basic acceptance-criteria check; tokenizer: broken"
    assert mask_secrets(prose) == prose
    assert mask_secrets("Authorization: Basic dXNlcjpwYXNzd29yZA==") == "Authorization: *** ***"
    assert mask_secrets("GITHUB_TOKEN_VALUE=abc123") == "GITHUB_TOKEN_VALUE=***"
