"""Command line.

    reconciler run PLAN.json --log FILE     record a plan and run it
    reconciler resume --log FILE            carry on with the latest run, after any kind of stop
    reconciler status --log FILE            one line per write
    reconciler show KEY --log FILE          everything known about one write
    reconciler decide KEY done|again --log FILE

The ERP is read from the environment: ERP_URL, ERP_API_KEY, ERP_API_SECRET.
Exit status: 0 finished, 2 stopped for a person, 3 waiting (run "resume" later), 1 error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from reconciler.erp import NoAnswer, Refused
from reconciler.erpnext import ERPNext
from reconciler.log import InUse, WriteLog
from reconciler.model import PlanError, load_plan
from reconciler.runner import FINISHED, NEVER, PROVEN, STOPPED, Runner

EXIT = {FINISHED: 0, STOPPED: 2}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="reconciler",
        description="Find out what happened to an ERP write whose outcome is unknown, "
        "and carry on without sending anything twice.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, running=False):
        p.add_argument("--log", required=True, help="the write log (an SQLite file)")
        if running:
            p.add_argument(
                "--resend",
                choices=(NEVER, PROVEN),
                default=NEVER,
                help="never: only label. proven: send again when the write is shown to be "
                "missing and a second copy cannot land (default: never)",
            )
            p.add_argument(
                "--settle",
                type=float,
                default=150.0,
                help="seconds after which a sent request can no longer reach the ERP (default 150)",
            )
            p.add_argument("--timeout", type=float, default=30.0, help="seconds to wait for each answer")
            p.add_argument(
                "--max-attempts",
                type=int,
                default=3,
                help="requests per write before a person is asked (default 3)",
            )
            p.add_argument("--no-wait", action="store_true", help="report 'waiting' instead of waiting")

    run = sub.add_parser("run", help="record a plan and run it")
    run.add_argument("plan")
    common(run, running=True)
    common(sub.add_parser("resume", help="carry on with the latest run"), running=True)
    common(sub.add_parser("status", help="one line per write"))
    show = sub.add_parser("show", help="everything known about one write")
    show.add_argument("key")
    common(show)
    decide = sub.add_parser("decide", help="a person's decision on a write the run stopped at")
    decide.add_argument("key")
    decide.add_argument("decision", choices=("done", "again"))
    decide.add_argument("--note", default="")
    common(decide)

    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (PlanError, Refused, NoAnswer, InUse, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _dispatch(args) -> int:
    if args.command != "run" and not os.path.exists(args.log):
        raise ValueError(f"there is no log at {args.log}")
    log = WriteLog(args.log)
    try:
        if args.command in ("run", "resume"):
            return _run(args, log)
        run_id = log.latest_run()
        if run_id is None:
            raise ValueError("the log holds no run")
        if args.command == "status":
            _status(log, run_id)
            return 0
        row = log.row_by_key(run_id, args.key)
        if row is None:
            raise ValueError(f"no write with key {args.key!r} in run {run_id}")
        if args.command == "show":
            _show(log, row)
            return 0
        if row.status != "resolved" or row.label in ("applied", "satisfied"):
            raise ValueError(f"write {args.key!r} is not waiting for a decision")
        log.decide(row, args.decision, args.note)
        print(f"{args.key}: {args.decision}")
        return 0
    finally:
        log.close()


def _run(args, log: WriteLog) -> int:
    missing = [v for v in ("ERP_URL", "ERP_API_KEY", "ERP_API_SECRET") if not os.environ.get(v)]
    if missing:
        raise ValueError("set " + ", ".join(missing))
    log.lock()
    erp = ERPNext.connect(
        os.environ["ERP_URL"], os.environ["ERP_API_KEY"], os.environ["ERP_API_SECRET"], timeout=args.timeout
    )
    if args.command == "run":
        with open(args.plan, encoding="utf-8") as f:
            writes = load_plan(json.load(f))
        run_id = log.new_run(erp.url, erp.user, writes)
    else:
        run_id = log.latest_run()
        if run_id is None:
            raise ValueError("the log holds no run to resume")
        info = log.run_info(run_id)
        if (info["erp"], info["login"]) != (erp.url, erp.user):
            raise ValueError(f"this run was made on {info['erp']} as {info['login']}")
    runner = Runner(erp, log, resend=args.resend, settle=args.settle, max_attempts=args.max_attempts)
    result = runner.run(run_id, wait=not args.no_wait)
    _status(log, run_id)
    if result.status == FINISHED:
        print("\nfinished: every write is accounted for")
    elif result.status == STOPPED:
        print(f"\nstopped at {result.key}: {result.finding.label}. {result.finding.reason}")
        print(f"see: reconciler show {result.key} --log {args.log}")
    else:
        print(f"\nwaiting at {result.key}: {result.finding.reason}")
    return EXIT.get(result.status, 3)


def _target(row) -> str:
    what = row.name or (f"(from {row.ref})" if row.ref else "")
    return f"{row.op} {row.doctype} {what}".strip()


def _status(log: WriteLog, run_id: str) -> None:
    info = log.run_info(run_id)
    rows = log.rows(run_id)
    print(f"run {run_id} on {info['erp']} as {info['login']}")
    waiting = {"planned": "not started", "prepared": "ready", "sent": "sent, not read back"}
    labels = [(r.label or waiting[r.status]) + (f" ({r.decision})" if r.decision else "") for r in rows]
    keys, width, wide = (
        max(len(x) for x in col) for col in ([r.key for r in rows], [_target(r) for r in rows], labels)
    )
    for r, label in zip(rows, labels, strict=True):
        print(
            f"{r.seq:>3}  {r.key:<{keys}}  {_target(r):<{width}}  {label:<{wide}}  {r.reason or ''}".rstrip()
        )


def _show(log: WriteLog, row) -> None:
    print(f"write {row.key}: {_target(row)}")
    if row.values:
        print("values: " + json.dumps(row.values))
    if row.key_field:
        print(f"key: {row.key_field} = {row.key_value}")
    for a in log.attempts(row):
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(a.started))
        outcome = a.outcome or "never recorded (the process stopped around the send)"
        print(f"request {a.n} at {when} UTC: {outcome}" + (f" ({a.detail})" if a.detail else ""))
    if row.label:
        print(f"label: {row.label}\nreason: {row.reason}")
        if row.decision:
            print(f"decision: {row.decision}" + (f" ({row.note})" if row.note else ""))
    if row.before and "doc" in row.before and row.values:
        was = {k: row.before["doc"].get(k) for k in row.values}
        print("before the write: " + json.dumps(was, default=str))
    if row.evidence:
        print("evidence:\n" + json.dumps(row.evidence, indent=2, default=str))
