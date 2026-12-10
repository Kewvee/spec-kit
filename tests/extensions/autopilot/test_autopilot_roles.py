"""Team chat v2, step 3: one Slack app per role, and routing by real @mentions (design/team-chat-v2.md §3)."""

from __future__ import annotations

import pytest

from tests.extensions.autopilot.test_autopilot_chat import OWNER, FakeApp, _enable_chat
from tests.extensions.autopilot.test_autopilot_driver import _epic, _plan, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, connector, driver
from autopilot_core.config import ConfigError, load_config

USERS = {"conductor": "UCOND0001", "developer": "UDEV00001", "reviewer": "UREV00001"}


class RoleApp(FakeApp):
    """One app of a shared in-memory workspace: same threads, its own identity."""

    def __init__(self, role: str, workspace: dict) -> None:
        super().__init__()
        self.role = role
        self.threads = workspace
        self.posted: list[str] = []

    def whoami(self) -> str:
        return USERS[self.role]

    def open_header(self, title, status, tags, first):
        ref = self._ref()
        self.threads[ref] = {"title": title, "status": status, "tags": tags, "messages": [], "header_by": self.role}
        return ref

    def post(self, thread, message):
        self.posted.append(message.text)
        return super().post(thread, message)


@pytest.fixture
def team(make_project):
    root = make_project([_epic("E1", "alpha"), _epic("E2", "beta")])
    run = _plan(root)
    workspace: dict = {}
    apps = {role: RoleApp(role, workspace) for role in USERS}
    config = _enable_chat(root)
    bridge = bridge_mod.Bridge(root, config, apps["conductor"],
                               roles={"developer": apps["developer"], "reviewer": apps["reviewer"]})
    bridge.tick()
    return root, run, bridge, apps


def _owner_messages(root, key):
    return [m for m in chat.load_thread(root, key) if m["author"] == "owner"]


def _set_running(root, *epics):
    state = driver.load_state(root)
    for epic in epics:
        state["epics"][epic]["status"] = "running"
    driver.save_state(root, state)


# ── each role speaks through its own app ─────────────────────────────────────


def test_each_role_posts_through_its_own_app(team):
    root, run, bridge, apps = team
    key = chat.epic_thread(run, "E1")
    chat.post(root, key, "dev-E1", "👋 I'm the developer for E1.")
    chat.post(root, key, "reviewer", "Review of iteration 1: passed.")
    chat.post(root, key, "conductor", "✅ D-001-Q1: use ISO dates.")
    bridge.tick()
    ref = bridge.state["threads"][key]["ref"]
    assert apps["conductor"].threads[ref]["header_by"] == "conductor"  # so only it edits the status line
    assert apps["developer"].posted == ["👋 I'm the developer for E1."]
    assert apps["reviewer"].posted == ["Review of iteration 1: passed."]
    assert "✅ D-001-Q1: use ISO dates." in apps["conductor"].posted


def test_without_role_apps_everything_goes_through_the_conductors_app(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    app = FakeApp()
    bridge = bridge_mod.Bridge(root, _enable_chat(root), app)
    bridge.tick()  # connected before the team spoke: nothing to replay
    chat.post(root, chat.epic_thread(run, "E1"), "dev-E1", "hello")
    bridge.tick()
    assert any(m.text == "hello" and m.author == "Developer E1" for t in app.threads.values() for m in t["messages"])


# ── only a real @mention, or the role's own thread, counts ───────────────────


def test_a_mention_of_the_developer_in_the_run_thread_reaches_the_developers(team):
    root, run, bridge, apps = team
    ref = bridge.state["threads"][chat.run_thread(run)]["ref"]
    apps["conductor"].say(ref, f"<@{USERS['developer']}> keep commits small")
    apps["conductor"].say(ref, "developer, this one is for the conductor only")  # a name in text is no mention
    bridge.tick()
    first, second = _owner_messages(root, chat.run_thread(run))
    assert first["meta"]["to"] == "developer" and first["text"] == "keep commits small"
    assert second["meta"]["to"] == "conductor"
    notes = [n["text"] for n in chat.owner_notes(root, chat.run_thread(run))]
    assert notes == ["keep commits small"]  # what every developer's thread.md shows


def test_a_reply_in_an_epic_thread_is_for_its_developer(team):
    root, run, bridge, apps = team
    key = chat.epic_thread(run, "E1")
    chat.post(root, key, "dev-E1", "starting")
    bridge.tick()
    ref = bridge.state["threads"][key]["ref"]
    apps["conductor"].say(ref, "Use the existing HTTP client.")
    apps["conductor"].say(ref, f"<@{USERS['conductor']}> is E1 on track?")
    bridge.tick()
    plain, asked = _owner_messages(root, key)
    assert plain["meta"]["to"] == "dev-E1" and asked["meta"]["to"] == "conductor"
    assert asked["text"] == "@Conductor is E1 on track?" or asked["text"] == "is E1 on track?"


def test_a_top_level_mention_of_the_developer_goes_to_the_running_epic(team):
    root, run, bridge, apps = team
    apps["conductor"].fetch_top_level = lambda cursor: (
        [connector.Inbound(ref="T1", author_id=OWNER, is_bot=False,
                           text=f"<@{USERS['developer']}> add a retry")], "T1")
    apps["conductor"].caps = apps["conductor"].caps.__class__(**{**apps["conductor"].caps.__dict__, "top_level": True})
    _set_running(root, "E2")
    bridge.tick()
    [message] = _owner_messages(root, chat.epic_thread(run, "E2"))
    assert message["meta"]["to"] == "dev-E2" and message["text"] == "add a retry"


def test_a_top_level_mention_with_no_running_epic_gets_an_answer(team):
    root, run, bridge, apps = team
    apps["conductor"].fetch_top_level = lambda cursor: (
        [connector.Inbound(ref="T2", author_id=OWNER, is_bot=False,
                           text=f"<@{USERS['developer']}> add a retry")], "T2")
    apps["conductor"].caps = apps["conductor"].caps.__class__(**{**apps["conductor"].caps.__dict__, "top_level": True})
    bridge.tick()
    replies = [m["text"] for m in chat.load_thread(root, chat.run_thread(run)) if m["kind"] == "reply"]
    assert replies == ["No epic is running right now; I'll keep this for the next one."]


def test_the_conductor_session_gets_the_messages_for_it(team):
    root, run, bridge, apps = team
    ref = bridge.state["threads"][chat.run_thread(run)]["ref"]
    apps["conductor"].say(ref, "How is it going?")
    bridge.tick()
    out = driver.watch(root, timeout=0)
    assert [m["text"] for m in out["owner_messages"]] == ["How is it going?"] and out["needs_you"] is True
    assert driver.watch(root, timeout=0)["owner_messages"] == []


# ── tokens and config: references only ──────────────────────────────────────


def test_a_role_token_comes_from_its_variable_or_file(monkeypatch, tmp_path):
    chat_cfg = load_config(tmp_path)["chat"]
    monkeypatch.setattr(connector, "SECRETS_DIR", tmp_path / "secrets")
    monkeypatch.delenv("SLACK_REVIEWER_BOT_TOKEN", raising=False)
    assert connector.role_token("reviewer", chat_cfg) is None
    monkeypatch.setenv("SLACK_REVIEWER_BOT_TOKEN", "test-reviewer-token")
    assert connector.role_token("reviewer", chat_cfg) == "test-reviewer-token"
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    (secrets / "slack-developer-token").write_text("test-developer-token\n", encoding="utf-8")
    (secrets / "slack-developer-token").chmod(0o600)
    monkeypatch.delenv("SLACK_DEVELOPER_BOT_TOKEN", raising=False)
    assert connector.role_token("developer", chat_cfg) == "test-developer-token"


def test_role_settings_never_hold_a_token(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    for body, why in (
        ("chat:\n  slack:\n    roles:\n      reviewer:\n        token_env: xoxb-1234567890-abcdefghij\n", "token"),
        ("chat:\n  slack:\n    roles:\n      tester:\n        user_id: U123\n", "may only hold"),
        ("chat:\n  slack:\n    roles:\n      reviewer:\n        token: abc\n", "may only set"),
        ("chat:\n  slack:\n    roles:\n      reviewer:\n        user_id: reviewer-bot\n", "member ID"),
    ):
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ConfigError, match=why):
            config_mod.load_config(tmp_path, path)
