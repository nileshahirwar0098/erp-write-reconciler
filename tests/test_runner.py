"""Whole plans: stopping, starting again after a crash, a person's decisions, and a randomized check."""

from __future__ import annotations

import copy
import os
import random

import pytest
from conftest import AGENT, Bench, item, journal
from fake_erp import LATE, LOST, LOST_ANSWER, World

from reconciler.log import WriteLog
from reconciler.model import APPLIED, NOT_APPLIED, REVIEW, PlanError, load_plan
from reconciler.runner import FINISHED, PROVEN, STOPPED, WAITING, Runner

PLAN = [
    {"key": "part", "op": "create", "doctype": "Item", "values": item(), "key_field": "item_code"},
    {"key": "rename", "op": "update", "doctype": "Item", "name": "A-1", "values": {"item_name": "Gadget"}},
    {
        "key": "open",
        "op": "create",
        "doctype": "Journal Entry",
        "values": journal(),
        "key_field": "write_key",
    },
    {"key": "post", "op": "submit", "doctype": "Journal Entry", "ref": "open"},
]


def snapshot(world: World) -> dict:
    """What the ERP holds, without the timestamps."""
    skip = ("creation", "modified", "write_key")
    docs = {k: {f: v for f, v in d.items() if f not in skip} for k, d in world.docs.items()}
    changes = sorted(
        (h["doctype"], h["name"], h["owner"], tuple(h["fields"]), str(h["docstatus"])) for h in world.history
    )
    return {"docs": docs, "changes": changes, "ledger": sorted(world.ledger)}


def test_a_plan_runs_in_order_and_later_writes_find_earlier_records(world, bench):
    b = bench(PLAN)
    assert b.run().status == FINISHED
    assert [r.label for r in b.log.rows(b.run_id)] == [APPLIED] * 4
    assert b.row("post").name == "JE-00001"
    assert world.docs[("Journal Entry", "JE-00001")]["docstatus"] == 1


def test_the_run_stops_at_the_first_write_that_needs_a_person(world, bench):
    world.faults = [None, LOST]
    b = bench(PLAN)
    result = b.run()
    assert result.status == STOPPED and result.key == "rename" and result.finding.label == NOT_APPLIED
    assert b.sent() == 2 and world.count("Journal Entry") == 0
    assert b.run().key == "rename" and b.sent() == 2  # asking again changes nothing


def test_a_person_says_done(world, bench, person):
    world.faults = [None, LOST]
    b = bench(PLAN)
    b.run()
    person.update("Item", "A-1", {"item_name": "Gadget"}, if_modified=world.docs[("Item", "A-1")]["modified"])
    b.log.decide(b.row("rename"), "done", "renamed by hand")
    assert b.run().status == FINISHED
    assert b.row("rename").label == NOT_APPLIED and b.row("rename").decision == "done"


def test_a_person_says_again(world, bench):
    world.faults = [None, LOST]
    b = bench(PLAN)
    b.run()
    b.log.decide(b.row("rename"), "again")
    assert b.run().status == FINISHED
    row = b.row("rename")
    assert row.label == APPLIED and row.round == 1
    assert [(a.round, a.outcome) for a in b.log.attempts(row)] == [(0, "no_answer"), (1, "ok")]


def test_three_requests_without_an_answer_and_it_stops(world, bench):
    world.faults = [None, LOST, LOST, LOST]
    b = bench(PLAN, resend=PROVEN)
    result = b.run()
    assert result.status == STOPPED and result.key == "rename"
    assert result.finding.label == NOT_APPLIED and "sent 3 times without an answer" in result.finding.reason
    assert b.sent() == 4


class Crash(BaseException):
    """The process dies."""


CRASH_POINTS = [
    "before the read is recorded",
    "before the request leaves",
    "before the outcome is recorded",
    "before the label is recorded",
]


@pytest.mark.parametrize("point", CRASH_POINTS)
@pytest.mark.parametrize("victim", [1, 2, 3, 4])
def test_dying_at_any_step_of_any_write_and_starting_again(world, tmp_path, monkeypatch, point, victim):
    """Kill the process at each step of each write. The next process finishes the plan, once."""
    clean = World()
    clean.__dict__.update(copy.deepcopy({k: v for k, v in world.__dict__.items() if k not in ("clock",)}))
    clean.clock.world = clean
    reference = Bench(clean, tmp_path / "clean.db", PLAN)
    assert reference.run().status == FINISHED

    b = Bench(world, tmp_path / "crash.db", PLAN, resend=PROVEN)
    armed = {"on": True}

    def dies_on(method_name, when):
        real = getattr(WriteLog, method_name)

        def wrapper(self, row, *args, **kwargs):
            if armed["on"] and row.seq == victim and when == "before":
                armed["on"] = False
                raise Crash
            return real(self, row, *args, **kwargs)

        monkeypatch.setattr(WriteLog, method_name, wrapper)

    if point == "before the read is recorded":
        dies_on("set_before", "before")
    elif point == "before the request leaves":
        real_call = Runner._call

        def call(self, row):
            if armed["on"] and row.seq == victim:
                armed["on"] = False
                raise Crash
            return real_call(self, row)

        monkeypatch.setattr(Runner, "_call", call)
    elif point == "before the outcome is recorded":
        dies_on("end_attempt", "before")
    else:
        dies_on("resolve", "before")

    with pytest.raises(Crash):
        b.run()
    b.reopen()
    assert b.run().status == FINISHED
    assert snapshot(world) == snapshot(clean)
    reference.log.close()
    b.log.close()


def random_plan(rng: random.Random) -> list[dict]:
    plan, items, drafts, posted = [], [], [], []
    for i in range(rng.randint(3, 9)):
        kind = rng.choice(["item", "rename", "voucher", "plain", "submit", "cancel", "delete", "customer"])
        if kind == "item":
            code = f"I-{i}"
            plan.append(
                {
                    "key": f"w{i}",
                    "op": "create",
                    "doctype": "Item",
                    "values": item(code),
                    "key_field": "item_code",
                }
            )
            items.append(code)
        elif kind == "rename" and items:
            plan.append(
                {
                    "key": f"w{i}",
                    "op": "update",
                    "doctype": "Item",
                    "name": rng.choice(items),
                    "values": {"item_name": f"Name {i}"},
                }
            )
        elif kind == "delete" and items:
            plan.append(
                {
                    "key": f"w{i}",
                    "op": "delete",
                    "doctype": "Item",
                    "name": items.pop(rng.randrange(len(items))),
                }
            )
        elif kind in ("voucher", "plain"):
            write = {
                "key": f"w{i}",
                "op": "create",
                "doctype": "Journal Entry",
                "values": journal(rng.choice(["a", "b"]), float(rng.randint(1, 3))),
            }
            if kind == "voucher":
                write["key_field"] = "write_key"
            plan.append(write)
            drafts.append(f"w{i}")
        elif kind == "submit" and drafts:
            ref = drafts.pop(rng.randrange(len(drafts)))
            plan.append({"key": f"w{i}", "op": "submit", "doctype": "Journal Entry", "ref": ref})
            posted.append(ref)
        elif kind == "cancel" and posted:
            plan.append(
                {
                    "key": f"w{i}",
                    "op": "cancel",
                    "doctype": "Journal Entry",
                    "ref": posted.pop(rng.randrange(len(posted))),
                }
            )
        elif kind == "customer":
            plan.append(
                {
                    "key": f"w{i}",
                    "op": "create",
                    "doctype": "Customer",
                    "values": {"customer_name": rng.choice(["Acme", "Bolt"])},
                }
            )
    return plan or random_plan(rng)


def fresh_world() -> World:
    w = World()
    w.named_by["Item"] = "item_code"
    w.required["Item"] = ["item_group"]
    w.named_by["Customer"] = "customer_name"
    w.suffix_on_duplicate.add("Customer")
    w.unique["Journal Entry"] = {"write_key"}
    return w


@pytest.mark.parametrize("seed", range(int(os.environ.get("SEEDS", "300"))))
def test_random_plans_with_random_failures_apply_every_write_once(tmp_path, seed):
    """Whatever is lost, late or cut off, every label is true and no write is applied twice.

    The run either finishes, and the ERP is as if every write had gone through once, or it stops
    at a write it could not get an answer for, and the ERP is as if the plan had ended just before it.
    """
    rng = random.Random(seed)
    plan = random_plan(rng)

    world = fresh_world()
    # Late requests arrive within the settle time: that is the one thing the plain creates assume.
    choices = [None, None, LOST, LOST_ANSWER, (LATE, rng.choice([1.0, 20.0, 140.0]))]
    world.faults = [rng.choice(choices) for _ in range(len(plan) * 2)]
    b = Bench(world, tmp_path / "faulty.db", plan, resend=PROVEN, max_attempts=6)
    # The process also dies now and then, at a random write call.
    deaths = rng.randint(0, 3)
    real_call = Runner._call
    for _ in range(deaths):
        countdown = {"n": rng.randint(1, 4)}

        def call(self, row, countdown=countdown):
            countdown["n"] -= 1
            if countdown["n"] == 0:
                raise Crash
            return real_call(self, row)

        Runner._call = call
        try:
            b.run()
        except Crash:
            b.reopen()
        finally:
            Runner._call = real_call
    result = b.run()
    for _ in range(20):  # a write that keeps waiting hands control back; ask again
        if result.status != WAITING:
            break
        result = b.run()
    world.clock.sleep(1000)  # let anything still held arrive
    assert world.held == []

    done = plan
    if result.status != FINISHED:
        # The only stop this test allows: a write that got no answer six times and is not in the ERP.
        assert result.status == STOPPED and result.finding.label == NOT_APPLIED, (result.key, result.finding)
        assert "sent 6 times without an answer" in result.finding.reason
        done = plan[: [w["key"] for w in plan].index(result.key)]
    clean = fresh_world()
    if done:
        reference = Bench(clean, tmp_path / "clean.db", done)
        assert reference.run().status == FINISHED
        reference.log.close()
    assert snapshot(world) == snapshot(clean)
    b.log.close()


@pytest.mark.parametrize(
    "bad, message",
    [
        ({}, "at least one write"),
        ({"writes": [{"key": "a", "op": "upsert", "doctype": "Item"}]}, "op must be one of"),
        ({"writes": [{"key": "a", "op": "create", "doctype": "Item"}]}, "a create needs values"),
        (
            {"writes": [{"key": "a", "op": "update", "doctype": "Item", "values": {"x": 1}}]},
            "exactly one of name and ref",
        ),
        ({"writes": [{"key": "a", "op": "submit", "doctype": "Item", "ref": "b"}]}, "not an earlier create"),
        (
            {"writes": [{"key": "a", "op": "delete", "doctype": "Item", "name": "A", "values": {"x": 1}}]},
            "only creates and updates",
        ),
        (
            {
                "writes": [
                    {"key": "a", "op": "delete", "doctype": "Item", "name": "A"},
                    {"key": "a", "op": "delete", "doctype": "Item", "name": "B"},
                ]
            },
            "used twice",
        ),
        (
            {"writes": [{"key": "a", "op": "delete", "doctype": "Item", "name": "A", "retries": 3}]},
            "unknown field 'retries'",
        ),
    ],
)
def test_a_bad_plan_is_refused_before_anything_is_recorded(bad, message):
    with pytest.raises(PlanError, match=message):
        load_plan(bad)


def test_the_log_survives_the_process(world, tmp_path):
    b = Bench(world, tmp_path / "log.db", PLAN)
    world.faults = [None, LOST]
    b.run(wait=False)
    b.reopen()
    rows = b.log.rows(b.run_id)
    assert [r.status for r in rows] == ["resolved", "sent", "planned", "planned"]
    assert [a.outcome for a in b.log.attempts(rows[1])] == ["no_answer"]
    assert rows[1].before["doc"]["item_name"] == "Widget"  # the before-image is kept
    assert b.log.latest_run() == b.run_id and b.log.run_info(b.run_id)["login"] == AGENT
    b.log.close()


def test_review_is_final_until_a_person_decides(world, bench, person):
    b = bench(PLAN)
    seen = None

    def edit():
        person.update("Item", "A-1", {"item_name": "Sprocket"}, if_modified=seen)

    world.faults = [None]
    b.runner()._settle(b.run_id, 1, True)
    seen = world.docs[("Item", "A-1")]["modified"]
    world.before_write = edit
    assert b.run().finding.label == REVIEW
    assert b.run().finding.label == REVIEW and b.sent() == 2
