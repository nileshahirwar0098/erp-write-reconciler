from __future__ import annotations

import pytest
from fake_erp import World

from reconciler import decide as rules
from reconciler.log import WriteLog
from reconciler.model import load_plan
from reconciler.runner import NEVER, Runner

AGENT, PERSON = "agent@example.com", "consultant@example.com"


@pytest.fixture
def world() -> World:
    w = World()
    w.named_by["Item"] = "item_code"
    w.required["Item"] = ["item_group"]
    w.named_by["Customer"] = "customer_name"
    w.suffix_on_duplicate.add("Customer")
    w.unique["Journal Entry"] = {"write_key"}
    return w


@pytest.fixture
def agent(world):
    return world.login(AGENT)


@pytest.fixture
def person(world):
    return world.login(PERSON)


class Bench:
    """One plan, one log file, and as many runners over it as a test wants."""

    def __init__(self, world, path, writes, **opts):
        self.world, self.path, self.opts = world, str(path), opts
        self.log = WriteLog(self.path, clock=world.clock.time)
        self.run_id = self.log.new_run("fake", AGENT, load_plan({"writes": writes}))

    def runner(self, **more) -> Runner:
        opts = {"resend": NEVER, "settle": 150.0, **self.opts, **more}
        return Runner(
            self.world.login(AGENT),
            self.log,
            clock=self.world.clock.time,
            sleep=self.world.clock.sleep,
            **opts,
        )

    def run(self, wait=True, **more):
        return self.runner(**more).run(self.run_id, wait=wait)

    def row(self, key):
        return self.log.row_by_key(self.run_id, key)

    def send_and_die(self, key):
        """Read, record and send one write, then stop: the process died before it could read back."""
        runner, row = self.runner(), self.row(key)
        self.log.set_before(row, row.name, rules.prepare(runner.erp, row, row.name))
        runner._send(self.row(key))

    def reopen(self):
        """Throw the process away: only the file survives."""
        self.log.close()
        self.log = WriteLog(self.path, clock=self.world.clock.time)

    def sent(self) -> int:
        return len([s for s in self.world.sent if s[0] == AGENT])


@pytest.fixture
def bench(world, tmp_path):
    made = []

    def make(writes, **opts) -> Bench:
        b = Bench(world, tmp_path / f"log{len(made)}.db", writes, **opts)
        made.append(b)
        return b

    yield make
    for b in made:
        b.log.close()


def item(code="A-1", **more) -> dict:
    return {"item_code": code, "item_name": "Widget", "item_group": "Parts", **more}


def journal(remark="opening", amount=100.0, **more) -> dict:
    return {
        "user_remark": remark,
        "accounts": [
            {"account": "Cash", "debit": amount, "credit": 0},
            {"account": "Equity", "debit": 0, "credit": amount},
        ],
        **more,
    }
