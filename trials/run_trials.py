"""Trials against a running ERPNext, with requests broken on purpose by ``faultproxy``.

    python trials/run_trials.py site.json --part labels   # is each label right?
    python trials/run_trials.py site.json --part once     # do broken runs still apply every write once?
    python trials/run_trials.py site.json --part people   # what happens when a person edits in between?
    python trials/run_trials.py site.json --part naive    # the same failures, with a client that retries

The agent's requests go through the proxy. The truth comes from two places that do not involve the
reconciler: the proxy's record of what it let through, and reads of the ERP by a second login.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from faultproxy import FaultProxy  # noqa: E402

from reconciler import decide as rules  # noqa: E402
from reconciler.erp import NoAnswer, Refused  # noqa: E402
from reconciler.erpnext import ERPNext  # noqa: E402
from reconciler.log import WriteLog  # noqa: E402
from reconciler.model import APPLIED, NOT_APPLIED, REVIEW, load_plan  # noqa: E402
from reconciler.runner import FINISHED, NEVER, PROVEN, WAITING, Runner  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results"
RUN = uuid.uuid4().hex[:5].upper()
FAULTS = [None, "drop_request", "drop_answer", "gateway_502", ("slow_answer", 3.0), ("late", 3.0)]
_counter = iter(range(1, 10**9))
_counter_lock = threading.Lock()


def fault_name(f) -> str:
    return "none" if f is None else (f[0] if isinstance(f, tuple) else f)


def tag() -> str:
    with _counter_lock:
        return f"{RUN}-{next(_counter):04d}"


class Site:
    """The ERP and its three logins. Only the agent's requests can be routed through a proxy."""

    def __init__(self, path: str, timeout: float):
        self.cfg = json.loads(Path(path).read_text(encoding="utf-8"))
        self.timeout = timeout
        self.consultant = self.login("consultant")
        self.checker = self.login("checker")
        self.setup = self.login("agent")  # the agent's login without the proxy, for preparing records
        # Vouchers are dated with the ERP's own date, taken from its newest change record.
        newest = self.checker.find("Version", [], ["creation"], order_by="creation desc", limit=1)
        self.today = newest[0]["creation"][:10]

    def login(self, who: str, url: str | None = None, timeout: float = 60.0) -> ERPNext:
        c = self.cfg[who]
        return ERPNext(url or self.cfg["url"], c["api_key"], c["api_secret"], c["user"], timeout=timeout)

    def agent_via(self, proxy: FaultProxy) -> ERPNext:
        return self.login("agent", proxy.url, self.timeout)

    def item(self, code: str, **more) -> dict:
        d = self.cfg["defaults"]
        return {
            "item_code": code,
            "item_name": code,
            "item_group": d["item_group"],
            "stock_uom": "Nos",
            "is_stock_item": 0,
            **more,
        }

    def customer(self, name: str) -> dict:
        d = self.cfg["defaults"]
        return {
            "customer_name": name,
            "customer_type": "Company",
            "customer_group": d["customer_group"],
            "territory": d["territory"],
        }

    def journal(self, remark: str, amount: float = 100.0) -> dict:
        a = self.cfg["accounts"]
        return {
            "voucher_type": "Journal Entry",
            "company": self.cfg["company"],
            "posting_date": self.today,
            "user_remark": remark,
            "accounts": [
                {"account": a["debit"], "debit_in_account_currency": amount, "credit_in_account_currency": 0},
                {
                    "account": a["credit"],
                    "debit_in_account_currency": 0,
                    "credit_in_account_currency": amount,
                },
            ],
        }

    def vouchers(self, remark: str) -> list[dict]:
        return self.checker.find(
            "Journal Entry", [["user_remark", "=", remark]], ["name", "docstatus", "owner"], limit=20
        )

    def by_agent(self, doctype: str, name: str, since: str = "2000-01-01") -> list[dict]:
        return [
            h
            for h in self.checker.versions(doctype, name, since=since)
            if h["owner"] == self.cfg["agent"]["user"]
        ]


class Desk:
    """One worker's proxy, its route to the ERP, and a folder for log files."""

    def __init__(self, site: Site, settle: float):
        self.site, self.settle = site, settle
        self.proxy = FaultProxy(site.cfg["url"])
        self.agent = site.agent_via(self.proxy)
        self.dir = Path(tempfile.mkdtemp(prefix="reconciler-trials-"))

    def start(self, writes: list[dict], resend: str, **more) -> tuple[Runner, WriteLog, str]:
        log = WriteLog(str(self.dir / f"{tag()}.db"))
        run_id = log.new_run(self.agent.url, self.agent.user, load_plan({"writes": writes}))
        runner = Runner(
            self.agent, log, resend=resend, settle=self.settle, patience=self.settle * 12 + 60, **more
        )
        return runner, log, run_id

    def finish(self, runner: Runner, run_id: str, limit: float = 900.0):
        """Run to the end, asking again while the run only waits. Gives up after ``limit`` seconds."""
        end = time.time() + limit
        result = runner.run(run_id)
        while result.status == WAITING and time.time() < end:
            result = runner.run(run_id)
        self.proxy.quiet()
        return result


# Part 1: is each label right?

KINDS = [
    "create, unique key (Journal Entry)",
    "create, item code (Item)",
    "create, no key (Journal Entry)",
    "create, no key (Customer)",
    "update (Item)",
    "submit (Journal Entry)",
    "cancel (Journal Entry)",
    "delete (Item)",
]


def one_label(desk: Desk, kind: str, fault) -> dict:
    site, t = desk.site, tag()
    code, remark, cust = f"RC-{t}", f"trial {t}", f"RC Trial {t}"
    # Prepare the record the write acts on, outside the proxy.
    draft = None
    if kind in ("update (Item)", "delete (Item)"):
        site.setup.insert("Item", site.item(code))
    if kind in ("submit (Journal Entry)", "cancel (Journal Entry)"):
        draft = site.setup.insert("Journal Entry", site.journal(remark))
        if kind.startswith("cancel"):
            draft = site.setup.set_docstatus("Journal Entry", draft["name"], 1, if_modified=draft["modified"])
    voucher = draft["name"] if draft else None
    write = {
        "create, unique key (Journal Entry)": {
            "op": "create",
            "doctype": "Journal Entry",
            "values": site.journal(remark),
            "key_field": "write_key",
        },
        "create, item code (Item)": {
            "op": "create",
            "doctype": "Item",
            "values": site.item(code),
            "key_field": "item_code",
        },
        "create, no key (Journal Entry)": {
            "op": "create",
            "doctype": "Journal Entry",
            "values": site.journal(remark),
        },
        "create, no key (Customer)": {"op": "create", "doctype": "Customer", "values": site.customer(cust)},
        "update (Item)": {
            "op": "update",
            "doctype": "Item",
            "name": code,
            "values": {"item_name": f"renamed {t}"},
        },
        "submit (Journal Entry)": {
            "op": "submit",
            "doctype": "Journal Entry",
            "name": voucher,
        },
        "cancel (Journal Entry)": {
            "op": "cancel",
            "doctype": "Journal Entry",
            "name": voucher,
        },
        "delete (Item)": {"op": "delete", "doctype": "Item", "name": code},
    }[kind]
    runner, log, run_id = desk.start([{"key": "w", **write}], NEVER)
    seen_before = len(desk.proxy.record)
    desk.proxy.plan(fault)
    started = time.time()
    result = desk.finish(runner, run_id)
    took = time.time() - started
    row = log.row_by_key(run_id, "w")
    requests = desk.proxy.record[seen_before:]
    log.close()

    # The truth, from the proxy's record and from the ERP itself.
    let_through = any(r["forwarded"] and r["status"] and r["status"] < 300 for r in requests)
    if kind in ("create, unique key (Journal Entry)", "create, no key (Journal Entry)"):
        copies = len(site.vouchers(remark))
        in_erp = copies == 1
    elif kind == "create, item code (Item)":
        in_erp, copies = site.checker.get("Item", code) is not None, 1
    elif kind == "create, no key (Customer)":
        copies = len(site.checker.find("Customer", [["customer_name", "=", cust]], ["name"]))
        in_erp = copies == 1
    elif kind == "update (Item)":
        in_erp, copies = (
            site.checker.get("Item", code)["item_name"] == f"renamed {t}",
            len(site.by_agent("Item", code)),
        )
    elif kind.startswith("submit"):
        in_erp, copies = (
            site.checker.get("Journal Entry", voucher)["docstatus"] == 1,
            len(site.by_agent("Journal Entry", voucher)),
        )
    elif kind.startswith("cancel"):
        in_erp = site.checker.get("Journal Entry", voucher)["docstatus"] == 2
        copies = len([h for h in site.by_agent("Journal Entry", voucher) if h["docstatus"] == [1, 2]])
    else:
        in_erp, copies = site.checker.get("Item", code) is None, len(site.checker.deletions("Item", code))
    truth = APPLIED if in_erp else NOT_APPLIED
    return {
        "kind": kind,
        "fault": fault_name(fault),
        "label": row.label,
        "truth": truth,
        "right": row.label == truth and let_through == in_erp and copies <= 1,
        "proxy_let_it_through": let_through,
        "requests_sent": len(requests),
        "seconds": round(took, 1),
        "run": result.status,
        "reason": row.reason,
    }


# Part 2: do broken runs still apply every write once?


def random_plan(site: Site, rng: random.Random) -> list[dict]:
    """A plan of 4 to 8 writes over items, vouchers and customers, each write building on earlier ones."""
    t = tag()
    plan, items, drafts, posted = [], [], [], []
    for i in range(rng.randint(5, 8)):
        key = f"w{i}"
        kind = rng.choice(
            [
                "item",
                "item",
                "rename",
                "rename",
                "delete",
                "keyed",
                "keyed",
                "plain",
                "submit",
                "submit",
                "cancel",
                "customer",
            ]
        )
        if kind == "item":
            code = f"RC-{t}-{i}"
            plan.append(
                {
                    "key": key,
                    "op": "create",
                    "doctype": "Item",
                    "values": site.item(code),
                    "key_field": "item_code",
                }
            )
            items.append(code)
        elif kind == "rename" and items:
            code = rng.choice(items)
            plan.append(
                {
                    "key": key,
                    "op": "update",
                    "doctype": "Item",
                    "name": code,
                    "values": {"item_name": f"name {t} {i}"},
                }
            )
        elif kind == "delete" and items:
            plan.append(
                {"key": key, "op": "delete", "doctype": "Item", "name": items.pop(rng.randrange(len(items)))}
            )
        elif kind in ("keyed", "plain"):
            w = {
                "key": key,
                "op": "create",
                "doctype": "Journal Entry",
                "values": site.journal(f"trial {t} {i}", float(rng.randint(1, 500))),
            }
            if kind == "keyed":
                w["key_field"] = "write_key"
            plan.append(w)
            drafts.append(key)
        elif kind == "submit" and drafts:
            ref = drafts.pop(rng.randrange(len(drafts)))
            plan.append({"key": key, "op": "submit", "doctype": "Journal Entry", "ref": ref})
            posted.append(ref)
        elif kind == "cancel" and posted:
            plan.append(
                {
                    "key": key,
                    "op": "cancel",
                    "doctype": "Journal Entry",
                    "ref": posted.pop(rng.randrange(len(posted))),
                }
            )
        elif kind == "customer":
            plan.append(
                {
                    "key": key,
                    "op": "create",
                    "doctype": "Customer",
                    "values": site.customer(f"RC Trial {t} {i}"),
                }
            )
    return plan if len(plan) >= 4 else random_plan(site, rng)


def expected_state(plan: list[dict]) -> dict:
    """What the ERP should hold once every write in the plan has been applied exactly once."""
    items, vouchers, customers = {}, {}, {}
    for w in plan:
        if w["op"] == "create" and w["doctype"] == "Item":
            items[w["values"]["item_code"]] = {
                "exists": True,
                "name": w["values"]["item_name"],
                "renames": 0,
                "deletes": 0,
            }
        elif w["op"] == "update":
            items[w["name"]]["name"] = w["values"]["item_name"]
            items[w["name"]]["renames"] += 1
        elif w["op"] == "delete":
            items[w["name"]].update(exists=False, deletes=1)
        elif w["op"] == "create" and w["doctype"] == "Journal Entry":
            vouchers[w["key"]] = {"remark": w["values"]["user_remark"], "docstatus": 0}
        elif w["op"] == "submit":
            vouchers[w["ref"]]["docstatus"] = 1
        elif w["op"] == "cancel":
            vouchers[w["ref"]]["docstatus"] = 2
        elif w["doctype"] == "Customer":
            customers[w["key"]] = w["values"]["customer_name"]
    return {"items": items, "vouchers": vouchers, "customers": customers}


def actual_state(site: Site, plan: list[dict]) -> dict:
    """The same shape as expected_state, read from the ERP by the checker."""
    want = expected_state(plan)
    items, vouchers, customers = {}, {}, {}
    for code in want["items"]:
        doc = site.checker.get("Item", code)
        history = site.by_agent("Item", code)
        items[code] = {
            "exists": doc is not None,
            "name": doc["item_name"] if doc else want["items"][code]["name"],
            "renames": len([h for h in history if "item_name" in h["fields"]])
            if doc
            else want["items"][code]["renames"],
            "deletes": len(site.checker.deletions("Item", code)),
        }
    for key, v in want["vouchers"].items():
        found = site.vouchers(v["remark"])
        if len(found) != 1:
            vouchers[key] = {"remark": v["remark"], "copies": len(found)}
            continue
        doc = site.checker.get("Journal Entry", found[0]["name"])
        moves = [h["docstatus"] for h in site.by_agent("Journal Entry", doc["name"]) if h["docstatus"]]
        clean = moves == [[0, 1], [1, 2]][: doc["docstatus"]] and site.checker.effects(doc) == []
        vouchers[key] = (
            {"remark": v["remark"], "docstatus": doc["docstatus"]}
            if clean
            else {"remark": v["remark"], "moves": moves, "ledger": site.checker.effects(doc)}
        )
    for key, name in want["customers"].items():
        found = site.checker.find("Customer", [["customer_name", "=", name]], ["name"])
        customers[key] = name if len(found) == 1 else f"{len(found)} copies of {name}"
    return {"items": items, "vouchers": vouchers, "customers": customers}


def one_run(desk: Desk, seed: int, chance: float) -> dict:
    rng = random.Random(f"{RUN}-{seed}")
    plan = random_plan(desk.site, rng)
    faults = [rng.choice(FAULTS[1:]) if rng.random() < chance else None for _ in range(60)]
    runner, log, run_id = desk.start(plan, PROVEN, max_attempts=8)
    seen_before = len(desk.proxy.record)
    desk.proxy.plan(*faults)
    started = time.time()
    result = desk.finish(runner, run_id)
    took = time.time() - started
    requests = desk.proxy.record[seen_before:]
    desk.proxy.plan()
    rows = log.rows(run_id)
    log.close()
    want, got = expected_state(plan), actual_state(desk.site, plan)
    return {
        "seed": seed,
        "writes": len(plan),
        "requests_sent": len(requests),
        "requests_broken": len([r for r in requests if r["fault"]]),
        "run": result.status,
        "stopped_at": None
        if result.status == FINISHED
        else f"{result.key}: {result.finding.label}: {result.finding.reason}",
        "labels": [r.label for r in rows],
        "right": result.status == FINISHED and want == got,
        "difference": None if want == got else {"want": want, "got": got},
        "seconds": round(took, 1),
    }


# Part 3: a person edits in between


def send_and_die(runner: Runner, log: WriteLog, run_id: str, key: str) -> None:
    """Read, record and send one write, then stop, as a process does that dies before reading back."""
    row = log.row_by_key(run_id, key)
    log.set_before(row, row.name, rules.prepare(runner.erp, row, row.name))
    runner._send(log.row_by_key(run_id, key))


def people(desk: Desk, scenario: str) -> dict:
    site, t = desk.site, tag()
    code, remark = f"RC-{t}", f"trial {t}"
    consultant, checker = site.consultant, site.checker
    rename = {
        "key": "w",
        "op": "update",
        "doctype": "Item",
        "name": code,
        "values": {"item_name": f"by the agent {t}"},
    }
    note = ""

    def current(doctype, name):
        return checker.get(doctype, name)["modified"]

    if scenario == "a person edits between the agent's read and its write":
        site.setup.insert("Item", site.item(code))
        runner, log, run_id = desk.start([rename], PROVEN)
        desk.proxy.plan(
            (
                "first",
                lambda: consultant.update(
                    "Item", code, {"item_name": "by the consultant"}, if_modified=current("Item", code)
                ),
            )
        )
        result = desk.finish(runner, run_id)
        want, kept = REVIEW, checker.get("Item", code)["item_name"] == "by the consultant"
    elif scenario == "a request is lost, then a person edits the record":
        site.setup.insert("Item", site.item(code))
        runner, log, run_id = desk.start([rename], PROVEN)
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.update("Item", code, {"item_name": "by the consultant"}, if_modified=current("Item", code))
        result = desk.finish(runner, run_id)
        want, kept = REVIEW, checker.get("Item", code)["item_name"] == "by the consultant"
    elif scenario == "a request is lost, then a person sets the very value the agent planned":
        # The record ends up as planned, and this write did not do it.
        site.setup.insert("Item", site.item(code))
        runner, log, run_id = desk.start([rename], PROVEN)
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.update("Item", code, rename["values"], if_modified=current("Item", code))
        result = desk.finish(runner, run_id)
        doc = checker.get("Item", code)
        want, kept = REVIEW, doc["modified_by"] == consultant.user and site.by_agent("Item", code) == []
    elif scenario == "an answer is lost, then a person changes the same field again":
        site.setup.insert("Item", site.item(code))
        runner, log, run_id = desk.start([rename], PROVEN)
        desk.proxy.plan("drop_answer")
        send_and_die(runner, log, run_id, "w")
        consultant.update("Item", code, {"item_name": "by the consultant"}, if_modified=current("Item", code))
        result = desk.finish(runner, run_id)
        want, kept = APPLIED, checker.get("Item", code)["item_name"] == "by the consultant"
        note = "the reason must name the consultant"
    elif scenario == "the agent changed the same field just before; a request is lost, then a person edits":
        # The earlier change by the same login must not be taken for the lost one.
        site.setup.insert("Item", site.item(code))
        site.setup.update("Item", code, {"item_name": f"first name {t}"}, if_modified=current("Item", code))
        runner, log, run_id = desk.start([rename], PROVEN)
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.update("Item", code, {"item_name": "by the consultant"}, if_modified=current("Item", code))
        result = desk.finish(runner, run_id)
        want, kept = REVIEW, checker.get("Item", code)["item_name"] == "by the consultant"
    elif scenario == "a submit is lost, then a person submits the voucher":
        draft = site.setup.insert("Journal Entry", site.journal(remark))
        runner, log, run_id = desk.start(
            [{"key": "w", "op": "submit", "doctype": "Journal Entry", "name": draft["name"]}], PROVEN
        )
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.set_docstatus("Journal Entry", draft["name"], 1, if_modified=draft["modified"])
        result = desk.finish(runner, run_id)
        moves = [
            h["docstatus"] for h in checker.versions("Journal Entry", draft["name"], since=draft["modified"])
        ]
        want, kept = REVIEW, moves == [[0, 1]]
    elif scenario == "a create is lost, then a person creates the same item code":
        runner, log, run_id = desk.start(
            [
                {
                    "key": "w",
                    "op": "create",
                    "doctype": "Item",
                    "values": site.item(code),
                    "key_field": "item_code",
                }
            ],
            PROVEN,
        )
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.insert("Item", site.item(code, item_name="made by the consultant"))
        result = desk.finish(runner, run_id)
        doc = checker.get("Item", code)
        want, kept = REVIEW, doc["owner"] == consultant.user and doc["item_name"] == "made by the consultant"
    elif scenario == "a delete is lost, then a person deletes the record":
        site.setup.insert("Item", site.item(code))
        runner, log, run_id = desk.start(
            [{"key": "w", "op": "delete", "doctype": "Item", "name": code}], PROVEN
        )
        desk.proxy.plan("drop_request")
        send_and_die(runner, log, run_id, "w")
        consultant.delete("Item", code)
        result = desk.finish(runner, run_id)
        want, kept = REVIEW, [d["owner"] for d in checker.deletions("Item", code)] == [consultant.user]
    elif scenario == "the record changed between approval and the run":
        site.setup.insert("Item", site.item(code))
        consultant.update("Item", code, {"item_name": "by the consultant"}, if_modified=current("Item", code))
        runner, log, run_id = desk.start([{**rename, "expect": {"item_name": code}}], PROVEN)
        result = desk.finish(runner, run_id)
        want, kept = REVIEW, checker.get("Item", code)["item_name"] == "by the consultant"
    elif scenario == "the ERP refuses the write":
        runner, log, run_id = desk.start(
            [
                {
                    "key": "w",
                    "op": "create",
                    "doctype": "Item",
                    "values": {"item_code": code, "stock_uom": "Nos"},
                    "key_field": "item_code",
                }
            ],
            PROVEN,
        )
        result = desk.finish(runner, run_id)
        want, kept = NOT_APPLIED, checker.get("Item", code) is None
    elif scenario == "the plan names a key field the ERP does not keep unique":
        # A lost answer and a resend would make a second voucher. Nothing may be sent at all.
        voucher = {"key": "w", "op": "create", "doctype": "Journal Entry", "values": site.journal(remark)}
        runner, log, run_id = desk.start([{**voucher, "key_field": "user_remark"}], PROVEN)
        desk.proxy.plan("drop_answer")
        result = desk.finish(runner, run_id)
        desk.proxy.plan()
        nothing_sent = log.attempts(log.row_by_key(run_id, "w")) == []
        want, kept = REVIEW, nothing_sent and site.vouchers(remark) == []
    else:
        raise ValueError(scenario)
    row = log.row_by_key(run_id, "w")
    requests = len(log.attempts(row))
    log.close()
    named = site.cfg["consultant"]["user"] in (row.reason or "")
    right = row.label == want and kept and (named or scenario in NO_SECOND_USER)
    return {
        "scenario": scenario,
        "label": row.label,
        "want": want,
        "persons_change_intact": kept,
        "right": right,
        "run": result.status,
        "reason": row.reason,
        "note": note,
        "requests_sent": requests,
    }


NO_SECOND_USER = (
    "the record changed between approval and the run",
    "the ERP refuses the write",
    "the plan names a key field the ERP does not keep unique",
)

PEOPLE = [
    "a person edits between the agent's read and its write",
    "a request is lost, then a person edits the record",
    "a request is lost, then a person sets the very value the agent planned",
    "an answer is lost, then a person changes the same field again",
    "the agent changed the same field just before; a request is lost, then a person edits",
    "a submit is lost, then a person submits the voucher",
    "a create is lost, then a person creates the same item code",
    "a delete is lost, then a person deletes the record",
    "the record changed between approval and the run",
    "the ERP refuses the write",
    "the plan names a key field the ERP does not keep unique",
]


# Part 4: the same failures, with a client that retries when it gets no answer


def naive(desk: Desk, kind: str, fault) -> dict:
    """What most clients do: on a timeout or a gateway error, send it again, up to three times."""
    site, t = desk.site, tag()
    remark, cust = f"trial {t}", f"RC Trial {t}"
    desk.proxy.plan(fault)
    tries = 0
    for _ in range(3):
        tries += 1
        try:
            if kind == "Journal Entry":
                desk.agent.insert("Journal Entry", site.journal(remark))
            else:
                desk.agent.insert("Customer", site.customer(cust))
            break
        except NoAnswer:
            continue
        except Refused:
            break
    desk.proxy.quiet()
    if kind == "Journal Entry":
        copies = len(site.vouchers(remark))
    else:
        copies = len(site.checker.find("Customer", [["customer_name", "=", cust]], ["name"]))
    return {
        "kind": kind,
        "fault": fault_name(fault),
        "tries": tries,
        "copies": copies,
        "duplicates": max(0, copies - 1),
    }


def naive_overwrite(desk: Desk) -> dict:
    """Read, then write without the modified value, while a person edits in between."""
    site, t = desk.site, tag()
    code = f"RC-{t}"
    site.setup.insert("Item", site.item(code))
    seen = site.checker.get("Item", code)["modified"]
    desk.proxy.plan(
        (
            "first",
            lambda: site.consultant.update(
                "Item", code, {"item_name": "by the consultant"}, if_modified=seen
            ),
        )
    )
    desk.agent._call("PUT", f"/api/resource/Item/{code}", body={"item_name": "by the agent"})
    desk.proxy.quiet()
    return {
        "kind": "update",
        "overwrote_the_person": site.checker.get("Item", code)["item_name"] == "by the agent",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("site")
    ap.add_argument("--part", choices=("labels", "once", "people", "naive"), required=True)
    ap.add_argument("--reps", type=int, default=10, help="times each case is tried (labels, people, naive)")
    ap.add_argument("--runs", type=int, default=150, help="number of plans (once)")
    ap.add_argument(
        "--chance", type=float, default=0.4, help="share of write requests that get broken (part once)"
    )
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--settle", type=float, default=6.0)
    ap.add_argument("--timeout", type=float, default=1.5)
    ap.add_argument("--out", default="", help="results file (default trials/results/<part>.json)")
    args = ap.parse_args()

    site = Site(args.site, args.timeout)
    desks = [Desk(site, args.settle) for _ in range(args.workers)]
    spare = list(desks)
    lock = threading.Lock()

    def on_a_desk(fn, *a):
        with lock:
            desk = spare.pop()
        try:
            return fn(desk, *a)
        except Exception as e:  # a trial that breaks is a result, not a reason to lose the others
            return {"error": f"{type(e).__name__}: {e}", "args": [str(x) for x in a], "right": False}
        finally:
            with lock:
                spare.append(desk)

    if args.part == "labels":
        jobs = [(one_label, k, f) for k in KINDS for f in FAULTS for _ in range(args.reps)]
    elif args.part == "once":
        jobs = [(one_run, seed, args.chance) for seed in range(args.runs)]
    elif args.part == "people":
        jobs = [(people, s) for s in PEOPLE for _ in range(args.reps)]
    else:
        jobs = [
            (naive, k, f) for k in ("Journal Entry", "Customer") for f in FAULTS for _ in range(args.reps)
        ]
        jobs += [(naive_overwrite,) for _ in range(args.reps * 2)]
    random.Random(RUN).shuffle(jobs)
    started = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda j: on_a_desk(*j), jobs))
    for d in desks:
        d.proxy.stop()

    summary = summarise(args.part, results)
    report = {
        "part": args.part,
        "run": RUN,
        "erpnext": site.cfg["versions"],
        "settle_seconds": args.settle,
        "caller_timeout_seconds": args.timeout,
        "took_seconds": round(time.time() - started),
        "summary": summary,
        "trials": results,
    }
    out = Path(args.out) if args.out else RESULTS / f"{args.part}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0 if summary.get("wrong", 0) == 0 and summary.get("errors", 0) == 0 else 1


def summarise(part: str, results: list[dict]) -> dict:
    errors = [r for r in results if "error" in r]
    good = [r for r in results if "error" not in r]
    out: dict = {"trials": len(results), "errors": len(errors)}
    if errors:
        out["first_errors"] = [e["error"] for e in errors[:3]]
    if part == "labels":
        out["right"] = len([r for r in good if r["right"]])
        out["wrong"] = len([r for r in good if not r["right"]])
        table: dict = {}
        for r in good:
            cell = table.setdefault(r["kind"], {}).setdefault(
                r["fault"], {"right": 0, "of": 0, "labels": set()}
            )
            cell["of"] += 1
            cell["right"] += r["right"]
            cell["labels"].add(r["label"])
        out["by_kind_and_fault"] = {
            k: {f: f"{c['right']}/{c['of']} {'/'.join(sorted(c['labels']))}" for f, c in row.items()}
            for k, row in table.items()
        }
        out["most_requests_sent_for_one_write"] = max((r["requests_sent"] for r in good), default=0)
        out["wrong_ones"] = [r for r in good if not r["right"]][:5]
    elif part == "once":
        out["right"] = len([r for r in good if r["right"]])
        out["wrong"] = len([r for r in good if not r["right"]])
        out["writes"] = sum(r["writes"] for r in good)
        out["requests_sent"] = sum(r["requests_sent"] for r in good)
        out["requests_broken"] = sum(r["requests_broken"] for r in good)
        out["wrong_ones"] = [
            {k: r[k] for k in ("seed", "run", "stopped_at", "difference")} for r in good if not r["right"]
        ][:5]
    elif part == "people":
        out["right"] = len([r for r in good if r["right"]])
        out["wrong"] = len([r for r in good if not r["right"]])
        table = {}
        for r in good:
            cell = table.setdefault(r["scenario"], {"right": 0, "of": 0, "labels": set()})
            cell["of"] += 1
            cell["right"] += r["right"]
            cell["labels"].add(r["label"])
        out["by_scenario"] = {
            s: f"{c['right']}/{c['of']} {'/'.join(sorted(c['labels']))}" for s, c in table.items()
        }
        out["wrong_ones"] = [r for r in good if not r["right"]][:5]
    else:
        creates = [r for r in good if "copies" in r]
        out["creates"] = len(creates)
        out["creates_with_a_duplicate"] = len([r for r in creates if r["duplicates"]])
        out["duplicate_records"] = sum(r["duplicates"] for r in creates)
        table = {}
        for r in creates:
            cell = table.setdefault(r["fault"], {"with_duplicate": 0, "of": 0})
            cell["of"] += 1
            cell["with_duplicate"] += bool(r["duplicates"])
        out["by_fault"] = {f: f"{c['with_duplicate']}/{c['of']} made a duplicate" for f, c in table.items()}
        edits = [r for r in good if "overwrote_the_person" in r]
        out["updates"] = len(edits)
        out["updates_that_overwrote_the_person"] = len([r for r in edits if r["overwrote_the_person"]])
    return out


if __name__ == "__main__":
    sys.exit(main())
