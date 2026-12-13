"""Team chat: the journal, thread.md, the bridge (with an in-memory chat app), owner commands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.extensions.autopilot.test_autopilot_driver import _cli, _epic, _plan, make_project  # noqa: F401

from autopilot_core import bridge as bridge_mod
from autopilot_core import chat, driver
from autopilot_core.config import ConfigError, load_config
from autopilot_core.connector import Caps, ConnectorError, Inbound, Out

OWNER = "U0OWNER1"


class FakeApp:
    """A chat app in memory: threads of posted messages, plus replies people type."""

    name = "slack"
    caps = Caps(hidden_metadata=True, tags=True, edit_status=True, top_level=False, max_text=4000)

    def __init__(self) -> None:
        self.threads: dict[str, dict] = {}
        self.typed: dict[str, list[Inbound]] = {}
        self.reactions: list[tuple[str, bool]] = []
        self.emoji: list[tuple[str, str]] = []  # (message ref, reaction name)
        self.files: list[tuple[str, str, bytes]] = []
        self.fail_next: ConnectorError | None = None
        self.broken: set[str] = set()  # threads someone deleted in the app
        self.counter = 0

    def _ref(self) -> str:
        self.counter += 1
        return f"m{self.counter:04d}"

    def _maybe_fail(self) -> None:
        if self.fail_next:
            error, self.fail_next = self.fail_next, None
            raise error

    def check(self):
        return {"problems": []}

    def open_thread(self, title, status, tags, first: Out):
        self._maybe_fail()
        ref = self._ref()
        self.threads[ref] = {"title": title, "status": status, "tags": tags, "messages": [first]}
        return ref

    def post(self, thread, message: Out):
        self._maybe_fail()
        self.threads[thread]["messages"].append(message)
        return [self._ref()]

    def _gone(self, thread) -> None:
        if thread in self.broken:
            raise ConnectorError(f"slack: thread {thread} not found")

    def set_status(self, thread, title, status, tags):
        self._gone(thread)
        self.threads[thread].update(status=status, tags=tags)

    def fetch(self, thread, cursor):
        self._gone(thread)
        fresh = self.typed.pop(thread, [])
        return fresh, f"c{self.counter}"

    def fetch_top_level(self, cursor):
        return [], cursor or ""

    def acknowledge(self, thread, ref, ok):
        self.reactions.append((ref, ok))

    def react(self, thread, ref, name):
        self.emoji.append((ref, name))

    def upload(self, thread, data, filename, title, message: Out):
        self.files.append((thread, filename, data))

    def thread_by_title(self, prefix: str) -> tuple[str, dict]:
        return next((ref, t) for ref, t in self.threads.items() if t["title"].startswith(prefix))

    def run_thread(self, run: str) -> tuple[str, dict]:
        """The run's thread: titled after what the team delivers, the run ID in its status line."""
        return next((ref, t) for ref, t in self.threads.items() if "run" in t["tags"] and f"run {run}" in t["status"])

    def say(self, thread: str, text: str, author: str = OWNER, bot: bool = False) -> None:
        self.typed.setdefault(thread, []).append(Inbound(ref=self._ref(), author_id=author, is_bot=bot, text=text))


def _enable_chat(root: Path) -> dict:
    path = root / ".specify" / "extensions" / "autopilot" / "autopilot-config.yml"
    path.write_text(path.read_text() + f"""chat:
  provider: slack
  poll_seconds: 1
  max_posts_per_minute: 50
  slack:
    channel_id: C0TEAM01
    owner_id: {OWNER}
""", encoding="utf-8")
    return load_config(root)


def _bridge(root: Path, app: FakeApp | None = None):
    config = _enable_chat(root) if load_config(root)["chat"]["provider"] == "none" else load_config(root)
    app = app or FakeApp()
    return bridge_mod.Bridge(root, config, app), app


# ── journal and thread.md ────────────────────────────────────────────────────


def test_journal_round_trip_and_thread_md(tmp_path):
    chat.post(tmp_path, "r1127-ab12-E1", "dev-E1", "Which time zone?", kind="question", meta={"question": "001-Q1"})
    chat.post(tmp_path, "r1127-ab12-E1", "owner", "Use UTC everywhere.", kind="note")
    chat.post(tmp_path, "run-r1127-ab12", "owner", "No new infrastructure.", kind="note")
    (chat.thread_path(tmp_path, "r1127-ab12-E1")).open("a").write('{"torn": ')  # a crash mid-write
    messages = chat.load_thread(tmp_path, "r1127-ab12-E1")
    assert [m["author"] for m in messages] == ["dev-E1", "owner"]
    out = chat.write_thread_context(tmp_path, tmp_path / "ctx", "r1127-ab12-E1", "E1 · Export", "run-r1127-ab12")
    text = out.read_text()
    assert "No new infrastructure." in text.split("## This epic")[0]  # team-wide owner notes first
    assert "**Developer E1**" in text and "question=001-Q1" in text and "**Product owner**" in text


def test_chat_config_is_validated_and_never_holds_tokens(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    path.write_text("chat:\n  provider: teams\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        config_mod.load_config(tmp_path, path)
    path.write_text("chat:\n  provider: slack\n  slack:\n    channel_id: xoxb-123-456-abc\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="token"):
        config_mod.load_config(tmp_path, path)


# ── the bridge with a whole run ──────────────────────────────────────────────


def test_a_run_is_mirrored_and_the_owner_approves_and_answers_in_chat(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha", extra="ASK-HUMAN"), _epic("E2", "beta")])
    code, out, _ = _cli(root, "plan-check")
    run = out["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, run_thread = app.run_thread(run)
    first = run_thread["messages"][0]
    assert f"approve plan {run}" in first.text and first.mention_owner is True
    assert "needs-owner" in run_thread["tags"]

    # Someone else's approval, a bot's, and a stale run ID never count.
    app.say(ref, f"approve plan {run}", author="U0INTRUDER")
    app.say(ref, f"approve plan {run}", bot=True)
    app.say(ref, "approve plan r0101-dead")
    bridge.tick()
    assert driver.run_status(root)["stage"] == "awaiting-plan-approval"
    assert app.reactions[-1][1] is False  # the stale-run approval was refused, visibly

    started = []
    monkeypatch.setattr(driver, "drive_detached", lambda r, cli, integ: (started.append(cli), (0, {"started": True}))[1])
    app.say(ref, f"<@UBOT> approve plan {run}")
    bridge.tick()
    assert started and driver.run_status(root)["approvals"]["plan"]["via"] == "slack"
    assert "the team starts now" in app.threads[ref]["messages"][-1].text

    # The drive runs (in the foreground here); the bridge mirrors it.
    _cli(root, "drive")
    bridge.tick()
    e1_ref, e1 = app.thread_by_title("E1 · Epic alpha")
    texts = [m.text for m in e1["messages"]]
    assert any("asks you" in t and "Which export format?" in t for t in texts)
    assert any(m.mention_owner for m in e1["messages"])
    assert e1["tags"] == ["epic", "needs-owner"]
    _, e2 = app.thread_by_title("E2 · Epic beta")
    assert e2["tags"] == ["epic", "merged"] and any("gate green" in m.text for m in e2["messages"])
    assert any(m.author == "Reviewer" for m in e2["messages"])

    # A plain reply in the epic's thread answers its only open question.
    app.say(e1_ref, "CSV only for now")
    bridge.tick()
    assert driver.human_questions(root) == []
    assert "Recorded as the answer" in app.threads[e1_ref]["messages"][-1].text
    _cli(root, "drive")
    bridge.tick()
    decision = next(json.loads(p.read_text()) for p in (root / ".specify/autopilot/decisions").glob("*.json"))
    assert decision["answer"] == "CSV only for now" and decision["decided_by"] == "product owner"
    assert app.thread_by_title("E1 · Epic alpha")[1]["tags"] == ["epic", "merged"]
    report = app.threads[ref]["messages"][-1].text
    assert f"approve land {run}" in report

    # The owner's words are in the journal, so the next developer reads them.
    journal = chat.load_thread(root, chat.epic_thread(run, "E1"))
    assert any(m["author"] == "owner" and m.get("origin") for m in journal)


def test_owner_notes_reach_the_developers(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    app.say(ref, "Keep the CSV columns in the same order as the screen.")
    note_ref = app.typed[ref][-1].ref
    bridge.tick()
    assert app.emoji == [(note_ref, "eyes")]  # seen by the team, not yet read by a developer
    assert _cli(root, "drive")[0] == 0
    state = driver.load_state(root)
    thread_md = Path(state["epics"]["E1"]["worktree"]) / ".specify/autopilot/context/thread.md"
    assert "Keep the CSV columns in the same order" in thread_md.read_text()
    bridge.tick()
    assert (note_ref, "white_check_mark") in app.emoji  # the developer read it before its next step


def test_commands_stop_resume_status(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    bridge.tick()
    ref, thread = app.run_thread(run)
    app.say(ref, "stop")
    bridge.tick()
    assert driver.stop_file(root).exists()
    app.say(ref, "Resume")
    app.say(ref, "status")
    bridge.tick()
    assert not driver.stop_file(root).exists()
    assert thread["messages"][-1].text.startswith(f"Run {run}:")


# ── delivery guarantees ──────────────────────────────────────────────────────


def test_delivery_resumes_in_order_after_an_outage(tmp_path, make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    bridge.tick()
    key = chat.run_thread(run)
    for index in range(3):
        chat.post(root, key, "autopilot", f"update {index}")
    app.fail_next = ConnectorError("slack chat.postMessage: rate limited", retryable=True, retry_after=0)
    result = bridge.tick()
    assert result["pending"] == 3 and bridge.last_error
    bridge.tick()
    _, thread = app.run_thread(run)
    assert [m.text for m in thread["messages"][-3:]] == ["update 0", "update 1", "update 2"]
    assert json.loads((root / ".specify/autopilot/chat/health.json").read_text())["ok"] is True


def test_a_backlog_is_folded_into_one_digest(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    config = _enable_chat(root)
    config["chat"]["max_posts_per_minute"] = 5
    app = FakeApp()
    bridge = bridge_mod.Bridge(root, config, app)
    bridge.tick()  # connected: the plan is posted
    bridge.recent_posts.clear()
    for index in range(30):
        chat.post(root, chat.run_thread(run), "autopilot", f"loop {index}")
    bridge.tick()
    _, thread = app.run_thread(run)
    digest = thread["messages"][-1].text
    assert digest.startswith("30 updates") and "loop 29" in digest and len(thread["messages"]) <= 4
    assert bridge.pending() == 0


def test_bad_credentials_stop_the_bridge_instead_of_looping(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _enable_chat(root)
    app = FakeApp()
    app.fail_next = ConnectorError("slack chat.postMessage: invalid_auth", fatal=True)
    code, out = bridge_mod.serve(root, config, connector=app)
    assert code == 1 and "invalid_auth" in out["error"]
    assert json.loads((root / ".specify/autopilot/chat/health.json").read_text())["ok"] is False


def test_a_new_app_needs_confirmation_before_posting_history(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    chat.post(root, chat.run_thread(run), "owner", "An old note.", kind="note")
    bridge, app = _bridge(root)
    assert bridge.tick() == {"blocked": "replay confirmation needed"} and not app.threads
    code, out, _ = _cli(root, "chat", "replay")
    assert code == 1  # needs --confirm
    assert bridge_mod.confirm_replay(root, load_config(root))["replay"] is True
    bridge, app = _bridge(root, app)
    bridge.state["connected_at"] = "2099-01-01T00:00:00+00:00"  # everything so far counts as history
    bridge.tick()
    _, thread = app.run_thread(run)
    assert all("replayed" in m.text for m in thread["messages"])


def test_status_reports_chat_health(make_project):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    assert _cli(root, "status")[1]["chat"] == {"provider": "none"}
    _enable_chat(root)
    status = _cli(root, "status")[1]["chat"]
    assert status["provider"] == "slack" and status["bridge_running"] is False


def test_failure_reasons_leave_the_machine_without_secrets_or_paths(tmp_path):
    home = str(Path.home())
    raw = (f"Traceback\n  File \"{tmp_path}/src/app.py\", line 3\nSLACK_BOT_TOKEN=xoxb-1-2-abc "
           f"Authorization: Bearer {'a' * 30} https://discord.com/api/webhooks/1/hook-token "
           f"resolve in {home}/work/proj.autopilot/E1")
    text = bridge_mod.public_text(tmp_path, raw, 1000)
    for secret in ("xoxb-1-2-abc", "a" * 30, "hook-token", str(tmp_path), home):
        assert secret not in text
    assert "\n" not in text and "./src/app.py" in text and "~/work/proj.autopilot/E1" in text
    assert len(bridge_mod.public_text(tmp_path, "x" * 500, 120)) == 120


# ── fixes from the review of the first version ───────────────────────────────


def test_unquoted_discord_ids_are_read_as_ids(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    path.write_text("chat:\n  provider: discord\n  discord:\n    forum_channel_id: 123456789012345678\n"
                    "    owner_id: 234567890123456789\n", encoding="utf-8")
    discord = config_mod.load_config(tmp_path, path)["chat"]["discord"]
    assert discord["forum_channel_id"] == "123456789012345678" and discord["owner_id"] == "234567890123456789"


def test_replay_confirmed_while_the_bridge_waits_takes_effect(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    chat.post(root, chat.run_thread(run), "owner", "An old note.", kind="note")
    bridge, app = _bridge(root)
    assert bridge.tick() == {"blocked": "replay confirmation needed"}
    bridge_mod.confirm_replay(root, load_config(root))  # `chat replay --confirm` from another process
    assert "blocked" not in bridge.tick()
    _, thread = app.run_thread(run)
    assert any("An old note." in m.text for m in thread["messages"])


def test_one_broken_thread_does_not_stop_the_others(make_project):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    bridge.tick()
    epic_key = chat.epic_thread(run, "E1")
    chat.post(root, epic_key, "dev-E1", "Starting.")
    bridge.tick()
    run_ref, _ = app.run_thread(run)
    e1_ref, _ = app.thread_by_title("E1 · Epic alpha")
    app.broken.add(run_ref)  # the owner deleted the run's thread in the app
    chat.post(root, epic_key, "dev-E1", "Halfway.")
    app.say(e1_ref, "Keep it small.")
    result = bridge.tick()
    assert app.threads[e1_ref]["messages"][-1].text == "Halfway." and result.get("pending", 0) == 0
    assert any(m["author"] == "owner" and m["text"] == "Keep it small." for m in chat.load_thread(root, epic_key))
    assert chat.run_thread(run) in bridge.last_error


def test_a_failing_command_is_answered_not_fatal(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    bridge, app = _bridge(root)
    bridge.tick()
    ref, thread = app.run_thread(run)

    def broken(*args, **kwargs):
        raise RuntimeError(f"git failed in {root}/.git: token=xoxb-1-2-abc")

    monkeypatch.setattr(driver, "approve", broken)
    app.say(ref, f"approve plan {run}")
    bridge.tick()
    reply = thread["messages"][-1].text
    assert reply.startswith("That command failed") and str(root) not in reply and "xoxb-1-2-abc" not in reply
    assert app.reactions[-1][1] is False
    app.say(ref, "status")  # the bridge is still serving, and does not redo the failed command
    bridge.tick()
    assert thread["messages"][-1].text.startswith(f"Run {run}:")


def test_the_bridge_exits_when_a_run_ends_with_nothing_merged(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _enable_chat(root)
    real = driver.run_status
    monkeypatch.setattr(driver, "run_status", lambda r: {**real(r), "stage": "finished-nothing-merged"})

    def no_sleep(_seconds):
        raise AssertionError("the bridge kept polling after the run was over")

    bridge = bridge_mod.Bridge(root, config, FakeApp())
    bridge.tick()  # connected; nothing left to deliver
    code, out = bridge_mod.serve(root, config, connector=FakeApp(), sleep=no_sleep)
    assert code == 0 and out["ok"] is True


# ── OpenBao as the token source ──────────────────────────────────────────────


def test_openbao_config_holds_references_only(tmp_path):
    from autopilot_core import config as config_mod

    path = tmp_path / "c.yml"
    long_path = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz-ca-bundle/" + "deeply/nested/" * 8 + "ca.pem"
    path.write_text("chat:\n  provider: slack\n  slack:\n    openbao_path: " + "team/" * 15 + "slack\n"
                    "  openbao:\n    address: https://bao.internal.example.com:8200\n"
                    f"    ca_cert: {long_path}\n", encoding="utf-8")
    loaded = config_mod.load_config(tmp_path, path)["chat"]  # long paths and addresses are fine
    assert loaded["openbao"]["ca_cert"] == long_path and loaded["openbao"]["mount"] == "secret"
    for bad, message in (
        ("  openbao:\n    secret_id: fake-secret-id\n", "not a setting"),
        ("  openbao:\n    address: hvs.FAKEtokenFORtests\n", "token"),
        ("  slack:\n    openbao_field: 00000000-0000-0000-0000-000000000000\n", "token"),
        ("  slack:\n    openbao_path: spec-kit/" + "0f" * 32 + "\n", "token"),  # a pasted 64-hex key
        ("  slack:\n    token_env: " + "A" * 61 + "\n", "token"),
    ):
        path.write_text("chat:\n  provider: slack\n" + bad, encoding="utf-8")
        with pytest.raises(ConfigError, match=message):
            config_mod.load_config(tmp_path, path)


def _with_openbao(root: Path) -> dict:
    _enable_chat(root)
    local = root / ".specify" / "extensions" / "autopilot" / "local-config.yml"
    local.write_text("chat:\n  slack:\n    openbao_path: spec-kit/autopilot/slack\n"
                     "  openbao:\n    address: http://127.0.0.1:8200\n", encoding="utf-8")
    return load_config(root)


def test_a_rejected_token_is_fetched_again_once_from_openbao(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _with_openbao(root)
    rotated = FakeApp()
    built = []
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: (built.append(1), rotated)[1])
    first = FakeApp()
    first.fail_next = ConnectorError("slack chat.postMessage: token_revoked", auth=True)
    code, out = bridge_mod.serve(root, config, connector=first, once=True)
    assert code == 0 and built == [1] and rotated.threads  # the new token delivered the plan
    health = json.loads((root / ".specify/autopilot/chat/health.json").read_text())
    assert health["token_source"].startswith("openbao http://127.0.0.1:8200 kv secret/spec-kit/autopilot/slack")


def test_the_openbao_refetch_happens_only_once(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _with_openbao(root)
    built = []

    def still_revoked(cfg):
        built.append(1)
        app = FakeApp()
        app.fail_next = ConnectorError("slack chat.postMessage: token_revoked", auth=True)
        return app

    monkeypatch.setattr(bridge_mod, "make_connector", still_revoked)
    first = FakeApp()
    first.fail_next = ConnectorError("slack chat.postMessage: token_revoked", auth=True)
    code, out = bridge_mod.serve(root, config, connector=first, sleep=lambda s: None)
    assert code == 1 and built == [1] and "token_revoked" in out["error"]


def test_without_openbao_a_rejected_token_stops_the_bridge(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _enable_chat(root)
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: pytest.fail("no re-fetch without OpenBao"))
    app = FakeApp()
    app.fail_next = ConnectorError("slack chat.postMessage: invalid_auth", fatal=True)
    assert bridge_mod.serve(root, config, connector=app)[0] == 1


def test_a_second_rotation_is_picked_up_too_but_not_twice_in_a_row(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    run = _plan(root)
    config = _with_openbao(root)
    app = FakeApp()  # the same chat app; each re-read brings the rotated token
    app.fail_next = ConnectorError("slack chat.postMessage: token_revoked", auth=True)
    reads = []
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: (reads.append(1), app)[1])

    def between_ticks(_seconds):
        if len(reads) == 1 and app.fail_next is None and "more news" not in str(app.threads):
            chat.post(root, chat.run_thread(run), "autopilot", "more news")
            app.fail_next = ConnectorError("slack chat.postMessage: invalid_auth", auth=True)  # rotated again
        elif len(reads) == 2:
            bridge_mod.stop_path(root).parent.mkdir(parents=True, exist_ok=True)
            bridge_mod.stop_path(root).write_text("stop\n")

    code, out = bridge_mod.serve(root, config, connector=app, sleep=between_ticks)
    assert code == 0, out
    assert len(reads) == 2  # each rotation recovered with exactly one re-read
    _, thread = app.run_thread(run)
    assert thread["messages"][-1].text == "more news"


def test_other_fatal_errors_do_not_use_openbao(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _with_openbao(root)
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: pytest.fail("missing_scope is not a token problem"))
    app = FakeApp()
    app.fail_next = ConnectorError("slack chat.postMessage: missing_scope", fatal=True)
    assert bridge_mod.serve(root, config, connector=app)[0] == 1


def test_the_bridge_waits_out_an_openbao_outage(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    _plan(root)
    config = _with_openbao(root)
    attempts, slept = [], []
    app = FakeApp()

    def sealed_then_ok(cfg):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectorError("openbao login: HTTP 503; OpenBao is sealed or unavailable", retryable=True)
        return app

    monkeypatch.setattr(bridge_mod, "make_connector", sealed_then_ok)
    code, out = bridge_mod.serve(root, config, once=True, sleep=slept.append)
    assert code == 0 and len(attempts) == 3 and app.threads
    assert len(slept) == 5 + 10  # backoff: 5 s, then 10 s
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: (_ for _ in ()).throw(
        ConnectorError("openbao login: HTTP 400 (invalid role or secret ID)", fatal=True)))
    code, out = bridge_mod.serve(root, config, sleep=slept.append)
    assert code == 1 and "400" in out["error"]  # a wrong login is not waited out
    health = json.loads((root / ".specify/autopilot/chat/health.json").read_text())
    assert health["ok"] is False and health["token_source"].startswith("openbao ")


def test_chat_check_names_the_token_source_when_the_fetch_fails(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    config = _with_openbao(root)
    monkeypatch.setattr(bridge_mod, "make_connector", lambda cfg: (_ for _ in ()).throw(
        ConnectorError("openbao login: HTTP 400", fatal=True)))
    code, out = bridge_mod.check(root, config)
    assert code == 1 and out["token_source"] == "openbao http://127.0.0.1:8200 kv secret/spec-kit/autopilot/slack#token"


# ── commands in any format (the owner's copied or quoted replies) ────────────

RUN = "r1211-tv-consumer-check"
FORMATTED_GATES = [
    f"approve land {RUN}",
    f"`approve land {RUN}`",
    f"> approve land {RUN}",
    f"&gt; approve land {RUN}",
    f"&gt; `approve land {RUN}`",
    f"*approve land {RUN}*",
    f"**approve land {RUN}**",
    f"_approve land {RUN}_",
    f"~approve land {RUN}~",
    f"approve land `{RUN}`",
    f"approve land {RUN}.",
    f"approve land `{RUN}`.",
    f"`approve land {RUN}`.",
    f"*approve* land *{RUN}*",
    f"Approve Land {RUN}!",
    f"```\napprove land {RUN}\n```",
]


def _decisions(monkeypatch):
    calls = []

    def fake_approve(root, config, gate, accept, by, via, note, expected_run, cli):
        calls.append({"gate": gate, "accept": accept, "run": expected_run, "note": note})
        return 1, {"ok": False, "error": "recorded by the test"}

    monkeypatch.setattr(driver, "approve", fake_approve)
    return calls


@pytest.mark.parametrize("mention", ["", "<@UBOT> ", "@Conductor "])
@pytest.mark.parametrize("text", FORMATTED_GATES)
def test_a_gate_command_reads_the_same_in_any_format(make_project, monkeypatch, text, mention):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    calls = _decisions(monkeypatch)
    # A mention goes after a quote marker, where the owner's chat app puts it.
    for typed in {mention + text, text.replace("approve", mention + "approve", 1)}:
        kind, action = bridge.classify(f"run-{RUN}", typed)
        assert kind == "command" and action is not None, typed
        action()
        assert calls[-1] == {"gate": "land", "accept": True, "run": RUN, "note": ""}, typed


@pytest.mark.parametrize("text, why", [
    (f"reject plan `{RUN}` too many epics", "too many epics"),
    (f"*reject plan {RUN} too many epics*", "too many epics"),
    (f"&gt; reject plan {RUN}: split E2 first.", "split E2 first."),
])
def test_a_rejection_keeps_its_reason(make_project, monkeypatch, text, why):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    calls = _decisions(monkeypatch)
    kind, action = bridge.classify(f"run-{RUN}", text)
    assert kind == "command"
    action()
    assert calls[-1] == {"gate": "plan", "accept": False, "run": RUN, "note": why}


@pytest.mark.parametrize("text", ["approve land", "`approve land`", "> approve plan", "*reject land*."])
def test_a_gate_command_without_a_run_says_what_is_missing(make_project, monkeypatch, text):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, _ = _bridge(root)
    calls = _decisions(monkeypatch)
    kind, action = bridge.classify(f"run-{run}", text)
    assert kind == "note" and action is not None  # still the owner's words for a live conductor
    reply, ok = action()
    assert not ok and "name the run" in reply and run in reply and calls == []


@pytest.mark.parametrize("text", ["ping", "`ping`", "*ping*", "> ping", "&gt; ping", "<@UBOT> ping", "ping!", "Ping."])
def test_simple_commands_read_the_same_in_any_format(make_project, text):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    kind, action = bridge.classify("run-x", text)
    assert kind == "command" and action()[0].startswith("pong")


@pytest.mark.parametrize("text", ["stop", "`stop`", "> *stop*", "&gt; stop.", "<@UBOT> `stop`"])
def test_stop_reads_the_same_in_any_format(make_project, text):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    kind, action = bridge.classify("run-x", text)
    assert kind == "command"
    action()
    assert driver.stop_file(root).exists()


@pytest.mark.parametrize("text", ["answer 001-Q1: CSV only", "`answer 001-Q1`: CSV only", "> answer `001-Q1` CSV only",
                                  "*answer* 001-Q1:CSV only", "&gt; <@UBOT> answer 001-Q1: CSV only"])
def test_an_answer_reads_the_same_in_any_format(make_project, monkeypatch, text):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    got = []
    monkeypatch.setattr(bridge, "answer", lambda qid, words: (got.append((qid, words)), ("ok", True))[1])
    kind, action = bridge.classify("run-x", text)
    assert kind == "answer"
    action()
    assert got == [("001-Q1", "CSV only")]


def test_words_that_only_mention_a_gate_stay_a_note(make_project):
    root = make_project([_epic("E1", "alpha")])
    bridge, _ = _bridge(root)
    for text in ("approved, go ahead", "I approve the plan", "> looks good", "*stop* touching the CSV export"):
        assert bridge.classify("run-x", text) == ("note", None), text


def test_the_copied_prompt_approves_the_plan_end_to_end(make_project, monkeypatch):
    root = make_project([_epic("E1", "alpha")])
    run = _cli(root, "plan-check")[1]["run_id"]
    bridge, app = _bridge(root)
    bridge.tick()
    ref, _ = app.run_thread(run)
    monkeypatch.setattr(driver, "drive_detached", lambda r, cli, integ: (0, {"started": True}))
    app.say(ref, f"&gt; <@UBOT> `approve plan {run}`.")  # quoted and copied from the bot's prompt
    bridge.tick()
    assert driver.run_status(root)["approvals"]["plan"]["via"] == "slack"
    assert "the team starts now" in app.threads[ref]["messages"][-1].text
