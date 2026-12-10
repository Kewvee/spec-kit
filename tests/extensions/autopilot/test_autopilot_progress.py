"""Team chat v2, step 1: status lines, progress while an epic runs, one question at a time.

Each test names the acceptance criterion it covers (design/team-chat-v2.md §10).
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from tests.extensions.autopilot.test_autopilot_driver import _cli, _epic, _plan, make_project  # noqa: F401
from tests.extensions.autopilot.test_autopilot_team import FEATURE, _ask, project  # noqa: F401
from tests.extensions.autopilot.test_autopilot_team import _cli as _team_cli

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, conductor, driver, progress, team
from autopilot_core.config import ConfigError, load_config
from autopilot_core.connector import Out
from autopilot_core.gate import ensure_pipe
from autopilot_core.questions import shape_problem, split_questions
from autopilot_core.slack import SlackConnector


def _thread(root: Path, key: str) -> list[dict]:
    return chat.load_thread(root, key)


def _status_lines(root: Path, key: str) -> list[dict]:
    return [m for m in _thread(root, key) if m.get("status")]


# ── one line, at most 140 characters (criterion 5) ───────────────────────────


def test_a_status_line_is_one_short_line():
    text = "🔨 E3 implement loop 2/5:\n" + "built the alert evaluator and its tests " * 10
    out = progress.line(text, 140)
    assert "\n" not in out and len(out) <= 140 and out.endswith("…")
    assert progress.line("short\n line", 140) == "short line"


def test_status_lines_are_masked_and_marked_for_the_channel(tmp_path):
    progress.say(tmp_path, "r1-E1", "dev-E1", "token=abc123secretvalue in the log", epic="E1", now=1000.0)
    [line] = _thread(tmp_path, "r1-E1")
    assert line["status"] is True and line["kind"] == "status" and "abc123secretvalue" not in line["text"]


# ── not noisy: the developer's lines, one a minute (criterion 8) ──────────────


def test_the_developers_lines_go_out_one_a_minute(tmp_path):
    def say(text: str, at: float) -> bool:
        return progress.say(tmp_path, "t", "dev-E1", text, epic="E1", source="developer", now=at)

    assert say("first", 1000.0)
    assert not say("second", 1010.0)
    assert not say("third", 1020.0)
    assert progress.flush(tmp_path, now=1030.0) == 0  # the minute is not up yet
    assert progress.flush(tmp_path, now=1061.0) == 1
    assert [m["text"] for m in _thread(tmp_path, "t")] == ["first", "third"]
    # Engine step and loop lines are never held: every step and loop has its line.
    assert progress.say(tmp_path, "t", "dev-E1", "✅ E1 gate 1/5: green", epic="E1", now=1062.0)
    # When the epic ends, a held line goes out at once.
    assert not say("fourth", 1063.0)
    assert progress.flush(tmp_path, now=1064.0, epic="E1") == 1


# ── every step and every loop (criteria 2 and 3) ─────────────────────────────


def test_each_step_posts_its_line_with_the_loop(project, monkeypatch):
    monkeypatch.setenv("SPECIFY_FEATURE_DIRECTORY", FEATURE)
    config = load_config(project)
    out = progress.step(project, config, "specify")
    assert out["ok"] and out["line"] == "📝 003-export writing the spec"
    pipe = ensure_pipe(project, config, project / FEATURE)
    pipe["iteration"] = 1
    (project / ".specify/autopilot/pipes/003-export/pipe.json").write_text(json.dumps(pipe))
    later = time.time() + 120  # past the one-a-minute window
    monkeypatch.setattr(progress.time, "time", lambda: later)
    out = progress.step(project, config, "implement")
    assert out["posted"] and out["line"] == f"🔨 003-export implement loop 2/{pipe['max_iterations']}: 1 of 1 tasks done"


def test_a_step_line_never_fails_the_pipe(tmp_path, monkeypatch):
    monkeypatch.delenv("SPECIFY_FEATURE_DIRECTORY", raising=False)
    out = progress.step(tmp_path, {}, "plan")
    assert out == {**out, "ok": False, "posted": False}


def test_gate_and_review_post_loop_lines_in_a_real_run(make_project):
    root = make_project([_epic("E1", "alpha", extra="REVIEW-ONCE")])
    run = _plan(root)
    assert _cli(root, "drive")[0] == 0
    texts = [m["text"] for m in _status_lines(root, chat.epic_thread(run, "E1"))]
    assert any(t.startswith("✅ E1 gate 1/") and "review next" in t for t in texts), texts
    assert any(t.startswith("🔍 E1 review 1/") and "findings, fixing" in t for t in texts), texts
    assert any(t.startswith("🔍 E1 review 2/") and t.endswith("passed") for t in texts), texts
    assert all(len(t) <= 140 and "\n" not in t for t in texts)


# ── the silence watchdog and the stuck check (criteria 1 and 4) ──────────────


def _running(root: Path, launched: float) -> dict:
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    feature = root / epic["feature_dir"]
    feature.mkdir(parents=True, exist_ok=True)
    (feature / "tasks.md").write_text("- [x] T1 one\n- [ ] T2 two\n- [ ] T3 three\n", encoding="utf-8")
    epic.update(status="running", worktree=str(root), launched_at=launched)
    return state


def test_a_quiet_epic_gets_a_fact_based_line_after_the_silence_limit(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    config = load_config(root)
    assert config["chat"]["progress_silence_minutes"] == 15
    t0 = 1_000_000.0
    state = _running(root, launched=t0)
    assert progress.watch(root, state, config, now=t0 + 14 * 60) == []
    [line] = progress.watch(root, state, config, now=t0 + 15 * 60)
    assert line.startswith("⏳ E1 still in work: 1 of 3 tasks") and len(line) <= 140
    assert progress.watch(root, state, config, now=t0 + 16 * 60) == []  # the clock restarted
    [posted] = _status_lines(root, chat.epic_thread(run, "E1"))
    assert posted["author"] == "dev-E1" and posted["meta"]["source"] == "watchdog"


def test_an_epic_with_no_change_is_reported_stuck_once(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = load_config(root)
    t0 = 1_000_000.0
    state = _running(root, launched=t0)
    progress.watch(root, state, config, now=t0)
    posted = progress.watch(root, state, config, now=t0 + 30 * 60)
    assert len(posted) == 1 and posted[0].startswith("🧱 E1 looks stuck in work: no change for 30 min")
    assert progress.watch(root, state, config, now=t0 + 31 * 60) == []
    events = [json.loads(l) for l in (root / ".specify/autopilot/log.jsonl").read_text().splitlines()]
    assert any(e["event"] == "stuck" and e["epic"] == "E1" for e in events)
    # A change clears it: the next stall is reported again.
    (root / "new.txt").write_text("progress\n", encoding="utf-8")
    progress.watch(root, state, config, now=t0 + 32 * 60)
    later = progress.watch(root, state, config, now=t0 + 63 * 60)
    assert any(p.startswith("🧱 E1 looks stuck") for p in later)


# ── one question per message, turn by turn (criteria 9, 10, 11, 12) ──────────


def test_a_list_of_questions_is_split_and_a_long_one_refused():
    assert split_questions("1. Which currency?\n2. Which timezone?\n3. Who owns alerts?") == [
        "Which currency?", "Which timezone?", "Who owns alerts?"]
    assert split_questions("Should alerts repeat? Should they expire after a day?") == [
        "Should alerts repeat?", "Should they expire after a day?"]
    assert split_questions("Use ISO 4217 codes?") == ["Use ISO 4217 codes?"]
    assert "one question per call" in shape_problem("Which currency? Which timezone too?")
    assert "280 characters" in shape_problem("Which " + "very " * 80 + "long question?")
    assert shape_problem("Use ISO 4217 codes?") == ""


def _qa(root: Path) -> list[tuple[str, str]]:
    return [(m["kind"], m["meta"].get("question", "")) for m in _thread(root, "003-export")
            if m["kind"] in ("question", "answer")]


def test_questions_are_asked_one_at_a_time_and_answered_in_turn_headless(project):
    (project / FEATURE / "spec.md").write_text("# Spec\n", encoding="utf-8")  # no marker this time
    _ask(project, "a", "1. Which currency at launch?\n2. Which timezone for reports?\n3. Who may mute alerts?",
         context="Pricing page and reports both need it.")
    _, out = _team_cli(project, "consult", "--stage", "build")
    assert out["open"] == 3
    assert _qa(project) == [("question", "003-Q1")]  # only the first is asked
    for qid in out["open_ids"]:
        (project / f".specify/autopilot/pipes/003-export/questions/{qid}.answer.json").write_text(
            json.dumps({"answer": f"answer to {qid} " + "with detail " * 40, "rationale": "why"}))
    _, rec = _team_cli(project, "record", "--stage", "build")
    assert sorted(rec["applied"]) == ["003-Q1", "003-Q2", "003-Q3"]
    assert _qa(project) == [("question", "003-Q1"), ("answer", "003-Q1"), ("question", "003-Q2"),
                            ("answer", "003-Q2"), ("question", "003-Q3"), ("answer", "003-Q3")]
    for message in _thread(project, "003-export"):
        if message["kind"] in ("question", "answer"):
            assert len(message["text"]) <= 280 and "\n" not in message["text"]
            assert message["text"].count("?") <= 1


def test_the_live_conductor_sees_only_the_head_and_answers_in_turn(project, monkeypatch):
    (project / FEATURE / "spec.md").write_text("# Spec\n", encoding="utf-8")
    _ask(project, "a", "Which currency at launch?")
    _ask(project, "b", "Which timezone for reports?")
    monkeypatch.setenv("SPECIFY_FEATURE_DIRECTORY", FEATURE)
    conductor.heartbeat(project)
    seen = []

    def conductor_turn(_seconds):
        conductor.heartbeat(project)
        visible = conductor.open_questions([(None, project)])
        seen.append([q["id"] for q in visible])
        for question in visible:
            conductor.answer([(None, project)], question["id"], f"decided {question['id']}", "", "program",
                             False, "", [])

    monkeypatch.setattr(team, "_sleep", conductor_turn)
    out = team.collect(project, load_config(project), "build")
    assert out["open"] == 0
    assert seen == [["003-Q1"], ["003-Q2"]]  # one question in flight at a time
    assert _qa(project) == [("question", "003-Q1"), ("answer", "003-Q1"),
                            ("question", "003-Q2"), ("answer", "003-Q2")]
    team.record(project, load_config(project), "build")
    assert len(_qa(project)) == 4  # recording does not post the answers again


def test_chat_ask_queues_one_question_and_refuses_two(project):
    code, out = _team_cli(project, "chat", "ask", "Which currency? And which timezone?")
    assert code == 1 and "one question per call" in out["error"]
    code, out = _team_cli(project, "chat", "ask", "Which currency at launch?", "--context", "pricing page",
                          "--option", "USD", "--option", "EUR", "--recommend", "USD")
    assert code == 0 and out["id"] == "003-Q1" and out["queued_behind"] == []
    code, out = _team_cli(project, "chat", "ask", "Which timezone for reports?")
    assert code == 0 and out["queued_behind"] == ["003-Q1"]
    [asked] = [m for m in _thread(project, "003-export") if m["kind"] == "question"]
    assert asked["text"] == "❓ 003-Q1: Which currency at launch? I'd pick: USD"


def test_the_owner_question_is_one_line_that_mentions_them(project):
    (project / FEATURE / "spec.md").write_text("# Spec\n", encoding="utf-8")
    _ask(project, "a", "Charge for alerts?", options=["free", "paid"])
    _, out = _team_cli(project, "consult", "--stage", "build")
    qid = out["open_ids"][0]
    (project / f".specify/autopilot/pipes/003-export/questions/{qid}.answer.json").write_text(
        json.dumps({"needs_human": True, "why": "pricing is the owner's call"}))
    _team_cli(project, "record", "--stage", "build")
    owner = [m for m in _thread(project, "003-export") if m.get("mention_owner")]
    assert len(owner) == 1 and owner[0]["status"] and "asks you: Charge for alerts?" in owner[0]["text"]
    assert len(owner[0]["text"]) <= 140


# ── the drive: start, quota, merge summary (criteria 4 and 7) ────────────────


QUOTA_DETAIL = "Working on T3...\nClaude AI usage limit reached|{epoch}\n"


def test_a_usage_limit_waits_for_the_reset_without_using_an_attempt(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    calls = []
    real_sleep = time.sleep

    def runner(project_root, epic, config, integration):
        calls.append(epic["attempts"])
        if len(calls) == 1:
            reset = int(time.time()) + 2
            return {"pipe": None, "exit_code": 1, "error": "step implement failed", "step": "implement",
                    "detail": QUOTA_DETAIL.format(epoch=reset)}
        return driver.run_pipe(project_root, epic, config, integration)

    monkeypatch.setattr(driver.time, "sleep", lambda s: real_sleep(min(s, 0.5)))
    _, summary = driver.drive(root, load_config(root), pipe_runner=runner)
    assert summary["epics"][0]["status"] == "merged"
    assert calls == [1, 1]  # the same attempt, resumed after the reset
    events = [json.loads(l) for l in (root / ".specify/autopilot/log.jsonl").read_text().splitlines()]
    wait = next(e for e in events if e["event"] == "quota-wait")
    assert wait["epic"] == "E1" and wait["until_hm"].endswith("UTC")
    assert any(e["event"] == "start" and e.get("after_quota") for e in events)
    lines = bridge_mod.render_event(root, load_config(root), driver.load_state(root), wait)
    assert lines[0]["status"] and lines[0]["text"].startswith("⏸️ E1 paused: agent usage limit, resumes about")


def test_the_reset_time_is_read_from_the_agent(monkeypatch):
    now = 1_700_000_000.0
    assert conductor.quota_resume_at("usage limit reached|1700000600", now, 30) == 1_700_000_660.0
    assert conductor.quota_resume_at("nothing useful", now, 30) == now + 1800
    assert conductor.quota_resume_at("limit reached|9999999999", now, 30) == now + 6 * 3600
    assert conductor.classify("step failed", "...\nYou've hit your limit · resets 3am") == "quota"
    assert conductor.classify("step failed", "a test said: rate limited by our own API") == "infra"


def test_a_merged_epic_ends_with_five_short_lines_and_a_report(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    assert _cli(root, "drive")[0] == 0
    merged = next(json.loads(l) for l in (root / ".specify/autopilot/log.jsonl").read_text().splitlines()
                  if json.loads(l)["event"] == "merged")
    summary = merged["summary"]
    assert 1 <= len(summary) <= 5 and len("\n".join(summary)) <= 700
    assert summary[0] == "🎉 E1 merged: Epic alpha" and summary[-1].startswith("Detail: `.specify/autopilot/reports/")
    assert (root / f".specify/autopilot/reports/{run}/E1.md").is_file()
    done, report = [m for m in bridge_mod.render_event(root, load_config(root), driver.load_state(root), merged)
                    if m["thread"] == chat.epic_thread(run, "E1")]
    assert done["status"] and done["author"] == "dev-E1" and len(done["text"].splitlines()) <= 5
    # The full report goes along as a file (a masked copy staged in the chat outbox).
    assert report["kind"] == "file" and report["meta"]["file"].startswith(".specify/autopilot/chat/outbox/")


# ── the channel: broadcast, and what agents read ─────────────────────────────


def test_status_lines_are_also_sent_to_the_channel_in_slack():
    calls = []

    def http(method, url, headers, body):
        calls.append(json.loads(body))
        return 200, {}, b'{"ok": true, "ts": "2.0"}'

    slack = SlackConnector({"channel_id": "C1", "owner_id": "U1"}, "test-token", http)
    slack.post("1.0", Out(author="Developer E1", text="🔨 E1 implement loop 1/5", broadcast=True))
    slack.post("1.0", Out(author="Developer E1", text="detail"))
    assert calls[0]["reply_broadcast"] is True and "reply_broadcast" not in calls[1]


def test_agents_do_not_read_status_lines_in_their_thread(tmp_path):
    chat.post(tmp_path, "t", "dev-E1", "a real message", kind="question")
    progress.say(tmp_path, "t", "dev-E1", "🔨 E1 implement loop 1/5", epic="E1", now=1.0)
    rendered = chat.render_thread("E1", chat.load_thread(tmp_path, "t"), [])
    assert "a real message" in rendered and "implement loop" not in rendered


def test_status_settings_are_validated(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    path.write_text("chat:\n  status_max_chars: 500\n", encoding="utf-8")
    try:
        config_mod.load_config(tmp_path, path)
    except ConfigError as exc:
        assert "status_max_chars" in str(exc)
    else:
        raise AssertionError("status_max_chars 500 was accepted")


def test_usage_limit_waits_count_only_in_a_row(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    state = driver.load_state(root)
    epic = state["epics"]["E1"]
    epic.update(status="running", quota_waits=3)
    driver._settle(root, state, epic, {"pipe": None, "exit_code": 1, "error": "agent CLI crashed"}, load_config(root))
    assert "quota_waits" not in epic  # the streak ended: another kind of failure
    epic.update(status="running", quota_waits=2)
    driver._settle(root, state, epic, {"pipe": None, "exit_code": 1, "error": "step failed",
                                       "detail": "Claude AI usage limit reached|1700000600"}, load_config(root))
    assert epic["quota_waits"] == 2
