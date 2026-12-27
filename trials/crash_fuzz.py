"""Kill the reconciler's process at random moments, start it again, and check the ERP afterwards.

    python trials/crash_fuzz.py site.json --runs 40
    python trials/crash_fuzz.py site.json --restart-backend path/to/compose/dir --runs 6

The first form runs each plan through the command line in a child process, kills that process
without warning after a random delay, and runs "resume" until it finishes. Some requests are
broken by the proxy as well. The second form leaves the process alone and kills the ERP's backend
container in the middle of each run, then starts it again (it expects frappe_docker's compose file).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import run_trials as T  # noqa: E402
from faultproxy import FaultProxy  # noqa: E402

from reconciler.erp import NoAnswer, Refused  # noqa: E402
from reconciler.log import NO_ANSWER, RESOLVED, WriteLog  # noqa: E402
from reconciler.runner import FINISHED, PROVEN  # noqa: E402


def killed_runs(site: T.Site, args) -> list[dict]:
    proxy = FaultProxy(site.cfg["url"])
    env = {
        **os.environ,
        "PYTHONPATH": str(HERE.parent / "src"),
        "ERP_URL": proxy.url,
        "ERP_API_KEY": site.cfg["agent"]["api_key"],
        "ERP_API_SECRET": site.cfg["agent"]["api_secret"],
    }
    options = [
        "--resend",
        "proven",
        "--settle",
        str(args.settle),
        "--timeout",
        str(args.timeout),
        "--max-attempts",
        "40",
    ]
    folder = Path(tempfile.mkdtemp(prefix="reconciler-fuzz-"))
    results = []
    for seed in range(args.runs):
        rng = random.Random(f"{T.RUN}-fuzz-{seed}")
        plan = joined_plan(site, rng, at_least=12)
        plan_file, log_file = folder / f"plan{seed}.json", folder / f"log{seed}.db"
        plan_file.write_text(json.dumps({"writes": plan}), encoding="utf-8")
        proxy.plan(*[rng.choice(T.FAULTS[1:]) if rng.random() < args.chance else None for _ in range(80)])
        first_request = len(proxy.record)
        kills, starts, code, started = 0, 0, None, time.time()
        while starts < 60:
            recorded = log_file.exists() and _has_run(log_file)
            command = ["resume"] if recorded else ["run", str(plan_file)]
            child = subprocess.Popen(
                [sys.executable, "-m", "reconciler", *command, "--log", str(log_file), *options],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            starts += 1
            if rng.random() < args.kill_share:
                try:
                    child.wait(timeout=rng.uniform(0.25, 2.0))
                except subprocess.TimeoutExpired:
                    child.kill()  # TerminateProcess on Windows, SIGKILL elsewhere: no cleanup runs
                    child.wait()
                    kills += 1
                    continue
            code = child.wait(timeout=600)
            if code == 0:
                break
            if code not in (2, 3):
                err = child.stderr.read().decode(errors="replace")[-300:]
                results.append({"seed": seed, "right": False, "error": f"exit {code}: {err}"})
                break
            if code == 2:
                break  # stopped for a person
        proxy.quiet()
        proxy.plan()
        requests = proxy.record[first_request:]
        if code not in (0, 2):
            if code is None:
                results.append({"seed": seed, "right": False, "error": f"not finished after {starts} starts"})
            continue
        log = WriteLog(str(log_file))
        rows = log.rows(log.latest_run())
        cut_off = sum(1 for r in rows for a in log.attempts(r) if a.outcome is None)
        log.close()
        want, got = T.expected_state(plan), T.actual_state(site, plan)
        results.append(
            {
                "seed": seed,
                "writes": len(plan),
                "process_starts": starts,
                "kills": kills,
                "requests_cut_off_by_a_kill": cut_off,
                "requests_sent": len(requests),
                "requests_broken": len([r for r in requests if r["fault"]]),
                "exit": code,
                "labels": [r.label for r in rows],
                "right": code == 0 and want == got,
                "difference": None if want == got else {"want": want, "got": got},
                "seconds": round(time.time() - started, 1),
            }
        )
        print(
            f"run {seed}: {len(plan)} writes, {kills} kills ({cut_off} in the middle of a request), {results[-1]['requests_broken']} broken requests, right: {results[-1]['right']}",
            flush=True,
        )
    proxy.stop()
    return results


def _has_run(log_file: Path) -> bool:
    try:
        log = WriteLog(str(log_file))
        try:
            return log.latest_run() is not None
        finally:
            log.close()
    except Exception:
        return False


def joined_plan(site: T.Site, rng: random.Random, at_least: int) -> list[dict]:
    """Several random plans one after another, with their keys kept apart."""
    plan: list[dict] = []
    while len(plan) < at_least:
        part = f"p{len(plan)}"
        for w in T.random_plan(site, rng):
            w = {**w, "key": part + w["key"]}
            if "ref" in w:
                w["ref"] = part + w["ref"]
            plan.append(w)
    return plan


def restarted_runs(site: T.Site, args) -> list[dict]:
    """Run a plan against the ERP, kill its backend container part-way through, and start it again."""
    desk = T.Desk(site, args.settle)
    results = []
    for seed in range(args.runs):
        rng = random.Random(f"{T.RUN}-restart-{seed}")
        plan = joined_plan(site, rng, at_least=14)
        runner, log, run_id = desk.start(plan, PROVEN, max_attempts=40)
        kill_after = rng.randint(2, len(plan) - 4)  # writes settled before the backend dies
        outcome = {}

        def kill_and_start(kill_after=kill_after, outcome=outcome, path=log.path, run_id=run_id):
            watch, give_up = WriteLog(path), time.time() + 120
            while time.time() < give_up:
                if sum(r.status == RESOLVED for r in watch.rows(run_id)) >= kill_after:
                    break
                time.sleep(0.02)
            outcome["writes_settled_before_the_kill"] = sum(r.status == RESOLVED for r in watch.rows(run_id))
            watch.close()
            began = time.time()
            # The web front is restarted too: its nginx keeps the address of the container that died.
            for step in ("kill backend", "start backend", "restart frontend"):
                done = subprocess.run(
                    ["docker", "compose", *step.split()], cwd=args.restart_backend, capture_output=True
                )
                outcome[step] = done.returncode
            outcome["seconds"] = round(time.time() - began, 1)

        thread = threading.Thread(target=kill_and_start)
        started = time.time()
        thread.start()
        result = desk.finish(runner, run_id)
        took = time.time() - started
        thread.join()
        rows = log.rows(run_id)
        silent = sum(1 for r in rows for a in log.attempts(r) if a.outcome in (None, NO_ANSWER))
        log.close()
        up = answers_again(site)
        want, got = T.expected_state(plan), T.actual_state(site, plan)
        settled = outcome.get("writes_settled_before_the_kill", len(plan))
        results.append(
            {
                "seed": seed,
                "writes": len(plan),
                "writes_settled_before_the_kill": settled,
                "killed_mid_run": settled < len(plan),
                "docker_steps": outcome,
                "site_answered_again": up,
                "requests_without_a_clean_answer": silent,
                "run": result.status,
                "stopped_at": None
                if result.status == FINISHED
                else f"{result.key}: {result.finding.label}: {result.finding.reason}",
                "right": result.status == FINISHED and want == got,
                "difference": None if want == got else {"want": want, "got": got},
                "seconds": round(took, 1),
            }
        )
        print(
            f"run {seed}: {len(plan)} writes, backend killed after {settled} of them, run took {took:.0f}s, "
            f"{silent} write requests got no answer, right: {results[-1]['right']}",
            flush=True,
        )
    desk.proxy.stop()
    return results


def answers_again(site: T.Site, limit: float = 180.0) -> bool:
    """Wait until the ERP answers a read, so that the check does not run into the restart."""
    end = time.time() + limit
    while time.time() < end:
        try:
            site.checker.find("Company", [], ["name"], limit=1)
            return True
        except (NoAnswer, Refused):
            time.sleep(1.0)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("site")
    ap.add_argument(
        "--runs", type=int, default=0, help="number of plans (default 40, or 10 with --restart-backend)"
    )
    ap.add_argument("--chance", type=float, default=0.2, help="share of write requests the proxy breaks")
    ap.add_argument("--kill-share", type=float, default=0.75, help="share of process starts that get killed")
    ap.add_argument("--settle", type=float, default=6.0)
    ap.add_argument("--timeout", type=float, default=1.5)
    ap.add_argument("--restart-backend", default="", help="folder of the ERPNext compose file")
    ap.add_argument("--out", default="", help="results file (default trials/results/<part>.json)")
    args = ap.parse_args()
    args.runs = args.runs or (10 if args.restart_backend else 40)
    site = T.Site(args.site, args.timeout)
    began = time.time()
    results = restarted_runs(site, args) if args.restart_backend else killed_runs(site, args)
    right = len([r for r in results if r.get("right")])
    summary = {
        "runs": len(results),
        "right": right,
        "wrong": len(results) - right,
        "writes": sum(r.get("writes", 0) for r in results),
    }
    counted = (
        ("killed_mid_run", "requests_without_a_clean_answer")
        if args.restart_backend
        else ("process_starts", "kills", "requests_cut_off_by_a_kill", "requests_sent", "requests_broken")
    )
    for name in counted:
        summary[name] = sum(r.get(name, 0) for r in results)
    summary["wrong_ones"] = [r for r in results if not r.get("right")][:5]
    part = "backend_kills" if args.restart_backend else "process_kills"
    report = {
        "part": part,
        "run": T.RUN,
        "erpnext": site.cfg["versions"],
        "settle_seconds": args.settle,
        "took_seconds": round(time.time() - began),
        "summary": summary,
        "trials": results,
    }
    out = Path(args.out) if args.out else T.RESULTS / f"{part}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary, indent=1, default=str))
    return 0 if summary["wrong"] == 0 and results else 1


if __name__ == "__main__":
    sys.exit(main())
