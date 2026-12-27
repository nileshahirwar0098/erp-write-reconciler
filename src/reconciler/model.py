"""The types the rest of the package shares: a planned write, and what was found out about it."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

CREATE, UPDATE, SUBMIT, CANCEL, DELETE = "create", "update", "submit", "cancel", "delete"
OPS = (CREATE, UPDATE, SUBMIT, CANCEL, DELETE)

# Final labels. Each answers one question: did this write take effect?
APPLIED = "applied"  # yes, once
NOT_APPLIED = "not_applied"  # no, and no request for it can still arrive
PARTIAL = "partial"  # the record changed, but something that must follow from it is missing
REVIEW = "review"  # the evidence does not settle it, or someone else changed the record: a person decides
SATISFIED = "satisfied"  # the planned state already held before anything was sent
# Not final: a request may still arrive, or the ERP did not answer the read.
PENDING = "pending"

FINAL = (APPLIED, NOT_APPLIED, PARTIAL, REVIEW, SATISFIED)
DONE = (APPLIED, SATISFIED)  # the run may move on to the next write


@dataclass(frozen=True)
class Write:
    """One planned write.

    ``key`` names the write inside its plan. A create has neither ``name`` nor ``ref``; every other
    write has exactly one: ``name`` is the record, ``ref`` is the key of an earlier create in the
    same plan whose record it acts on.

    ``values`` is the document for a create and the fields to set for an update.

    ``key_field`` (create only) names a field the ERP keeps unique. If ``values`` already has it,
    that value is the key (an item code, say). If not, the log's own key for the write is put there.

    ``expect`` holds field values the approver saw. They are checked before anything is sent.
    """

    key: str
    op: str
    doctype: str
    name: str | None = None
    ref: str | None = None
    values: dict = field(default_factory=dict)
    key_field: str | None = None
    expect: dict = field(default_factory=dict)


@dataclass
class Finding:
    """What reading the ERP back showed about one write."""

    label: str
    reason: str
    evidence: dict = field(default_factory=dict)
    name: str | None = None  # the record the write produced or acted on, when known
    resend_ok: bool = False  # sending it again cannot apply it twice
    retry_after: float = 0.0  # pending only: seconds until asking again can give a final answer


class PlanError(ValueError):
    """The plan file is not usable."""


def load_plan(data: dict) -> list[Write]:
    """Check a plan and turn it into writes. Raises PlanError with the first problem found."""
    if not isinstance(data, dict) or not isinstance(data.get("writes"), list) or not data["writes"]:
        raise PlanError('a plan is {"writes": [...]} with at least one write')
    writes: list[Write] = []
    creates: set[str] = set()
    seen: set[str] = set()
    known = {"key", "op", "doctype", "name", "ref", "values", "key_field", "expect"}
    for i, raw in enumerate(data["writes"], start=1):
        where = f"write {i}"
        if not isinstance(raw, dict):
            raise PlanError(f"{where}: not an object")
        extra = set(raw) - known
        if extra:
            raise PlanError(f"{where}: unknown field {min(extra)!r}")
        key, op, doctype = raw.get("key"), raw.get("op"), raw.get("doctype")
        if not isinstance(key, str) or not key:
            raise PlanError(f"{where}: needs a key")
        where = f"write {i} ({key})"
        if key in seen:
            raise PlanError(f"{where}: the key is used twice")
        if op not in OPS:
            raise PlanError(f"{where}: op must be one of {', '.join(OPS)}")
        if not isinstance(doctype, str) or not doctype:
            raise PlanError(f"{where}: needs a doctype")
        name, ref = raw.get("name"), raw.get("ref")
        values, expect = raw.get("values", {}), raw.get("expect", {})
        if not isinstance(values, dict) or not isinstance(expect, dict):
            raise PlanError(f"{where}: values and expect must be objects")
        if op == CREATE:
            if name or ref:
                raise PlanError(f"{where}: a create takes no name or ref")
            if not values:
                raise PlanError(f"{where}: a create needs values")
            if expect:
                raise PlanError(f"{where}: a create takes no expect")
        else:
            if bool(name) == bool(ref):
                raise PlanError(f"{where}: needs exactly one of name and ref")
            if ref and ref not in creates:
                raise PlanError(f"{where}: ref {ref!r} is not an earlier create in this plan")
            if raw.get("key_field"):
                raise PlanError(f"{where}: key_field is for creates only")
            if op == UPDATE and not values:
                raise PlanError(f"{where}: an update needs values")
            if op != UPDATE and values:
                raise PlanError(f"{where}: only creates and updates take values")
        writes.append(
            Write(
                key=key,
                op=op,
                doctype=doctype,
                name=name or None,
                ref=ref or None,
                values=values,
                key_field=raw.get("key_field") or None,
                expect=expect,
            )
        )
        seen.add(key)
        if op == CREATE:
            creates.add(key)
    return writes


def same(a, b) -> bool:
    """Are two field values the same, as an ERP stores them? Empty string and null are one value."""
    if a in (None, "") and b in (None, ""):
        return True
    if isinstance(a, bool):
        a = int(a)
    if isinstance(b, bool):
        b = int(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    return a == b


def differences(want: dict, have: dict) -> list[str]:
    """Where a record does not hold the planned values. Child tables are compared row by row."""
    out: list[str] = []
    for name, value in want.items():
        got = have.get(name)
        if isinstance(value, list):
            rows = got if isinstance(got, list) else []
            if len(rows) != len(value):
                out.append(f"{name}: {len(rows)} rows, planned {len(value)}")
                continue
            for i, (planned, row) in enumerate(zip(value, rows, strict=True), start=1):
                if not isinstance(planned, dict) or not isinstance(row, dict):
                    if planned != row:
                        out.append(f"{name} row {i}: {row!r}, planned {planned!r}")
                    continue
                for col, cell in planned.items():
                    if not same(cell, row.get(col)):
                        out.append(f"{name} row {i} {col}: {row.get(col)!r}, planned {cell!r}")
        elif not same(value, got):
            out.append(f"{name}: {got!r}, planned {value!r}")
    return out
