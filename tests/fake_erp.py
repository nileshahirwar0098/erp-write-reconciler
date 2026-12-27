"""An ERP in memory that behaves the way ``trials/probes.py`` saw ERPNext 16 behave.

It also loses requests and answers on demand, and holds requests back to deliver them later, which
a real ERP will not do on cue. Time is virtual: nothing here sleeps.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta

from reconciler.erp import NoAnswer, Refused

LOST = "lost"  # the request never reached the ERP
LOST_ANSWER = "lost_answer"  # the ERP ran it, and the answer never came back
LATE = "late"  # the caller gives up; the request reaches the ERP later (see World.deliver)
QUEUED = "queued"  # the ERP says yes at once and does the work later
ACCEPTED_ONLY = "accepted_only"  # the ERP says yes and never does the work


class Clock:
    """Virtual time. Sleeping moves it forward and delivers whatever became due."""

    def __init__(self, world: World | None = None):
        self.now = 1_000_000.0
        self.world = world

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.world is not None:
            self.world.deliver(due=self.now)


class World:
    """The ERP's state, shared by every login."""

    def __init__(self):
        self.docs: dict[tuple[str, str], dict] = {}
        self.history: list[dict] = []
        self.deleted: list[dict] = []
        self.ledger: dict[tuple[str, str], list[dict]] = {}
        self.unique: dict[str, set[str]] = {}  # doctype -> fields the ERP keeps unique
        self.named_by: dict[str, str] = {}  # doctype -> the field that names it (else a series)
        self.suffix_on_duplicate: set[str] = set()  # doctypes that rename a duplicate, like Customer
        self.required: dict[str, list[str]] = {}
        self.fields: dict[str, set[str]] = {}  # doctype -> known fields; others are dropped
        self.posts_ledger: set[str] = {"Journal Entry"}
        self.keeps_history: bool = True
        self.skip_ledger: bool = False  # submit without ledger rows, to stage a partial write
        self.rewrites: dict[str, dict] = {}  # doctype -> values the ERP overwrites on insert
        self.before_write = None  # called once, just before the next write is applied
        self.faults: list = []  # one per write call, in order: None, a fault name, or (LATE, seconds)
        self.down: int = 0  # how many of the next reads get no answer
        self.held: list[tuple[float, object]] = []  # (due time, write) held back
        self.sent: list[tuple[str, str, str]] = []  # every write request that left a caller
        self.clock = Clock(self)
        self._tick = 0
        self._series: dict[str, int] = {}

    def login(self, user: str) -> Login:
        return Login(self, user)

    def stamp(self) -> str:
        self._tick += 1
        return (datetime(2026, 1, 1) + timedelta(microseconds=self._tick)).strftime("%Y-%m-%d %H:%M:%S.%f")

    def deliver(self, due: float | None = None) -> list[str]:
        """Let held requests reach the ERP: all of them, or those due by a time."""
        ready = [h for h in self.held if due is None or h[0] <= due]
        self.held = [h for h in self.held if h not in ready]
        out = []
        for _, write in ready:
            try:
                write()
                out.append("ok")
            except Refused as e:
                out.append(f"{e.status} {e.kind}")
        return out

    def count(self, doctype: str, **where) -> int:
        return sum(
            1
            for (dt, _), doc in self.docs.items()
            if dt == doctype and all(doc.get(k) == v for k, v in where.items())
        )


class Login:
    """What one user sees and does. This is the object the reconciler talks to."""

    def __init__(self, world: World, user: str):
        self.world, self.user = world, user

    # Reads

    def _read(self):
        if self.world.down > 0:
            self.world.down -= 1
            raise NoAnswer("the ERP is down")

    def get(self, doctype: str, name: str) -> dict | None:
        self._read()
        doc = self.world.docs.get((doctype, name))
        return copy.deepcopy(doc) if doc else None

    def find(self, doctype, filters, fields, order_by="", limit=50):
        self._read()
        rows = [
            d
            for (dt, _), d in self.world.docs.items()
            if dt == doctype and all(_match(d, f) for f in filters)
        ]
        if order_by:
            field, _, direction = order_by.partition(" ")
            rows.sort(key=lambda d: d.get(field) or "", reverse=direction.strip() == "desc")
        return [{f: d.get(f) for f in fields} for d in rows[:limit]]

    def versions(self, doctype, name, since):
        self._read()
        return [
            {k: h[k] for k in ("owner", "creation", "fields", "docstatus")}
            for h in self.world.history
            if h["doctype"] == doctype and h["name"] == name and h["creation"] > since
        ]

    def deletions(self, doctype, name):
        self._read()
        return [
            {"owner": d["owner"], "creation": d["creation"]}
            for d in self.world.deleted
            if d["doctype"] == doctype and d["name"] == name
        ]

    def unique(self, doctype, field):
        self._read()
        world = self.world
        known = world.fields.get(doctype)
        if known is not None and field not in known:
            return False
        named = world.named_by.get(doctype) == field and doctype not in world.suffix_on_duplicate
        return named or field in world.unique.get(doctype, ())

    def keeps_history(self, doctype):
        self._read()
        return self.world.keeps_history

    def effects(self, doc):
        self._read()
        if doc.get("doctype") not in self.world.posts_ledger:
            return []
        rows = self.world.ledger.get((doc["doctype"], doc["name"]), [])
        state = doc.get("docstatus")
        if state != 1:
            if not rows:
                return []
            return [
                f"{len(rows)} ledger rows are still live"
                if state == 2
                else f"a draft has {len(rows)} ledger rows"
            ]
        return [] if rows else ["the ledger has no rows for it"]

    # Writes

    def insert(self, doctype, doc):
        return self._write("insert", doctype, lambda: self._insert(doctype, copy.deepcopy(doc)))

    def update(self, doctype, name, values, if_modified):
        return self._write(
            "update", doctype, lambda: self._save(doctype, name, copy.deepcopy(values), None, if_modified)
        )

    def set_docstatus(self, doctype, name, docstatus, if_modified):
        return self._write(
            "docstatus", doctype, lambda: self._save(doctype, name, {}, docstatus, if_modified)
        )

    def delete(self, doctype, name):
        return self._write("delete", doctype, lambda: self._delete(doctype, name))

    def _write(self, kind, doctype, apply):
        world = self.world
        world.sent.append((self.user, kind, doctype))
        fault = world.faults.pop(0) if world.faults else None
        if fault == LOST:
            raise NoAnswer("the request was lost")
        if isinstance(fault, tuple) or fault == LATE:
            delay = fault[1] if isinstance(fault, tuple) else float("inf")
            world.held.append((world.clock.now + delay, apply))
            raise NoAnswer("timed out")
        if fault == QUEUED:
            world.held.append((float("inf"), apply))
            return {}
        if fault == ACCEPTED_ONLY:
            return {}
        if world.before_write is not None:
            hook, world.before_write = world.before_write, None
            hook()
        try:
            result = apply()
        except Refused:
            if fault == LOST_ANSWER:
                raise NoAnswer("the answer was lost") from None
            raise
        if fault == LOST_ANSWER:
            raise NoAnswer("the answer was lost")
        return result

    def _insert(self, doctype, doc):
        world = self.world
        known = world.fields.get(doctype)
        if known is not None:
            doc = {k: v for k, v in doc.items() if k in known}
        for field in world.required.get(doctype, []):
            if doc.get(field) in (None, ""):
                raise Refused(417, "MandatoryError", f"Value missing for {doctype}: {field}")
        for field in world.unique.get(doctype, ()):
            if doc.get(field) not in (None, "") and world.count(doctype, **{field: doc[field]}):
                raise Refused(417, "UniqueValidationError", f"{field} must be unique")
        by = world.named_by.get(doctype)
        if by:
            name = str(doc[by])
            if (doctype, name) in world.docs:
                if doctype not in world.suffix_on_duplicate:
                    raise Refused(409, "DuplicateEntryError", f"{doctype} {name} already exists")
                n = 1
                while (doctype, f"{name} - {n}") in world.docs:
                    n += 1
                name = f"{name} - {n}"
        else:
            world._series[doctype] = world._series.get(doctype, 0) + 1
            name = f"{''.join(w[0] for w in doctype.split())}-{world._series[doctype]:05d}"
        now = world.stamp()
        doc.update(world.rewrites.get(doctype, {}))
        doc.update(
            doctype=doctype, name=name, owner=self.user, creation=now, modified=now, modified_by=self.user
        )
        doc.setdefault("docstatus", 0)
        world.docs[(doctype, name)] = doc
        if doc["docstatus"] == 1:
            self._post(doc)
        return copy.deepcopy(doc)

    def _save(self, doctype, name, values, docstatus, if_modified):
        world = self.world
        doc = world.docs.get((doctype, name))
        if doc is None:
            raise Refused(404, "DoesNotExistError", f"{doctype} {name} not found")
        if doc["modified"] != if_modified:
            raise Refused(417, "TimestampMismatchError", f"{name} has been modified after you have opened it")
        old = doc["docstatus"]
        new = old if docstatus is None else docstatus
        if (old, new) not in ((0, 0), (0, 1), (1, 1), (1, 2)):
            raise Refused(417, "DocstatusTransitionError", f"cannot go from {old} to {new}")
        if values and old != 0:
            raise Refused(417, "UpdateAfterSubmitError", "cannot edit a submitted record")
        for field in world.required.get(doctype, []):
            if field in values and values[field] in (None, ""):
                raise Refused(417, "MandatoryError", f"Value missing for {doctype}: {field}")
        changed = sorted(k for k, v in values.items() if doc.get(k) != v)
        doc.update(values)
        doc["docstatus"] = new
        doc["modified"], doc["modified_by"] = world.stamp(), self.user
        if world.keeps_history and (changed or new != old):
            world.history.append(
                {
                    "doctype": doctype,
                    "name": name,
                    "owner": self.user,
                    "creation": world.stamp(),
                    "fields": changed,
                    "docstatus": [old, new] if new != old else None,
                }
            )
        if (old, new) == (0, 1):
            self._post(doc)
        if (old, new) == (1, 2):
            world.ledger.pop((doctype, name), None)
        return copy.deepcopy(doc)

    def _post(self, doc):
        if doc["doctype"] in self.world.posts_ledger and not self.world.skip_ledger:
            self.world.ledger[(doc["doctype"], doc["name"])] = [
                {"debit": 1, "credit": 0},
                {"debit": 0, "credit": 1},
            ]

    def _delete(self, doctype, name):
        world = self.world
        if (doctype, name) not in world.docs:
            raise Refused(404, "DoesNotExistError", f"{doctype} {name} not found")
        del world.docs[(doctype, name)]
        world.deleted.append(
            {"doctype": doctype, "name": name, "owner": self.user, "creation": world.stamp()}
        )


def _match(doc: dict, f: list) -> bool:
    field, op, value = f
    have = doc.get(field)
    if op == "=":
        return have == value
    if op == "!=":
        return have != value
    if op == ">":
        return have is not None and have > value
    if op == ">=":
        return have is not None and have >= value
    if op == "in":
        return have in value
    raise ValueError(f"filter operator {op!r} is not modelled")
