"""Slack and Discord connectors against a fake HTTP layer: request shapes, errors, reading."""

from __future__ import annotations

import json
import urllib.parse

import pytest

import tests.extensions.autopilot.helpers  # noqa: F401  (puts the stdlib-only core on sys.path)

from autopilot_core import connector as connector_mod
from autopilot_core.connector import ConnectorError, Out, split_text
from autopilot_core.discord import DiscordConnector
from autopilot_core.slack import SlackConnector, mrkdwn


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, method, url, headers, body):
        self.calls.append({"method": method, "url": url, "headers": headers,
                           "body": json.loads(body) if body else None})
        status, payload, *extra = self.responses.pop(0)
        return status, (extra[0] if extra else {}), json.dumps(payload).encode()


def test_split_text_respects_the_limit_and_lines():
    text = "\n".join(f"line {i} " + "x" * 50 for i in range(100))
    chunks = split_text(text, 500)
    assert all(len(c) <= 500 for c in chunks) and "".join(chunks).count("line") == 100
    assert split_text("y" * 1200, 500) == ["y" * 500, "y" * 500, "y" * 200]


def test_tokens_come_from_the_environment_or_a_private_file(tmp_path, monkeypatch):
    monkeypatch.setattr(connector_mod, "SECRETS_DIR", tmp_path)
    chat = {"slack": {"token_env": "TEST_SLACK_TOKEN"}}
    monkeypatch.delenv("TEST_SLACK_TOKEN", raising=False)
    with pytest.raises(ConnectorError) as excinfo:
        connector_mod.read_token("slack", chat)
    assert excinfo.value.fatal
    (tmp_path / "slack-token").write_text("xoxb-file\n", encoding="utf-8")
    (tmp_path / "slack-token").chmod(0o644)
    with pytest.raises(ConnectorError) as excinfo:  # readable by other users: refused
        connector_mod.read_token("slack", chat)
    assert excinfo.value.fatal and "chmod 600" in str(excinfo.value) and "xoxb-file" not in str(excinfo.value)
    (tmp_path / "slack-token").chmod(0o600)
    assert connector_mod.read_token("slack", chat) == "xoxb-file"
    monkeypatch.setenv("TEST_SLACK_TOKEN", "xoxb-env")
    assert connector_mod.read_token("slack", chat) == "xoxb-env"


# ── Slack ────────────────────────────────────────────────────────────────────


def _slack(http):
    return SlackConnector({"channel_id": "C0TEAM01", "owner_id": "U0OWNER1"}, "xoxb-test", http)


def test_slack_mrkdwn_escapes_and_converts():
    assert mrkdwn("**E1** <script> & [docs](https://x.y/z)") == "*E1* &lt;script&gt; &amp; docs (<https://x.y/z>)"
    assert mrkdwn("<!channel> [a](https://x.y|<!here>)") == "&lt;!channel&gt; [a](https://x.y|&lt;!here&gt;)"


def test_slack_thread_is_a_header_with_replies_and_metadata():
    http = FakeHttp([(200, {"ok": True, "ts": "100.1"}), (200, {"ok": True, "ts": "100.2"}),
                     (200, {"ok": True, "ts": "100.3"})])
    slack = _slack(http)
    ref = slack.open_thread("E1 · Export", "🟡 in progress", ["epic", "running"],
                            Out(author="dev-E1", text="**Q**: CSV?", mention_owner=True, meta={"question": "001-Q1"}))
    assert ref == "100.1"
    header, first = http.calls[0]["body"], http.calls[1]["body"]
    assert header["text"] == "*E1 · Export*\n🟡 in progress" and "thread_ts" not in header
    assert first["thread_ts"] == "100.1" and first["username"] == "dev-E1"
    assert first["text"] == "<@U0OWNER1> *Q*: CSV?"
    assert first["metadata"] == {"event_type": "speckit_autopilot", "event_payload": {"question": "001-Q1"}}
    assert http.calls[1]["headers"]["Authorization"] == "Bearer xoxb-test"
    slack.set_status(ref, "E1 · Export", "🟢 merged", ["epic", "merged"])
    assert http.calls[2]["url"].endswith("chat.update") and http.calls[2]["body"]["ts"] == "100.1"


def test_slack_errors_are_classified():
    slack = _slack(FakeHttp([(429, {}, {"Retry-After": "7"})]))
    with pytest.raises(ConnectorError) as excinfo:
        slack.post("1.0", Out(author="lead", text="hi"))
    assert excinfo.value.retryable and excinfo.value.retry_after == 7.0
    slack = _slack(FakeHttp([(200, {"ok": False, "error": "invalid_auth"})]))
    with pytest.raises(ConnectorError) as excinfo:
        slack.post("1.0", Out(author="lead", text="hi"))
    assert excinfo.value.fatal and "xoxb" not in str(excinfo.value)
    slack = _slack(FakeHttp([(200, {"ok": False, "error": "msg_too_long"})]))
    with pytest.raises(ConnectorError) as excinfo:
        slack.post("1.0", Out(author="lead", text="hi"))
    assert not excinfo.value.fatal and not excinfo.value.retryable


def test_slack_reads_only_new_replies_after_the_cursor():
    page = {"ok": True, "messages": [
        {"ts": "100.1", "user": "U0BOT", "bot_id": "B1", "text": "header"},
        {"ts": "100.2", "user": "U0OWNER1", "text": "old"},
        {"ts": "100.4", "user": "U0OWNER1", "text": "approve plan r1127-ab12"},
        {"ts": "100.3", "bot_id": "B1", "subtype": "bot_message", "text": "bot reply"},
    ]}
    http = FakeHttp([(200, page)])
    messages, cursor = _slack(http).fetch("100.1", "100.2")
    assert [m.text for m in messages] == ["bot reply", "approve plan r1127-ab12"]
    assert [m.is_bot for m in messages] == [True, False] and cursor == "100.4"
    query = urllib.parse.parse_qs(urllib.parse.urlparse(http.calls[0]["url"]).query)
    assert http.calls[0]["method"] == "GET" and query["ts"] == ["100.1"] and query["oldest"] == ["100.2"]


def test_slack_top_level_listening_starts_now():
    messages, cursor = _slack(FakeHttp([])).fetch_top_level(None)
    assert messages == [] and float(cursor) > 0


# ── Discord ──────────────────────────────────────────────────────────────────


@pytest.fixture
def secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(connector_mod, "SECRETS_DIR", tmp_path)
    return tmp_path


def _store(folder, name, text):
    """A secret file as the user creates it: private (mode 600)."""
    path = folder / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _discord(http):
    return DiscordConnector({"forum_channel_id": "555", "owner_id": "42"}, "bot-token", http)


def test_discord_creates_the_webhook_once_and_keeps_it_private(secrets):
    http = FakeHttp([(200, []), (200, {"id": "9", "token": "hook-secret"})])
    discord = _discord(http)
    assert discord.webhook() == {"id": "9", "token": "hook-secret"}
    stored = secrets / "discord-webhook-555.json"
    assert json.loads(stored.read_text())["token"] == "hook-secret"
    assert oct(stored.stat().st_mode & 0o777) == "0o600"
    assert _discord(FakeHttp([])).webhook()["id"] == "9"  # read back, no API call


def test_discord_posts_are_forum_threads_with_speakers_and_tags(secrets):
    _store(secrets, "discord-webhook-555.json", json.dumps({"id": "9", "token": "t"}))
    forum = {"type": 15, "available_tags": [{"id": "1", "name": "epic"}, {"id": "2", "name": "running"}]}
    http = FakeHttp([(200, forum), (200, {"id": "700", "channel_id": "700"}), (200, {"id": "701"}), (200, {"id": "702"})])
    discord = _discord(http)
    ref = discord.open_thread("E1 · Export", "", ["epic", "running"],
                              Out(author="dev-E1", text="CSV?", mention_owner=True))
    assert ref == "700"
    create = http.calls[1]
    assert "/webhooks/9/t?" in create["url"] and "Authorization" not in create["headers"]
    assert create["body"]["thread_name"] == "E1 · Export" and create["body"]["applied_tags"] == ["1", "2"]
    assert create["body"]["username"] == "dev-E1" and create["body"]["content"] == "<@42> CSV?"
    assert create["body"]["allowed_mentions"] == {"users": ["42"]}
    discord.post(ref, Out(author="lead", text="Use CSV.\n" * 300))
    assert "thread_id=700" in http.calls[2]["url"] and http.calls[2]["body"]["allowed_mentions"] == {"parse": []}


def test_discord_unarchives_a_quiet_post_before_writing(secrets):
    _store(secrets, "discord-webhook-555.json", json.dumps({"id": "9", "token": "t"}))
    http = FakeHttp([(400, {"code": 50083, "message": "Thread is archived"}), (200, {}), (200, {"id": "702"})])
    assert _discord(http).post("700", Out(author="lead", text="still here")) == ["702"]
    assert http.calls[1]["method"] == "PATCH" and http.calls[1]["body"] == {"archived": False}


def test_discord_errors_never_reveal_the_webhook_token(secrets):
    _store(secrets, "discord-webhook-555.json", json.dumps({"id": "9", "token": "hook-secret"}))
    http = FakeHttp([(401, {"code": 0, "message": "401: Unauthorized"})])
    with pytest.raises(ConnectorError) as excinfo:
        _discord(http).post("700", Out(author="lead", text="x"))
    assert excinfo.value.fatal and "hook-secret" not in str(excinfo.value)


def test_discord_replaces_a_deleted_webhook(secrets):
    _store(secrets, "discord-webhook-555.json", json.dumps({"id": "9", "token": "leaked"}))
    http = FakeHttp([(404, {"code": 10015, "message": "Unknown Webhook"}), (200, []),
                     (200, {"id": "10", "token": "fresh"}), (200, {"id": "702"})])
    assert _discord(http).post("700", Out(author="lead", text="x")) == ["702"]
    assert "/webhooks/10/fresh?" in http.calls[-1]["url"]
    assert json.loads((secrets / "discord-webhook-555.json").read_text())["token"] == "fresh"


def test_discord_reads_replies_in_order(secrets):
    page = [
        {"id": "905", "type": 0, "author": {"id": "42"}, "content": "approve land r1127-ab12"},
        {"id": "903", "type": 0, "author": {"id": "7", "bot": True}, "webhook_id": "9", "content": "lead says"},
        {"id": "904", "type": 7, "author": {"id": "8"}, "content": "joined"},
    ]
    http = FakeHttp([(200, page)])
    messages, cursor = _discord(http).fetch("700", None)
    assert [m.ref for m in messages] == ["903", "905"] and messages[0].is_bot and not messages[1].is_bot
    assert cursor == "905" and "after=700" in http.calls[0]["url"]
    assert http.calls[0]["headers"]["Authorization"] == "Bot bot-token"


def test_discord_rate_limit_uses_retry_after(secrets):
    http = FakeHttp([(429, {"retry_after": 1.5, "message": "slow down"})])
    with pytest.raises(ConnectorError) as excinfo:
        _discord(http).fetch("700", "800")
    assert excinfo.value.retryable and excinfo.value.retry_after == 1.5


def test_discord_rate_limit_and_outage_errors_hide_the_webhook_token(secrets):
    _store(secrets, "discord-webhook-555.json", json.dumps({"id": "9", "token": "hook-secret"}))
    http = FakeHttp([(429, {"retry_after": 1}), (503, {})])
    for _ in range(2):
        with pytest.raises(ConnectorError) as excinfo:
            _discord(http).post("700", Out(author="lead", text="x"))
        assert excinfo.value.retryable and "hook-secret" not in str(excinfo.value)
        assert "/webhooks/9/***" in str(excinfo.value)


def test_discord_status_change_unarchives_a_quiet_post(secrets):
    forum = {"type": 15, "available_tags": [{"id": "1", "name": "epic"}, {"id": "3", "name": "merged"}]}
    http = FakeHttp([(200, forum), (400, {"code": 50083, "message": "Thread is archived"}), (200, {})])
    _discord(http).set_status("700", "E1 · Export", "", ["epic", "merged"])
    assert http.calls[-1]["method"] == "PATCH"
    assert http.calls[-1]["body"] == {"applied_tags": ["1", "3"], "archived": False}


def test_slack_reads_replies_sent_to_the_channel_too_or_with_a_file():
    page = {"ok": True, "messages": [
        {"ts": "100.2", "user": "U0OWNER1", "subtype": "thread_broadcast", "text": "approve land r1127-ab12"},
        {"ts": "100.3", "user": "U0OWNER1", "subtype": "file_share", "text": "see the mockup"},
        {"ts": "100.4", "user": "U0OTHER1", "subtype": "channel_join", "text": "joined"},
        {"ts": "100.5", "subtype": "message_changed", "text": ""},
    ]}
    messages, cursor = _slack(FakeHttp([(200, page)])).fetch("100.1", None)
    assert [m.text for m in messages] == ["approve land r1127-ab12", "see the mockup"] and cursor == "100.5"


def test_http_never_follows_redirects_and_survives_broken_responses(monkeypatch):
    import http.client
    import urllib.error

    class Opener:
        def __init__(self, error):
            self.error = error

        def open(self, request, timeout):
            raise self.error

    redirect = urllib.error.HTTPError("https://slack.com/api/x", 302, "Found", {"Location": "http://evil/"}, None)
    for error in (redirect, http.client.IncompleteRead(b"partial")):
        monkeypatch.setattr(connector_mod, "_OPENER", Opener(error))
        with pytest.raises(ConnectorError) as excinfo:
            connector_mod.urllib_http("GET", "https://slack.com/api/x", {"Authorization": "Bearer xoxb-t"}, None)
        assert excinfo.value.retryable and "xoxb-t" not in str(excinfo.value)
    assert connector_mod._NoRedirect().redirect_request(None, None, 302, "", {}, "http://evil/") is None



# ── OpenBao ──────────────────────────────────────────────────────────────────
# Every secret below is an obviously fake value.

FAKE_ROLE_ID = "fake-role-id-for-tests"
FAKE_SECRET_ID = "fake-secret-id-for-tests"
FAKE_BAO_TOKEN = "hvs.FAKEclientTOKENforTESTS"
FAKE_BOT_TOKEN = "xoxb-fake-bot-token-from-openbao"


def _bao_chat(**openbao):
    return {
        "provider": "slack",
        "slack": {"channel_id": "C0TEAM01", "owner_id": "U0OWNER1", "token_env": "TEST_SLACK_TOKEN",
                  "openbao_path": "spec-kit/autopilot/slack", "openbao_field": "token"},
        "openbao": {"address": "http://127.0.0.1:8200", "mount": "secret", "approle_mount": "approle",
                    "namespace": "", "ca_cert": "", **openbao},
    }


@pytest.fixture
def approle(secrets):
    return _store(secrets, "openbao-approle.json",
                  json.dumps({"role_id": FAKE_ROLE_ID, "secret_id": FAKE_SECRET_ID}))


def _bao_ok(revoke=(204, {})):
    return FakeHttp([(200, {"auth": {"client_token": FAKE_BAO_TOKEN, "lease_duration": 60}}),
                     (200, {"data": {"data": {"token": FAKE_BOT_TOKEN}, "metadata": {"version": 3}}}),
                     revoke])


def _no_secret_in(text):
    for secret in (FAKE_SECRET_ID, FAKE_ROLE_ID, FAKE_BAO_TOKEN, FAKE_BOT_TOKEN, "xoxb-env-must-not-be-used"):
        assert secret not in text


def test_openbao_login_read_revoke(approle, monkeypatch):
    from autopilot_core import openbao

    monkeypatch.setenv("TEST_SLACK_TOKEN", "xoxb-env-must-not-be-used")  # OpenBao wins when configured
    http = _bao_ok()
    token, warning = connector_mod.resolve_token("slack", _bao_chat(), http)
    assert token == FAKE_BOT_TOKEN and warning == ""
    login, read, revoke = http.calls
    assert login["method"] == "POST" and login["url"] == "http://127.0.0.1:8200/v1/auth/approle/login"
    assert login["body"] == {"role_id": FAKE_ROLE_ID, "secret_id": FAKE_SECRET_ID}
    assert "X-Vault-Token" not in login["headers"]
    assert read["method"] == "GET" and read["url"] == "http://127.0.0.1:8200/v1/secret/data/spec-kit/autopilot/slack"
    assert read["headers"]["X-Vault-Token"] == FAKE_BAO_TOKEN
    assert revoke["url"].endswith("/v1/auth/token/revoke-self") and revoke["headers"]["X-Vault-Token"] == FAKE_BAO_TOKEN
    source = connector_mod.token_source("slack", _bao_chat())
    assert source == "openbao http://127.0.0.1:8200 kv secret/spec-kit/autopilot/slack#token"
    assert openbao.LOGIN_FILE == "openbao-approle.json"


def test_openbao_failure_is_an_error_without_fallback_or_secrets(approle, secrets, monkeypatch):
    monkeypatch.setenv("TEST_SLACK_TOKEN", "xoxb-env-must-not-be-used")
    _store(secrets, "slack-token", "xoxb-env-must-not-be-used")
    cases = [
        ([(400, {"errors": ["invalid role or secret ID"]})], "role_id and secret_id"),
        ([(200, {"auth": {"client_token": FAKE_BAO_TOKEN}}),
          (403, {"errors": [f"permission denied for {FAKE_BAO_TOKEN}"]}), (204, {})], "policy"),
        ([(307, {})], "HTTP 307"),
        ([(503, {"errors": ["Vault is sealed"]})], "sealed"),
    ]
    for responses, hint in cases:
        http = FakeHttp(responses)
        with pytest.raises(ConnectorError) as excinfo:
            connector_mod.resolve_token("slack", _bao_chat(), http)
        assert hint in str(excinfo.value)
        _no_secret_in(str(excinfo.value))
        assert not http.responses  # a failed read still revoked the login token
    assert excinfo.value.retryable and not excinfo.value.fatal  # sealed: try again later


def test_a_failed_revoke_keeps_the_token_and_warns(approle):
    http = _bao_ok(revoke=(403, {"errors": ["permission denied"]}))
    token, warning = connector_mod.resolve_token("slack", _bao_chat(), http)
    assert token == FAKE_BOT_TOKEN and "revoke" in warning and "revoke-self" in warning
    _no_secret_in(warning)


def test_a_missing_field_names_the_path_not_the_values(approle):
    http = FakeHttp([(200, {"auth": {"client_token": FAKE_BAO_TOKEN}}),
                     (200, {"data": {"data": {"bot": FAKE_BOT_TOKEN}}}), (204, {})])
    with pytest.raises(ConnectorError) as excinfo:
        connector_mod.resolve_token("slack", _bao_chat(), http)
    assert excinfo.value.fatal and "no string field 'token'" in str(excinfo.value)
    _no_secret_in(str(excinfo.value))


@pytest.mark.parametrize("address, problem", [
    ("http://10.0.0.5:8200", "plain http"),
    ("http://bao.example:8200", "plain http"),
    ("ftp://127.0.0.1", "https://"),
    ("https://user:pw@bao.example", "scheme://host:port"),
    ("https://bao.example/v1/x", "scheme://host:port"),
    ("", "empty"),
])
def test_openbao_addresses_must_be_safe(approle, address, problem):
    with pytest.raises(ConnectorError) as excinfo:
        connector_mod.resolve_token("slack", _bao_chat(address=address), FakeHttp([]))
    assert problem in str(excinfo.value) and excinfo.value.fatal


def test_openbao_paths_cannot_escape(approle):
    for chat in (_bao_chat(mount="../sys"), _bao_chat(approle_mount="a b")):
        with pytest.raises(ConnectorError):
            connector_mod.resolve_token("slack", chat, FakeHttp([]))
    chat = _bao_chat()
    chat["slack"]["openbao_path"] = "spec-kit/../../sys/raw"
    with pytest.raises(ConnectorError, match="openbao_path"):
        connector_mod.resolve_token("slack", chat, FakeHttp([]))
    https = FakeHttp(_bao_ok().responses)
    assert connector_mod.resolve_token("slack", _bao_chat(address="https://bao.internal:8200/"), https)[0]
    assert https.calls[0]["url"] == "https://bao.internal:8200/v1/auth/approle/login"


def test_the_approle_file_must_be_private_and_is_never_echoed(secrets):
    with pytest.raises(ConnectorError, match="no OpenBao AppRole login"):
        connector_mod.resolve_token("slack", _bao_chat(), FakeHttp([]))
    path = _store(secrets, "openbao-approle.json", f"role {FAKE_ROLE_ID} secret {FAKE_SECRET_ID}")  # not JSON
    with pytest.raises(ConnectorError) as excinfo:
        connector_mod.resolve_token("slack", _bao_chat(), FakeHttp([]))
    assert "role_id and secret_id" in str(excinfo.value)
    _no_secret_in(str(excinfo.value))
    path.write_text(json.dumps({"role_id": FAKE_ROLE_ID, "secret_id": FAKE_SECRET_ID}), encoding="utf-8")
    path.chmod(0o640)
    with pytest.raises(ConnectorError, match="chmod 600"):
        connector_mod.resolve_token("slack", _bao_chat(), FakeHttp([]))
    path.chmod(0o600)
    elsewhere = secrets / "elsewhere.json"
    path.rename(elsewhere)
    path.symlink_to(elsewhere)  # a planted link is never followed
    with pytest.raises(ConnectorError, match="symbolic link"):
        connector_mod.resolve_token("slack", _bao_chat(), FakeHttp([]))
    path.unlink()
    elsewhere.rename(path)
    path.chmod(0o000)
    with pytest.raises(ConnectorError) as excinfo:  # unreadable: the real reason, not "a link"
        connector_mod.resolve_token("slack", _bao_chat(), FakeHttp([]))
    assert "symbolic link" not in str(excinfo.value)
    path.chmod(0o600)


def test_make_connector_uses_openbao_and_reports_the_revoke_warning(approle):
    config = {"chat": _bao_chat()}
    slack = connector_mod.make_connector(config, http=FakeHttp([]), bao_http=_bao_ok(revoke=(500, {})))
    assert slack.token == FAKE_BOT_TOKEN and "revoke" in slack.token_warning


def test_a_bad_ca_bundle_is_reported(tmp_path):
    with pytest.raises(ConnectorError, match="not a file"):
        connector_mod.make_http(str(tmp_path / "missing.pem"))
    (tmp_path / "bad.pem").write_text("not a certificate", encoding="utf-8")
    with pytest.raises(ConnectorError, match="cannot load"):
        connector_mod.make_http(str(tmp_path / "bad.pem"))


def test_odd_openbao_responses_are_clean_errors(approle):
    for responses in (
        [(200, {"auth": []})],
        [(200, {"auth": {"client_token": FAKE_BAO_TOKEN}}), (200, {"data": "not a mapping"}), (204, {})],
        [(200, {"auth": {"client_token": FAKE_BAO_TOKEN}}), (200, {"data": {"token": FAKE_BOT_TOKEN}}), (204, {})],
    ):
        with pytest.raises(ConnectorError) as excinfo:
            connector_mod.resolve_token("slack", _bao_chat(), FakeHttp(responses))
        _no_secret_in(str(excinfo.value))


def test_the_token_source_matches_what_is_read():
    chat = _bao_chat(mount="")
    assert connector_mod.token_source("slack", chat) == "openbao http://127.0.0.1:8200 kv secret/spec-kit/autopilot/slack#token"


def test_only_a_rejected_token_counts_as_an_auth_error():
    for error, auth in (("invalid_auth", True), ("token_revoked", True), ("missing_scope", False)):
        with pytest.raises(ConnectorError) as excinfo:
            _slack(FakeHttp([(200, {"ok": False, "error": error})])).post("1.0", Out(author="lead", text="hi"))
        assert excinfo.value.auth is auth and excinfo.value.fatal
