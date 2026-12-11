#!/usr/bin/env python3
"""Spec Kit autopilot: deterministic conductor, scheduler and gate.

Usage (from the project root, or an epic worktree for the pipe commands):

  Conductor (main checkout)
    autopilot.py preflight [--requirements DIR] [--baseline]
    autopilot.py plan-check [--reset] [--name SLUG]
    autopilot.py approve plan|land [--reject] [--note TEXT] [--run RUN_ID] [--no-act] [--evidence MSG_ID]
                                 the product owner's verdict; approving the plan
                                 starts a detached drive, approving land lands
    autopilot.py drive [--integration KEY] [--detach]   (needs an approved plan)
    autopilot.py status          stage, live drive, epic table, recent events
    autopilot.py stop | unstop   ask the drive to start no new pipes / undo
    autopilot.py report
    autopilot.py land [--verified]   (needs an approved final merge; --verified: run.land_approval
                                 verified lands without the owner when every check holds)
    autopilot.py final-review --verdict pass|fail --summary "..."   the conductor's whole-change review
    autopilot.py new-run         archive a finished run before planning the next
    autopilot.py reset EPIC_ID
    autopilot.py answer QUESTION_ID --text "..."   the product owner answers

  Conductor (the session that planned the run; see /speckit.autopilot.run)
    autopilot.py conductor watch [--timeout SEC]   mark the session open; wait for work
    autopilot.py conductor decide EPIC retry|give-up|escalate --note "..."
    autopilot.py conductor answer QUESTION_ID --text "..." [--rationale "..."] [--applies-to epic]
    autopilot.py conductor answer QUESTION_ID --owner --why "..." --text "<recommendation>" [--option "..."]
    autopilot.py conductor say [--epic EPIC] --text "..."   a note to the team (and the chat)
    autopilot.py conductor detach                  the session is closing

  Team chat (Slack or Discord; see chat in autopilot-config.yml)
    autopilot.py chat check [--hello]     credentials, permissions, owner ID; post a hello
    autopilot.py chat bridge [--detach] [--once]   mirror threads, take the owner's replies
    autopilot.py chat stop | status
    autopilot.py chat replay --confirm    allow a newly connected app to post the history

  Pipe (inside one epic's checkout; used by the autopilot-epic workflow)
    autopilot.py consult --stage spec|design|build  file questions for the lead
    autopilot.py record --stage spec|design|build   publish the lead's answers
    autopilot.py check-spec
    autopilot.py gate
    autopilot.py decide
    autopilot.py progress --step NAME      a step starts: post its status line (never fails)
    autopilot.py chat ask "One question?" [--context ...] [--option ...] [--recommend ...]
    autopilot.py chat post --status "One line"   the developer's own status line
    autopilot.py chat post "text" | reply --to ID "text" | react --to ID ✅ | upload FILE [--title ...]
    autopilot.py chat inbox | ping          new owner messages for you (marks them read); is the bridge up
    autopilot.py pipe-result

  Setup
    autopilot.py checks          run the configured gate checks once

Every command prints one JSON object on stdout. Exit status is 0 on success;
1 means the step must stop the workflow (a failed precondition or a pipe that
did not pass). Progress goes to stderr and .specify/autopilot/log.jsonl.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Running from an epic worktree must not leave __pycache__ files next to the
# copied extension (they would look like new work to the gate).
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from autopilot_core import bridge, chat, conductor, driver, gate, progress, team, tools  # noqa: E402
from autopilot_core.connector import ConnectorError  # noqa: E402
from autopilot_core.config import ConfigError, load_config  # noqa: E402
from autopilot_core.spec import FeatureError  # noqa: E402
from autopilot_core.util import GitError, hide_env, repo_root  # noqa: E402


def _emit(code: int, payload: dict) -> int:
    print(json.dumps(payload, indent=None, sort_keys=False))
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autopilot.py", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("--requirements", default=os.environ.get("AUTOPILOT_REQUIREMENTS", ""))
    pre.add_argument("--baseline", action="store_true", help="also run the gate checks on HEAD")
    plan = sub.add_parser("plan-check")
    plan.add_argument("--reset", action="store_true")
    plan.add_argument("--name", default="", help="a short kebab-case name for the run (<= 30 chars), "
                      "e.g. market-data: the run ID becomes r<MMDD>-<name>")
    drv = sub.add_parser("drive")
    drv.add_argument("--integration", default=os.environ.get("AUTOPILOT_INTEGRATION", ""))
    drv.add_argument("--detach", action="store_true", help="start in the background and return immediately")
    for name in ("status", "report", "new-run", "stop", "unstop", "check-spec", "gate", "decide",
                 "pipe-result", "checks"):
        sub.add_parser(name)
    landing = sub.add_parser("land")
    landing.add_argument("--verified", action="store_true",
                         help="run.land_approval: verified: land without the owner when every check holds")
    appr = sub.add_parser("approve", help="record the product owner's verdict on a gate")
    appr.add_argument("gate", choices=["plan", "land"])
    appr.add_argument("--reject", action="store_true")
    appr.add_argument("--note", default="")
    appr.add_argument("--run", default="",
                      help="the run being approved: its ID or its name (must be the current run)")
    appr.add_argument("--via", default="agent chat")
    appr.add_argument("--no-act", action="store_true", help="only record: do not start the drive / land")
    appr.add_argument("--evidence", default="",
                      help="a free-form verdict: the journal ID of the owner's own message it rests on")
    final = sub.add_parser("final-review", help="the conductor's review of the whole change against the specs")
    final.add_argument("--verdict", required=True, choices=["pass", "fail"])
    final.add_argument("--summary", required=True)
    reset = sub.add_parser("reset")
    reset.add_argument("epic_id")
    for name in ("consult", "record"):
        step = sub.add_parser(name)
        step.add_argument("--stage", default="build", choices=["spec", "design", "build"])
    talk = sub.add_parser("chat", help="team chat: check, bridge, stop, replay, status; agents: post, ask")
    talk.add_argument("action", choices=["check", "bridge", "stop", "replay", "status", "post", "ask", "reply",
                                         "react", "upload", "inbox", "ping"])
    talk.add_argument("text", nargs="?", default="",
                      help="post/reply: the text; ask: the one question; react: the emoji; upload: the file")
    talk.add_argument("--to", default="", help="reply/react: the journal message ID")
    talk.add_argument("--epic", default="", help="post/upload (conductor): that epic's thread")
    talk.add_argument("--title", default="", help="upload: what the file is")
    talk.add_argument("--status", action="store_true", help="post: a one-line status line (also sent to the channel)")
    talk.add_argument("--context", default="", help="ask: the background the conductor reads")
    talk.add_argument("--option", action="append", default=[], help="ask: an option (repeat)")
    talk.add_argument("--recommend", default="", help="ask: your preferred option and why")
    talk.add_argument("--not-blocking", action="store_true", help="ask: the question blocks nothing")
    talk.add_argument("--detach", action="store_true", help="bridge: start in the background")
    talk.add_argument("--once", action="store_true", help="bridge: one tick, then exit")
    talk.add_argument("--hello", action="store_true", help="check: also post a hello thread")
    talk.add_argument("--confirm", action="store_true", help="replay: confirm posting the journal's history")
    lead = sub.add_parser("conductor", help="the conductor session: watch, decide, answer, say, detach")
    lead.add_argument("action", choices=["watch", "decide", "answer", "say", "detach"])
    lead.add_argument("target", nargs="?", default="", help="decide: the epic; answer: the question ID")
    lead.add_argument("verdict", nargs="?", default="", help="decide: retry, give-up or escalate")
    lead.add_argument("--timeout", type=float, default=540, help="watch: seconds to wait at most")
    lead.add_argument("--note", default="", help="decide: what you found and what happens next")
    lead.add_argument("--text", default="")
    lead.add_argument("--rationale", default="")
    lead.add_argument("--applies-to", default="program", choices=["program", "epic"])
    lead.add_argument("--owner", action="store_true", help="answer: hand the question to the product owner")
    lead.add_argument("--why", default="", help="answer --owner: why it is a product decision")
    lead.add_argument("--option", action="append", default=[], help="answer --owner: an option (repeat)")
    lead.add_argument("--epic", default="", help="say: post in this epic's thread (default: the run thread)")
    prog = sub.add_parser("progress", help="a pipe step starts: post its status line (never fails)")
    prog.add_argument("--step", required=True)
    ans = sub.add_parser("answer", help="record the product owner's answer to a question")
    ans.add_argument("question_id")
    ans.add_argument("--text", required=True)
    return parser


def _chat(root: Path, config: dict, args: argparse.Namespace) -> tuple[int, dict]:
    if args.action == "ask":
        out = team.ask(root, config, args.text, args.context, args.option, args.recommend,
                       blocking=not args.not_blocking)
        return (0 if out["ok"] else 1), out
    if args.action in ("post", "reply", "react", "upload", "inbox", "ping"):
        try:
            if args.action == "post":
                if args.status:
                    return 0, progress.post_from_pipe(root, config, args.text)
                return 0, tools.post(root, config, args.text, epic=args.epic)
            if args.action == "reply":
                return 0, tools.reply(root, config, args.to, args.text)
            if args.action == "react":
                return 0, tools.react(root, config, args.to, args.text)
            if args.action == "upload":
                return 0, tools.upload(root, config, args.text, epic=args.epic, title=args.title)
            if args.action == "inbox":
                return 0, tools.inbox(root, config)
            return 0, tools.ping(root, config)
        except tools.ToolError as exc:
            return 1, {"ok": False, "error": str(exc)}
    if args.action == "check":
        return bridge.check(root, config, hello=args.hello)
    if args.action == "bridge":
        if args.detach:
            return 0, bridge.ensure_running(root, config)
        if config["chat"]["provider"] == "none":
            return 1, {"ok": False, "error": "chat.provider is none"}
        return bridge.serve(root, config, once=args.once)
    if args.action == "stop":
        return 0, bridge.stop(root)
    if args.action == "replay":
        if not args.confirm:
            return 1, {"ok": False, "error": "replaying posts the whole journal history to the chat app; "
                       "run again with --confirm once the product owner agreed"}
        return 0, bridge.confirm_replay(root, config)
    return 0, chat.health(root, config)


def _conductor(root: Path, config: dict, args: argparse.Namespace) -> tuple[int, dict]:
    if args.action == "watch":
        return 0, driver.watch(root, timeout=max(0.0, min(args.timeout, 590)))
    if args.action == "detach":
        return 0, conductor.detach(root)
    conductor.heartbeat(root)  # the session is at work: nobody stands in for it meanwhile
    try:
        if args.action == "answer":
            return 0, conductor.answer(driver.checkouts(root), args.target, args.text, args.rationale,
                                       args.applies_to, args.owner, args.why, args.option)
        state = driver.load_state(root)
        if args.action == "decide":
            return 0, conductor.decide(root, state, args.target, args.verdict, args.note,
                                       config["pipe"]["max_attempts"])
        if not args.text.strip():
            raise ValueError("say needs --text")
        run = driver.run_id(state)
        if args.epic and args.epic not in state["epics"]:
            raise ValueError(f"unknown epic {args.epic}")
        thread = chat.epic_thread(run, args.epic) if args.epic else chat.run_thread(run)
        chat.post(root, thread, "conductor", args.text.strip(), kind="note",
                  meta={"epic": args.epic} if args.epic else {})
        return 0, {"ok": True, "thread": thread}
    except ValueError as exc:
        return 1, {"ok": False, "error": str(exc)}


def _journal_answer(root: Path, result: dict, question_id: str, text: str) -> None:
    """An answer given in the agent chat also belongs in the epic's thread."""
    state = driver.load_state(root) if (root / ".specify" / "autopilot" / "state.json").is_file() else None
    if not state or not result.get("epic"):
        return
    thread = chat.epic_thread(driver.run_id(state), result["epic"])
    chat.safe_post(root, thread, "owner", f"{question_id}: {text.strip()}", kind="answer",
                   meta={"question": question_id, "epic": result["epic"]})


def subcommands() -> set[str]:
    action = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    return set(action.choices)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        root = repo_root(Path.cwd())
        config = load_config(root)
        # Only the bridge reads a chat token (in this process); no agent, check or test run gets it.
        hide_env(*(str(config["chat"][p].get("token_env") or "") for p in ("slack", "discord")),
                 str(config["chat"]["slack"].get("app_token_env") or ""),
                 *(str((r or {}).get("token_env") or "") for r in config["chat"]["slack"].get("roles", {}).values()))
        if args.command == "preflight":
            return _emit(*driver.preflight(root, config, args.requirements, args.baseline))
        if args.command == "plan-check":
            code, out = driver.plan_check(root, config, reset=args.reset, name=args.name)
            if code == 0:
                out["chat"] = bridge.ensure_running(root, config)  # gate 1 can be answered in chat
            return _emit(code, out)
        if args.command == "drive":
            if args.detach:
                code, out = driver.drive_detached(root, Path(__file__).resolve(), args.integration)
                out["chat"] = bridge.ensure_running(root, config)
                return _emit(code, out)
            return _emit(*driver.drive(root, config, integration=args.integration))
        if args.command == "status":
            return _emit(0, driver.run_status(root))
        if args.command == "stop":
            path = driver.stop_file(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("stop requested\n", encoding="utf-8")
            return _emit(0, {"stop_requested": True})
        if args.command == "unstop":
            return _emit(0, driver.unstop(root))
        if args.command == "approve":
            code, out = driver.approve(
                root, config, args.gate, accept=not args.reject, via=args.via, note=args.note,
                expected_run=args.run, cli=Path(__file__).resolve(), act=not args.no_act, evidence=args.evidence,
            )
            if code == 0 and not args.no_act:
                out["chat"] = bridge.ensure_running(root, config)
            return _emit(code, out)
        if args.command == "chat":
            return _emit(*_chat(root, config, args))
        if args.command == "conductor":
            return _emit(*_conductor(root, config, args))
        if args.command == "new-run":
            return _emit(*driver.new_run(root))
        if args.command == "report":
            return _emit(*driver.report(root, config))
        if args.command == "land":
            return _emit(*(driver.verified_land(root, config) if args.verified else driver.land(root, config)))
        if args.command == "final-review":
            return _emit(*driver.record_final_review(root, args.verdict, args.summary))
        if args.command == "reset":
            return _emit(*driver.reset_epic(root, config, args.epic_id))
        if args.command == "progress":
            return _emit(0, progress.step(root, config, args.step))
        if args.command == "consult":
            return _emit(0, team.collect(root, config, args.stage))
        if args.command == "record":
            return _emit(0, team.record(root, config, args.stage))
        if args.command == "answer":
            code, out = driver.answer(root, args.question_id, args.text)
            if code == 0:
                _journal_answer(root, out, args.question_id, args.text)
            return _emit(code, out)
        if args.command == "check-spec":
            return _emit(*gate.check_spec(root, config))
        if args.command == "gate":
            return _emit(0, gate.run_gate(root, config))
        if args.command == "decide":
            return _emit(0, gate.decide(root, config))
        if args.command == "pipe-result":
            return _emit(*gate.pipe_result(root))
        if args.command == "checks":
            results = gate.checks_only(root, config, None)
            return _emit(0 if all(r["passed"] for r in results) else 1, {"checks": results})
    except (ConfigError, FeatureError, GitError, gate.GateError, driver.DriverError, team.TeamError,
            ConnectorError) as exc:
        print(f"[autopilot] error: {exc}", file=sys.stderr)
        return _emit(1, {"ok": False, "error": str(exc)})
    parser.error(f"unknown command {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
