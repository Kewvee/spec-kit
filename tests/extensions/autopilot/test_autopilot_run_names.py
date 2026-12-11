"""Readable run names: plan-check --name, collisions, and approvals that name the run."""

from __future__ import annotations

import json
import re

from tests.extensions.autopilot.test_autopilot_chat import _bridge
from tests.extensions.autopilot.test_autopilot_driver import _cli, _epic, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import driver
from autopilot_core.config import load_config


def _state(root):
    return json.loads((root / ".specify" / "autopilot" / "state.json").read_text())


def test_a_named_plan_gets_a_readable_run_id(make_project):
    root = make_project([_epic("E1", "alpha")])
    code, out, stderr = _cli(root, "plan-check", "--name", "market-data")
    assert code == 0, (out, stderr)
    assert re.fullmatch(r"r\d{4}-market-data", out["run_id"])
    assert out["approve_with"] == f"approve plan {out['run_id']}"
    state = _state(root)
    assert out["run_id"] in state["epics"]["E1"]["branch"] and out["run_id"] in state["integration_branch"]


def test_without_a_name_the_run_id_stays_random(make_project):
    root = make_project([_epic("E1", "alpha")])
    code, out, _ = _cli(root, "plan-check")
    assert code == 0 and re.fullmatch(r"r\d{4}-[0-9a-f]{4}", out["run_id"])


def test_a_bad_name_is_refused(make_project):
    root = make_project([_epic("E1", "alpha")])
    for bad in ("Market Data", "market_data", "-market", "market--data", "a" * 31):
        code, out, _ = _cli(root, "plan-check", f"--name={bad}")
        assert code == 1 and "run name" in out["problems"][0], bad
    assert not (root / ".specify" / "autopilot" / "state.json").exists()


def test_a_reused_name_gets_a_suffix_instead_of_old_branches(make_project):
    root = make_project([_epic("E1", "alpha")])
    first = _cli(root, "plan-check", "--name", "market-data")[1]["run_id"]
    assert _cli(root, "approve", "plan", "--no-act")[0] == 0
    assert _cli(root, "drive")[0] == 0  # leaves the run's branches behind
    code, out, _ = _cli(root, "plan-check", "--reset", "--name", "market-data")
    assert code == 0, out
    assert out["run_id"] != first and re.fullmatch(rf"{first}-[0-9a-f]{{4}}", out["run_id"])
    # An unsuffixed name now points at nothing: the plain name is not the current run.
    code, refused, _ = _cli(root, "approve", "plan", "--run", "market-data", "--no-act")
    assert code == 1 and refused["did_you_mean"] == out["run_id"]


def test_the_owner_may_approve_by_id_or_name(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check", "--name", "market-data")[1]["run_id"]
    code, out, _ = _cli(root, "approve", "plan", "--run", "market-data", "--no-act")
    assert code == 0 and out["run_id"] == run and out["verdict"] == "approved"
    assert driver.match_run(run.upper(), run) == (True, "")
    assert driver.match_run(f"`{run}`", run) == (True, "")


def test_a_near_miss_records_nothing_and_suggests_the_run():
    run = "r1202-5ac8"
    assert driver.match_run("r102-5ac8", run) == (False, run)
    assert driver.match_run("r1202-market-dat", "r1202-market-data") == (False, "r1202-market-data")
    # Another run altogether is refused without a guess.
    assert driver.match_run("r0101-dead", run) == (False, "")
    assert driver.match_run("price-alerts", "r1202-market-data") == (False, "")


def test_a_near_miss_in_chat_asks_did_you_mean(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, thread = app.run_thread(run)
    assert thread["messages"][0].text.startswith(f"**{run}**")  # the headline leads with the run
    typo = run[:2] + run[3:]  # r1202-5ac8 → r102-5ac8
    app.say(ref, f"approve plan {typo}")
    bridge.tick()
    reply = app.threads[ref]["messages"][-1].text
    assert f"Did you mean **{run}**?" in reply and f"`approve plan {run}`" in reply
    assert "Nothing was recorded" in reply
    assert driver.run_status(root)["stage"] == "awaiting-plan-approval"
    assert app.reactions[-1][1] is False


def test_the_plan_headline_shows_the_run_name_first(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check", "--name", "market-data")[1]["run_id"]
    state = _state(root)
    config = load_config(root)
    first = bridge_mod.plan_text(config, state, root).splitlines()[0]
    assert first == f"**{run}** · Demo Reports"


def test_an_epic_thread_of_a_named_run_is_recognised(make_project):
    from autopilot_core import chat

    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check", "--name", "market-data")[1]["run_id"]
    assert bridge_mod._epic_of(root, chat.epic_thread(run, "E1")) == "E1"
    assert bridge_mod._epic_of(root, chat.run_thread(run)) is None
    assert bridge_mod._epic_of(root, "r0101-other-run-E1") is None
