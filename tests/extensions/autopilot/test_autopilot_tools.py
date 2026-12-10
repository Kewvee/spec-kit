"""Team chat v2, step 2: channel tools for agents, receipts, ping/pong (design/team-chat-v2.md §6, §8)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.extensions.autopilot.test_autopilot_chat import FakeApp, _bridge
from tests.extensions.autopilot.test_autopilot_driver import _epic, _plan, make_project  # noqa: F401

from autopilot_core import chat, driver, progress, tools
from autopilot_core.config import load_config
from autopilot_core.connector import ConnectorError, Out
from autopilot_core.slack import SlackConnector


@pytest.fixture
def team(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta")])
    run = _plan(root)
    monkeypatch.delenv("AUTOPILOT_EPIC", raising=False)
    monkeypatch.delenv("AUTOPILOT_RUN", raising=False)
    monkeypatch.delenv("AUTOPILOT_ROOT", raising=False)
    return root, run


def _as_developer(monkeypatch, epic: str, run: str) -> None:
    monkeypatch.setenv("AUTOPILOT_EPIC", epic)
    monkeypatch.setenv("AUTOPILOT_RUN", run)


def _owner_says(root: Path, key: str, text: str, ref: str = "S1") -> dict:
    return chat.post(root, key, "owner", text, kind="note", origin={"provider": "slack", "ref": ref})


# ── who speaks, and where ────────────────────────────────────────────────────


def test_a_developer_speaks_only_as_itself_in_its_own_thread(team, monkeypatch):
    root, run = team
    _as_developer(monkeypatch, "E1", run)
    out = tools.post(root, load_config(root), "Found an existing rate limiter; reusing it.")
    assert out["thread"] == chat.epic_thread(run, "E1")
    [message] = chat.load_thread(root, out["thread"])
    assert message["author"] == "dev-E1" and message["meta"]["source"] == "tool"
    with pytest.raises(tools.ToolError, match="only post in its thread"):
        tools.post(root, load_config(root), "hello", epic="E2")
    other = _owner_says(root, chat.epic_thread(run, "E2"), "E2 only")
    with pytest.raises(tools.ToolError, match="your epic's thread"):
        tools.reply(root, load_config(root), other["id"], "not mine")


def test_the_conductor_posts_in_the_run_thread_or_any_epic(team):
    root, run = team
    assert tools.post(root, load_config(root), "Plan approved; starting.")["thread"] == chat.run_thread(run)
    assert tools.post(root, load_config(root), "Watch the schema.", epic="E2")["thread"] == chat.epic_thread(run, "E2")


def test_reply_and_react_target_the_owners_message(team, monkeypatch):
    root, run = team
    key = chat.epic_thread(run, "E1")
    note = _owner_says(root, key, "Use ISO dates everywhere.")
    _as_developer(monkeypatch, "E1", run)
    out = tools.reply(root, load_config(root), note["id"], "Will do: ISO 8601 in the API and the CSV.")
    assert out["reply_to"] == note["id"]
    assert tools.react(root, load_config(root), note["id"], "👍")["id"]
    assert tools.react(root, load_config(root), note["id"], "+1")["id"] is None  # once is enough
    with pytest.raises(tools.ToolError, match="allowed reactions"):
        tools.react(root, load_config(root), note["id"], "🔥")
    mine = tools.post(root, load_config(root), "my own message")
    with pytest.raises(tools.ToolError, match="owner's messages"):
        tools.react(root, load_config(root), mine["id"], "✅")


def test_too_many_posts_in_an_hour_are_refused(team):
    root, _ = team
    for n in range(tools.POSTS_PER_HOUR):
        tools.post(root, load_config(root), f"note {n}", now=1000.0 + n)
    with pytest.raises(tools.ToolError, match="this hour"):
        tools.post(root, load_config(root), "one too many", now=1100.0)
    assert tools.post(root, load_config(root), "an hour later", now=4700.0)["ok"]


# ── uploads: the one way data could leave (the guard) ────────────────────────


def test_the_upload_guard_keeps_private_files_home(team, tmp_path):
    root, _ = team
    (root / ".gitignore").write_text("build/\n", encoding="utf-8")
    (root / "build").mkdir()
    (root / "build" / "out.txt").write_text("ignored", encoding="utf-8")
    (root / ".env").write_text("API_KEY=x", encoding="utf-8")
    (root / "deploy-token.txt").write_text("x", encoding="utf-8")
    (root / "big.txt").write_text("x" * (tools.MAX_UPLOAD + 1), encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00\xff\x00\xfe")
    (root / "fake.png").write_text("not a png", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    cases = {
        str(outside): "outside this checkout", "link.txt": "outside this checkout", ".env": "secret",
        "deploy-token.txt": "secret", "build/out.txt": "git-ignored", "big.txt": "1 MiB",
        "blob.bin": "neither text", "fake.png": "not really a png", ".git/config": "private",
        "missing.txt": "does not exist",
    }
    for path, why in cases.items():
        with pytest.raises(tools.ToolError, match=why):
            tools.upload(root, load_config(root), path)


def test_an_uploaded_text_is_a_masked_copy(team):
    root, run = team
    (root / "notes.md").write_text("Result: ok\npassword=hunter2hunter2\n", encoding="utf-8")
    out = tools.upload(root, load_config(root), "notes.md", title="Run notes")
    staged = (root / out["staged"]).read_text(encoding="utf-8")
    assert "hunter2hunter2" not in staged and "Result: ok" in staged
    [message] = [m for m in chat.load_thread(root, chat.run_thread(run)) if m["kind"] == "file"]
    assert message["text"] == "📎 Run notes" and message["meta"]["file"] == out["staged"]


def test_slack_uploads_a_file_into_the_thread():
    calls = []

    def http(method, url, headers, body):
        calls.append((method, url.split("?")[0], body))
        if "getUploadURLExternal" in url:
            return 200, {}, b'{"ok": true, "upload_url": "https://files.slack.com/upload/v1/abc", "file_id": "F1"}'
        if url.startswith("https://files.slack.com/"):
            return 200, {}, b"OK"
        return 200, {}, b'{"ok": true}'

    slack = SlackConnector({"channel_id": "C1", "owner_id": "U1"}, "test-token", http)
    slack.upload("1.0", b"# report", "E1-report.md", "E1 report", Out(author="Developer E1", text="📎 E1 report"))
    assert [c[1].rsplit("/", 1)[-1] for c in calls] == ["files.getUploadURLExternal", "abc",
                                                         "files.completeUploadExternal"]
    complete = json.loads(calls[2][2])
    assert complete["thread_ts"] == "1.0" and complete["files"] == [{"id": "F1", "title": "E1 report"}]


def test_slack_refuses_an_upload_url_on_another_host():
    def http(method, url, headers, body):
        return 200, {}, b'{"ok": true, "upload_url": "https://evil.example/upload", "file_id": "F1"}'

    slack = SlackConnector({"channel_id": "C1"}, "test-token", http)
    with pytest.raises(ConnectorError, match="unexpected upload URL"):
        slack.upload("1.0", b"x", "a.txt", "a", Out(author="Conductor", text="a"))


def test_the_bridge_uploads_staged_files_and_falls_back_to_text(team):
    root, run = team
    (root / "notes.md").write_text("hello\n", encoding="utf-8")
    bridge, app = _bridge(root)
    app.caps = app.caps.__class__(**{**app.caps.__dict__, "files": True})
    bridge.tick()  # the run thread exists (the plan)
    tools.upload(root, load_config(root), "notes.md")
    bridge.tick()
    assert app.files and app.files[0][1] == "notes.md" and app.files[0][2] == b"hello\n"
    # An app without files:write: the message is posted as text instead, and the bridge carries on.
    def refuse(*args, **kwargs):
        raise ConnectorError("slack files.getUploadURLExternal: missing_scope", fatal=True)

    app.upload = refuse
    tools.upload(root, load_config(root), "notes.md", title="again")
    bridge.tick()
    ref, thread = app.run_thread(run)
    assert thread["messages"][-1].text == "📎 again"


# ── reading: inbox, receipts, the nudge, ping ────────────────────────────────


def test_the_inbox_returns_new_owner_notes_once_and_marks_them_read(team, monkeypatch):
    root, run = team
    key = chat.epic_thread(run, "E1")
    _owner_says(root, key, "Prefer small commits.", ref="S1")
    _owner_says(root, chat.run_thread(run), "Whole team: no new dependencies.", ref="S2")
    _owner_says(root, chat.epic_thread(run, "E2"), "Only for E2.", ref="S3")
    _as_developer(monkeypatch, "E1", run)
    out = tools.inbox(root, load_config(root))
    assert sorted(m["text"] for m in out["messages"]) == ["Prefer small commits.", "Whole team: no new dependencies."]
    assert tools.inbox(root, load_config(root))["messages"] == []
    reacts = [m for m in chat.load_thread(root, key) if m["kind"] == "react"]
    assert reacts and reacts[0]["meta"]["emoji"] == "white_check_mark"


def test_an_unread_note_gets_one_nudge_from_the_conductor(team):
    root, run = team
    key = chat.epic_thread(run, "E1")
    _owner_says(root, key, "Rename the CSV header to Date.")
    from datetime import datetime

    at = datetime.fromisoformat(chat.load_thread(root, key)[-1]["at"]).timestamp()
    state = driver.load_state(root)
    state["epics"]["E1"].update(status="running", worktree=str(root), launched_at=at)
    progress.watch(root, state, load_config(root), now=at + 29 * 60)
    progress.watch(root, state, load_config(root), now=at + 31 * 60)
    progress.watch(root, state, load_config(root), now=at + 40 * 60)
    nudges = [m for m in chat.load_thread(root, key) if m["author"] == "conductor" and "mid-task" in m["text"]]
    assert len(nudges) == 1


def test_ping_is_answered_by_the_bridge_itself(team):
    root, run = team
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    app.say(ref, "ping")
    bridge.tick()
    assert app.threads[ref]["messages"][-1].text.startswith("pong · slack, polling every")


def test_an_agent_can_ask_whether_the_bridge_is_up(team):
    root, _ = team
    out = tools.ping(root, load_config(root))
    assert out["pong"] is True and "provider" in out
    assert isinstance(FakeApp, type)


def test_a_note_written_while_reading_is_not_skipped(team, monkeypatch):
    root, run = team
    key = chat.epic_thread(run, "E1")
    _owner_says(root, key, "first", ref="S1")
    real = chat.load_thread
    calls = []

    def racing(r, k):
        messages = real(r, k)
        if k == key and not calls:
            calls.append(1)
            _owner_says(root, key, "written meanwhile", ref="S2")  # the bridge appends concurrently
        return messages

    monkeypatch.setattr(chat, "load_thread", racing)
    first = tools.mark_read(root, "dev-E1", [key])
    monkeypatch.setattr(chat, "load_thread", real)
    second = tools.mark_read(root, "dev-E1", [key])
    assert [m["text"] for m in first] == ["first"] and [m["text"] for m in second] == ["written meanwhile"]
