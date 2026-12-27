"""Print the README's results table from the files in trials/results.

python trials/summary.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"


def load(name: str) -> dict | None:
    path = RESULTS / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def rows() -> list[tuple[str, str]]:
    out = []
    labels = load("labels")
    if labels:
        s, trials = labels["summary"], [t for t in labels["trials"] if "error" not in t]
        kinds, faults = len({t["kind"] for t in trials}), len({t["fault"] for t in trials})
        most = s["most_requests_sent_for_one_write"]
        out.append(
            (
                f"{s['trials']} single writes: {kinds} kinds of write, {faults} ways for the request to go "
                f"(one clean, {faults - 1} broken), {s['trials'] // (kinds * faults)} times each. Resend off.",
                f"{s['right']} of {s['trials']} labels right. "
                + (
                    "No write was sent more than once."
                    if most == 1
                    else f"Most requests for one write: {most}."
                ),
            )
        )
    people = load("people")
    if people:
        s = people["summary"]
        kinds = len(s["by_scenario"])
        out.append(
            (
                f"{s['trials']} scripted cases, {kinds} kinds, {s['trials'] // kinds} times each: a second user "
                "edits, creates, submits or deletes around a lost request or a lost answer; the record changed "
                "since approval; ERPNext refuses the write; the key field is not unique.",
                f"{s['right']} of {s['trials']} right.",
            )
        )
    once = load("once")
    if once:
        s = once["summary"]
        out.append(
            (
                f"{s['trials']} plans of 4 to 8 writes ({s['writes']} writes), with {s['requests_broken']} of "
                f"{s['requests_sent']} write requests broken. Resend on.",
                f"{s['right']} of {s['trials']} plans finished with every write applied exactly once.",
            )
        )
    kills = load("process_kills")
    if kills:
        s = kills["summary"]
        out.append(
            (
                f"{s['runs']} plans of 12 or more writes ({s['writes']} writes). The tool's own process was "
                f"killed {s['kills']} times, {s['requests_cut_off_by_a_kill']} of them in the middle of a request, "
                f"and resumed. {s['requests_broken']} write requests broken as well. Resend on.",
                f"{s['right']} of {s['runs']} plans finished with every write applied exactly once.",
            )
        )
    backend = load("backend_kills")
    if backend:
        s = backend["summary"]
        out.append(
            (
                f"{s['runs']} plans of 14 or more writes ({s['writes']} writes). ERPNext's backend container "
                f"was killed in the middle of each run and started again; {s['requests_without_a_clean_answer']} "
                "write requests got no answer. Resend on.",
                f"{s['right']} of {s['runs']} plans finished with every write applied exactly once.",
            )
        )
    naive = load("naive")
    if naive:
        s = naive["summary"]
        out.append(
            (
                f"For comparison, the same failures against a client that sends again when it gets no answer: "
                f"{s['creates']} creates, and {s['updates']} updates made while a second user edits the record.",
                f"{s['creates_with_a_duplicate']} of {s['creates']} creates left a duplicate record. "
                f"{s['updates_that_overwrote_the_person']} of {s['updates']} updates overwrote the second user's edit.",
            )
        )
    probes = load("probes")
    if probes:
        held = sum(1 for r in probes["results"] if r["holds"])
        out.append(
            (
                f"{len(probes['results'])} facts about ERPNext that the tool relies on (`trials/probes.py`).",
                f"{held} of {len(probes['results'])} hold.",
            )
        )
    return out


def main() -> int:
    table = rows()
    if not table:
        print(f"no result files in {RESULTS}", file=sys.stderr)
        return 1
    print("| Trial | Result |\n|---|---|")
    for trial, result in table:
        print(f"| {trial} | {result} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
