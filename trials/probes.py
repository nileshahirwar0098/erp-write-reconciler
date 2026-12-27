"""Check, against a running ERPNext, the behaviour the reconciler relies on.

    python trials/probes.py site.json

Each probe states what the reconciler assumes and prints what the ERP did. Nothing here uses the
reconciler's decision code: these are plain API calls.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from reconciler.erp import NoAnswer, Refused  # noqa: E402
from reconciler.erpnext import ERPNext  # noqa: E402

RESULTS: list[dict] = []


def record(claim: str, ok: bool, saw: str) -> None:
    RESULTS.append({"claim": claim, "holds": ok, "saw": saw})
    print(f"{'HOLDS ' if ok else 'DIFFERS'} | {claim}\n        saw: {saw}")


def outcome(call) -> str:
    """Run a call and describe how it ended."""
    try:
        call()
        return "ok"
    except Refused as e:
        return f"{e.status} {e.kind}"
    except NoAnswer as e:
        return f"no answer ({e})"


def together(*calls) -> list[str]:
    """Start the calls at the same moment, each in its own thread."""
    gate = threading.Barrier(len(calls))
    out = [""] * len(calls)

    def go(i, call):
        gate.wait()
        out[i] = outcome(call)

    threads = [threading.Thread(target=go, args=(i, c)) for i, c in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def main() -> int:
    site = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    who = {
        k: ERPNext(site["url"], site[k]["api_key"], site[k]["api_secret"], site[k]["user"])
        for k in ("agent", "consultant", "checker")
    }
    agent, consultant, checker = who["agent"], who["consultant"], who["checker"]
    tag = uuid.uuid4().hex[:6].upper()
    d = site["defaults"]
    today: list[str] = []

    def item(code: str, **more) -> dict:
        return {
            "item_code": code,
            "item_name": code,
            "item_group": d["item_group"],
            "stock_uom": "Nos",
            "is_stock_item": 0,
            **more,
        }

    def journal(remark: str, amount: float = 100.0, **more) -> dict:
        return {
            "voucher_type": "Journal Entry",
            "company": site["company"],
            "posting_date": today[0],
            "user_remark": remark,
            "accounts": [
                {
                    "account": site["accounts"]["debit"],
                    "debit_in_account_currency": amount,
                    "credit_in_account_currency": 0,
                },
                {
                    "account": site["accounts"]["credit"],
                    "debit_in_account_currency": 0,
                    "credit_in_account_currency": amount,
                },
            ],
            **more,
        }

    # 1. The edit-conflict check, through the API.
    code = f"RC-P{tag}-A"
    today.append(agent.insert("Item", item(code))["creation"][:10])  # the ERP's own date
    seen = agent.get("Item", code)["modified"]
    consultant.update("Item", code, {"item_name": "set by the consultant"}, if_modified=seen)
    got = outcome(lambda: agent.update("Item", code, {"item_name": "set by the agent"}, if_modified=seen))
    record(
        "an update that carries the modified value it read is refused once the record has changed",
        got == "417 TimestampMismatchError",
        got,
    )
    kept = checker.get("Item", code)["item_name"]
    record(
        "the refused update left the other person's change in place",
        kept == "set by the consultant",
        f"item_name = {kept!r}",
    )

    got = outcome(
        lambda: agent._call("PUT", f"/api/resource/Item/{code}", body={"item_name": "set by the agent"})
    )
    now = checker.get("Item", code)["item_name"]
    record(
        "the same update without the modified value goes through and overwrites that change",
        got == "ok" and now == "set by the agent",
        f"{got}; item_name = {now!r}",
    )

    history = checker.versions("Item", code, since=seen)
    owners = [h["owner"] for h in history]
    record(
        "the change history names who changed which fields",
        owners == [consultant.user, agent.user] and all("item_name" in h["fields"] for h in history),
        json.dumps([{k: h[k] for k in ("owner", "fields")} for h in history]),
    )

    # 2. Two updates with the same modified value, sent at the same moment.
    wins = []
    for i in range(20):
        seen = checker.get("Item", code)["modified"]
        a, b = together(
            lambda i=i, seen=seen: agent.update("Item", code, {"item_name": f"race {i} a"}, if_modified=seen),
            lambda i=i, seen=seen: consultant.update(
                "Item", code, {"item_name": f"race {i} b"}, if_modified=seen
            ),
        )
        wins.append(sorted([a, b]))
    one_each = all(w == ["417 TimestampMismatchError", "ok"] for w in wins)
    record(
        "of two such updates sent together, exactly one is applied (20 rounds)",
        one_each,
        f"{sum(w == ['417 TimestampMismatchError', 'ok'] for w in wins)} of 20 rounds gave one ok and one 417; other results: {[w for w in wins if w != ['417 TimestampMismatchError', 'ok']]}",
    )

    # 3. Creates that look safe to repeat.
    got = outcome(lambda: agent.insert("Item", item(code)))
    record("a second Item with the same item code is refused", got.startswith("409"), got)

    name = f"RC Probe {tag}"
    cust = {
        "customer_name": name,
        "customer_type": "Company",
        "customer_group": d["customer_group"],
        "territory": d["territory"],
    }
    agent.insert("Customer", cust)
    second = outcome(lambda: agent.insert("Customer", cust))
    names = [
        c["name"]
        for c in checker.find("Customer", [["customer_name", "=", name]], ["name"], order_by="creation asc")
    ]
    record(
        "a second Customer with the same name is NOT refused: ERPNext adds a suffix",
        second == "ok" and len(names) == 2,
        f"{second}; records: {names}",
    )

    remark = f"probe {tag} no key"
    agent.insert("Journal Entry", journal(remark))
    agent.insert("Journal Entry", journal(remark))
    count = len(checker.find("Journal Entry", [["user_remark", "=", remark]], ["name"]))
    record("the same Journal Entry sent twice makes two vouchers", count == 2, f"{count} vouchers")

    # 4. A unique field stops the second copy, also under a race.
    key = uuid.uuid4().hex
    agent.insert("Journal Entry", journal(f"probe {tag} key", write_key=key))
    got = outcome(lambda: agent.insert("Journal Entry", journal(f"probe {tag} key", write_key=key)))
    record(
        "with a unique field, the second create with the same key is refused",
        got == "417 UniqueValidationError",
        got,
    )
    races = []
    for _ in range(20):
        key = uuid.uuid4().hex
        pair = together(
            lambda key=key: agent.insert("Journal Entry", journal(f"probe {tag} race", write_key=key)),
            lambda key=key: agent.insert("Journal Entry", journal(f"probe {tag} race", write_key=key)),
        )
        made = len(checker.find("Journal Entry", [["write_key", "=", key]], ["name"]))
        races.append((sorted(pair), made))
    good = sum(1 for pair, made in races if made == 1 and pair.count("ok") == 1)
    record(
        "of two creates with one key sent together, exactly one voucher is made (20 rounds)",
        good == 20,
        f"{good} of 20; other results: {[r for r in races if not (r[1] == 1 and r[0].count('ok') == 1)][:3]}",
    )

    got = agent.insert("Item", item(f"RC-P{tag}-B", no_such_field="x"))
    record(
        "a field the doctype does not have is dropped without an error",
        "no_such_field" not in checker.get("Item", got["name"]),
        f"created {got['name']}; no_such_field present: {'no_such_field' in checker.get('Item', got['name'])}",
    )

    # 5. Submit and cancel through PUT, under the same check.
    je = agent.insert("Journal Entry", journal(f"probe {tag} submit", write_key=uuid.uuid4().hex))
    seen = je["modified"]
    consultant.update(
        "Journal Entry", je["name"], {"user_remark": f"probe {tag} submit, edited"}, if_modified=seen
    )
    got = outcome(lambda: agent.set_docstatus("Journal Entry", je["name"], 1, if_modified=seen))
    record(
        "a submit that carries a stale modified value is refused", got == "417 TimestampMismatchError", got
    )
    seen = checker.get("Journal Entry", je["name"])["modified"]
    got = outcome(lambda: agent.set_docstatus("Journal Entry", je["name"], 1, if_modified=seen))
    doc = checker.get("Journal Entry", je["name"])
    history = checker.versions("Journal Entry", je["name"], since=seen)
    record(
        "PUT with docstatus 1 submits, and the history shows who did it",
        got == "ok"
        and doc["docstatus"] == 1
        and [h["docstatus"] for h in history if h["owner"] == agent.user] == [[0, 1]],
        f"{got}; docstatus {doc['docstatus']}; history {json.dumps([{k: h[k] for k in ('owner', 'docstatus')} for h in history])}",
    )
    record(
        "a submitted Journal Entry has balanced ledger rows",
        checker.effects(doc) == [],
        f"problems found: {checker.effects(doc)}",
    )

    def ledger() -> int:
        return len(checker.find("GL Entry", [["voucher_no", "=", je["name"]]], ["name"], limit=100))

    rows_before = ledger()
    got = outcome(lambda: agent.set_docstatus("Journal Entry", je["name"], 1, if_modified=seen))
    record(
        "a second submit that carries the modified value from before the first is refused",
        got == "417 TimestampMismatchError",
        got,
    )
    got = outcome(lambda: agent.set_docstatus("Journal Entry", je["name"], 1, if_modified=doc["modified"]))
    again = checker.get("Journal Entry", je["name"])
    record(
        "a second submit with a fresh modified value is accepted, and only moves the timestamp",
        got == "ok" and ledger() == rows_before and again["modified"] != doc["modified"],
        f"{got}; ledger rows {rows_before} -> {ledger()}; modified moved: {again['modified'] != doc['modified']}",
    )
    got = outcome(lambda: agent.set_docstatus("Journal Entry", je["name"], 2, if_modified=again["modified"]))
    doc = checker.get("Journal Entry", je["name"])
    record(
        "PUT with docstatus 2 cancels, and no ledger row stays live",
        got == "ok" and doc["docstatus"] == 2 and checker.effects(doc) == [],
        f"{got}; docstatus {doc['docstatus']}; problems found: {checker.effects(doc)}",
    )

    # 6. Deletes leave a record of who did it.
    code = f"RC-P{tag}-C"
    agent.insert("Item", item(code))
    got = outcome(lambda: agent.delete("Item", code))
    gone = checker.deletions("Item", code)
    record(
        "a delete leaves a Deleted Document row naming who did it",
        got == "ok" and [g["owner"] for g in gone] == [agent.user],
        f"{got}; rows: {json.dumps(gone)}",
    )
    got = outcome(lambda: agent.delete("Item", code))
    record("deleting it again is refused as not found", got.startswith("404"), got)
    record(
        "reading a missing record gives none",
        checker.get("Item", code) is None,
        repr(checker.get("Item", code)),
    )

    # 7. A refusal for a reason in the data.
    got = outcome(lambda: agent.insert("Item", {"item_code": f"RC-P{tag}-D", "stock_uom": "Nos"}))
    record(
        "a create that misses a required field is refused by ERPNext itself",
        got.split()[0] in ("417", "400", "422"),
        got,
    )

    # 8. Timestamps: the history row is written after the save it describes.
    code = f"RC-P{tag}-A"
    seen = checker.get("Item", code)["modified"]
    after = agent.update("Item", code, {"item_name": "timestamp probe"}, if_modified=seen)["modified"]
    stamp = checker.versions("Item", code, since=seen)[-1]["creation"]
    record(
        "the history row for a change is stamped after the record's own new modified value, "
        "so history read since that value includes the change that produced it",
        stamp > after > seen and len(checker.versions("Item", code, since=after)) == 1,
        f"before {seen} | record now {after} | history row {stamp}",
    )
    record(
        "the doctype's own definition says which fields are unique and whether changes are tracked",
        agent.unique("Journal Entry", "write_key")
        and not agent.unique("Journal Entry", "user_remark")
        and not agent.unique("Customer", "customer_name")
        and agent.unique("Item", "item_code")
        and agent.keeps_history("Item"),
        "write_key and item_code unique; user_remark and customer_name not; Item tracks changes",
    )

    held = sum(r["holds"] for r in RESULTS)
    print(
        f"\n{held} of {len(RESULTS)} hold on ERPNext {site['versions']['erpnext']} (Frappe {site['versions']['frappe']})"
    )
    default = Path(__file__).resolve().parent / "results" / "probes.json"
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else default
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(
            {"versions": site["versions"], "at": time.strftime("%Y-%m-%d %H:%M:%S"), "results": RESULTS},
            indent=1,
        ),
        encoding="utf-8",
    )
    return 0 if held == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
