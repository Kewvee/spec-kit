"""Team chat v2, step 5: approvals in the owner's own words, and gate 2 without the owner when verified.

design/team-chat-v2.md §7 and §7a.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.extensions.autopilot.helpers import git, init_repo
from tests.extensions.autopilot.test_autopilot_chat import _bridge
from tests.extensions.autopilot.test_autopilot_driver import _cli, _epic, _plan, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, conductor, driver
from autopilot_core.config import ConfigError, load_config


def _verified(root: Path) -> None:
    path = root / ".specify/extensions/autopilot/autopilot-config.yml"
    path.write_text(path.read_text().replace("run:\n", "run:\n  land_approval: verified\n", 1), encoding="utf-8")


def _owner_note(app, bridge, ref: str, text: str) -> str:
    app.say(ref, text)
    bridge.tick()
    run_key = next(k for k in bridge.state["threads"] if k.startswith("run-"))
    return [m for m in chat.load_thread(bridge.root, run_key) if m["author"] == "owner"][-1]["id"]


# ── approvals in the owner's own words (§7) ──────────────────────────────────


def test_a_free_form_approval_rests_on_the_owners_own_message(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    message_id = _owner_note(app, bridge, ref, "Looks good, go ahead.")
    code, out, _ = _cli(root, "approve", "plan", "--evidence", message_id, "--no-act")
    assert code == 0 and out["verdict"] == "approved"
    record = json.loads((root / ".specify/autopilot/approvals.json").read_text())["plan"]
    assert record["evidence"]["text"] == "Looks good, go ahead." and "free-form" in record["via"]


def test_evidence_that_is_not_the_owners_word_is_refused(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    key = chat.run_thread(run)
    early = chat.post(root, key, "owner", "approve whatever comes", kind="note",
                      origin={"provider": "slack", "ref": "1.0"})
    bridge, app = _bridge(root)
    bridge.state["replay_confirmed"] = True
    bridge.tick()  # the plan is posted after that message
    agent = chat.post(root, key, "conductor", "The owner approves.", kind="note")
    peer = chat.post(root, key, "owner", "approved (typed by someone else's tool)", kind="note")  # no chat origin
    for message_id, why in ((early["id"], "before the plan"), (agent["id"], "only a message the product owner"),
                            (peer["id"], "only a message the product owner"), ("nope", "not in this run's thread")):
        code, out, _ = _cli(root, "approve", "plan", "--evidence", message_id, "--no-act")
        assert code == 1 and why in out["error"], (message_id, out)
    assert driver.run_status(root)["stage"] == "awaiting-plan-approval"


def test_one_message_backs_one_verdict(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    message_id = _owner_note(app, bridge, ref, "ship it")
    state = driver.load_state(root)
    problem, _ = driver._evidence_problem(root, state, "plan", message_id, {"plan": {"evidence": {"id": message_id}}})
    assert "already used" in problem


def test_without_a_conductor_the_bridge_says_how_to_decide(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    app.say(ref, "Sure, let's do it")
    bridge.tick()
    assert f"`approve plan {run}`" in app.threads[ref]["messages"][-1].text
    assert driver.run_status(root)["stage"] == "awaiting-plan-approval"  # nothing recorded on its own


# ── gate 2 without the owner, when verified (§7a) ────────────────────────────


def test_the_default_still_needs_the_owner(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    assert _cli(root, "drive")[0] == 0
    code, out, _ = _cli(root, "land", "--verified")
    assert code == 1 and "land_approval is owner" in out["reason"]
    assert driver.run_status(root)["stage"] == "awaiting-land"


def test_a_verified_run_lands_after_the_final_review(make_project):
    root = make_project([_epic("E1", "alpha")])
    _verified(root)
    _plan(root)
    code, summary, _ = _cli(root, "drive")
    # The drive itself asks for the conductor's review of the whole change first.
    assert summary["land"]["landed"] is False
    assert any("final review" in r for r in summary["land"]["needs_owner"])
    events = [json.loads(line) for line in (root / ".specify/autopilot/log.jsonl").read_text().splitlines()]
    needs = next(e for e in events if e["event"] == "land-needs-owner")
    lines = bridge_mod.render_event(root, load_config(root), driver.load_state(root), needs)
    assert lines[0]["mention_owner"] and lines[0]["text"].startswith("🛑 Merge into main needs you:")
    code, out, _ = _cli(root, "final-review", "--verdict", "pass", "--summary", "All E1 scenarios met; nothing else.")
    assert code == 0
    code, out, _ = _cli(root, "land", "--verified")
    assert code == 0 and out["landed"] is True and out["verified"] is True
    record = json.loads((root / ".specify/autopilot/approvals.json").read_text())["land"]
    assert record["by"] == "conductor (verified)" and record["evidence"]["final_review"]["verdict"] == "pass"


def test_a_final_review_of_an_older_head_does_not_count(make_project):
    root = make_project([_epic("E1", "alpha")])
    _verified(root)
    _plan(root)
    _cli(root, "drive")
    _cli(root, "final-review", "--verdict", "pass", "--summary", "checked")
    state = driver.load_state(root)
    integration = Path(state["integration_worktree"])
    (integration / "late.txt").write_text("changed after the review\n", encoding="utf-8")
    git(integration, "add", "late.txt")
    git(integration, "commit", "-q", "-m", "late change")
    problems = driver.verification_problems(root, driver.load_state(root), load_config(root))
    assert "the integration branch changed after the final review" in problems


def test_owner_only_changes_are_found_in_the_whole_change(tmp_path):
    repo = init_repo(tmp_path / "repo")
    (repo / "requirements.txt").write_text("requests==2.0\n", encoding="utf-8")
    (repo / "old.py").write_text("x = 1\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "integration")
    (repo / "requirements.txt").write_text("requests==2.0\nhttpx==0.27\n", encoding="utf-8")
    (repo / "old.py").unlink()
    (repo / "db" / "migrations").mkdir(parents=True)
    (repo / "db" / "migrations" / "001_alerts.sql").write_text("create table alerts();\n", encoding="utf-8")
    (repo / "api").mkdir()
    (repo / "api" / "public.py").write_text("def get(): ...\n", encoding="utf-8")
    (repo / "src.py").write_text("print('fine')\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "work")
    state = {"base_commit": base, "integration_branch": "integration"}
    config = {"run": {"owner_only_paths": ["api/*"]}}
    reasons = driver.owner_only_changes(repo, state, config)
    assert sorted(reasons) == sorted([
        "changes dependencies in requirements.txt", "deletes old.py",
        "changes db/migrations/001_alerts.sql (a public interface or schema)",
        "changes api/public.py (a public interface or schema)",
    ])


def test_a_live_conductor_does_the_final_review_itself(make_project):
    root = make_project([_epic("E1", "alpha")])
    _verified(root)
    _plan(root)
    conductor.heartbeat(root)
    _, summary = driver.drive(root, load_config(root))
    assert "conductor's session does the final review" in summary["land"]["reason"]
    events = [json.loads(line)["event"] for line in (root / ".specify/autopilot/log.jsonl").read_text().splitlines()]
    assert "land-needs-owner" not in events  # nobody pinged while the conductor is at work


def test_land_approval_is_validated(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    path.write_text("run:\n  land_approval: sometimes\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="land_approval"):
        config_mod.load_config(tmp_path, path)


# ── review findings: regressions ─────────────────────────────────────────────


def test_with_one_app_the_conductor_still_reads_run_thread_replies(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)  # one app for the whole team (no role apps)
    bridge.tick()
    ref, _ = app.run_thread(run)
    app.say(ref, "Looks good, go ahead.")
    bridge.tick()
    out = driver.watch(root, timeout=0)
    assert [m["text"] for m in out["owner_messages"]] == ["Looks good, go ahead."]


def test_a_verified_merge_that_fails_to_land_leaves_no_approval(make_project):
    root = make_project([_epic("E1", "alpha")])
    _verified(root)
    _plan(root)
    _cli(root, "drive")
    _cli(root, "final-review", "--verdict", "pass", "--summary", "checked")
    git(root, "checkout", "-q", "-b", "elsewhere")
    code, out, _ = _cli(root, "land", "--verified")
    assert code == 1 and out["landed"] is False
    approvals = json.loads((root / ".specify/autopilot/approvals.json").read_text())
    assert "land" not in approvals  # a later plain `land` cannot merge on it
    git(root, "checkout", "-q", "main")
    assert _cli(root, "land")[0] == 1
