"""Read the ERP and say what happened to a write.

The answer the ERP gave to the request, if it gave one, is a hint. The label always comes from
reading the record back. Three rules cover every write on an existing record:

1. The record is as it was before the write: the write is not there.
2. The record changed, and its own history shows this login making this change: the write is there.
3. Anything else changed it: a person decides, with the history attached.

"Not there" becomes final only once no request for the write can still arrive. Until then the
finding is pending.
"""

from __future__ import annotations

from reconciler.erp import Erp, NoAnswer
from reconciler.log import NO_ANSWER, OK, REFUSED, Attempt, Row
from reconciler.model import (
    APPLIED,
    CANCEL,
    CREATE,
    DELETE,
    NOT_APPLIED,
    PARTIAL,
    PENDING,
    REVIEW,
    SATISFIED,
    SUBMIT,
    UPDATE,
    Finding,
    differences,
    same,
)

_STATE = {0: "a draft", 1: "submitted", 2: "cancelled"}
_STAMP = ("name", "owner", "creation", "modified", "modified_by", "docstatus")


def _stamp(doc: dict) -> dict:
    return {k: doc.get(k) for k in _STAMP if k in doc}


def _people(history: list[dict], but: str) -> str:
    """Name who else changed a record, for a reason line."""
    others = [h for h in history if h["owner"] != but]
    if not others:
        return ""
    first = others[0]
    more = f" and {len(others) - 1} more" if len(others) > 1 else ""
    return f"{first['owner']} at {first['creation']}{more}"


def _history_from(row: Row) -> str:
    """Changes entered in the record's history after this moment came after the before-image."""
    return row.before.get("history_from") or row.before["doc"]["modified"]


def prepare(erp: Erp, row: Row, name: str | None) -> dict | Finding:
    """Read what is there before the first send.

    Returns the before-image to keep, or a finding when the write should not go out at all.
    """
    if row.op == CREATE:
        return _prepare_create(erp, row)
    if not name:
        return Finding(REVIEW, f"write {row.ref!r} produced no record for this one to act on")
    doc = erp.get(row.doctype, name)
    if doc is None:
        if row.op == DELETE:
            return Finding(SATISFIED, "the record does not exist", name=name)
        return Finding(REVIEW, "the record does not exist", name=name)
    stale = [
        f"{field} is {doc.get(field)!r}, and the plan was approved against {value!r}"
        for field, value in row.expect.items()
        if not same(doc.get(field), value)
    ]
    if stale:
        reason = "the record changed since the plan was approved: " + "; ".join(stale)
        return Finding(REVIEW, reason, {"read": _stamp(doc)}, name=name)
    status = doc.get("docstatus", 0)
    if row.op == UPDATE and not differences(row.values, doc):
        return Finding(SATISFIED, "the record already holds the planned values", {"read": _stamp(doc)}, name)
    if row.op == SUBMIT and status != 0:
        label = SATISFIED if status == 1 else REVIEW
        return Finding(label, f"the record is already {_STATE[status]}", {"read": _stamp(doc)}, name)
    if row.op == CANCEL and status != 1:
        label = SATISFIED if status == 2 else REVIEW
        return Finding(label, f"the record is {_STATE[status]}", {"read": _stamp(doc)}, name)
    # The change that produced this state may be entered in the history a moment after the record
    # itself. Whatever is there now belongs to the before-image, not to this write.
    seen = erp.versions(row.doctype, name, since=doc["modified"])
    return {"doc": doc, "history_from": seen[-1]["creation"] if seen else doc["modified"]}


def _prepare_create(erp: Erp, row: Row) -> dict | Finding:
    if row.key_field:
        if not erp.unique(row.doctype, row.key_field):
            # Without the ERP's own refusal of a second copy, nothing proves a resend is safe.
            reason = (
                f"{row.doctype} has no unique field {row.key_field!r} in this ERP, "
                "so it cannot be the key of a create; nothing was sent"
            )
            return Finding(REVIEW, reason)
        found = erp.find(row.doctype, [[row.key_field, "=", row.key_value]], list(_STAMP), limit=5)
        if not found:
            return {"mode": "key"}
        doc = erp.get(row.doctype, found[0]["name"]) or found[0]
        evidence = {"found": [_stamp(f) for f in found], "differences": differences(row.values, doc)}
        if len(found) == 1 and not evidence["differences"]:
            reason = (
                f"{doc['name']} already exists with the planned content "
                f"(created by {doc.get('owner')} at {doc.get('creation')})"
            )
            return Finding(SATISFIED, reason, evidence, name=doc["name"])
        reason = (
            f"{row.key_field} {row.key_value!r} is already used by {doc['name']}, "
            f"created by {doc.get('owner')} at {doc.get('creation')}"
        )
        return Finding(REVIEW, reason, evidence)
    # No unique field to go by. Remember what this login had already created, so that anything
    # found later can be told apart from it.
    recent = erp.find(
        row.doctype, [["owner", "=", erp.user]], ["name", "creation"], order_by="creation desc", limit=50
    )
    return {
        "mode": "content",
        "names": [r["name"] for r in recent],
        "creation": recent[0]["creation"] if recent else None,
    }


def decide(
    erp: Erp, row: Row, attempts: list[Attempt], *, now: float, settle: float, claimed: set[str]
) -> Finding:
    """Label a write that has been sent at least once, by reading the ERP.

    ``settle`` is how many seconds after it was sent a request can still reach the ERP.
    ``claimed`` holds records that other writes in the log already account for.
    """
    current = [a for a in attempts if a.round == row.round]
    waits = _Waits(attempts, current, now, settle)
    returned = [a.returned_name for a in current if a.returned_name]
    try:
        if row.op == CREATE:
            if (row.before or {}).get("mode") == "key":
                return _create_by_key(erp, row, waits, returned)
            return _create_by_content(erp, row, waits, returned, claimed)
        if row.op == UPDATE:
            return _update(erp, row, waits)
        if row.op in (SUBMIT, CANCEL):
            return _docstatus(erp, row, waits, 1 if row.op == SUBMIT else 2)
        return _delete(erp, row, waits)
    except NoAnswer as e:
        return Finding(PENDING, f"the ERP did not answer the read-back ({e})", retry_after=2.0)


class _Waits:
    """Which earlier requests could still arrive, and for how long."""

    def __init__(self, attempts: list[Attempt], current: list[Attempt], now: float, settle: float):
        # Every request ever sent for this write counts here, whoever restarted it since.
        open_ = [a for a in attempts if a.outcome in (None, NO_ANSWER)]
        self.in_flight = max((a.started + settle - now for a in open_), default=0.0)
        accepted = [a for a in current if a.outcome == OK]
        self.accepted = bool(accepted)
        self.accepted_wait = max(((a.ended or a.started) + settle - now for a in accepted), default=0.0)
        self.refused = bool(current) and current[-1].outcome == REFUSED
        self.refusal = current[-1].detail if self.refused else ""

    def not_there(self, evidence: dict, name: str | None, *, guarded: bool) -> Finding:
        """The write is not in the ERP. Say whether that is final, and whether it may be sent again.

        ``guarded`` means the ERP itself would refuse a second copy, so a resend need not wait.
        """
        if self.accepted:
            # The ERP said yes and nothing changed. Some ERPs queue work and answer early.
            if self.accepted_wait > 0:
                reason = "the ERP accepted the write, and it is not in the record yet"
                return Finding(PENDING, reason, evidence, name, retry_after=self.accepted_wait)
            return Finding(REVIEW, "the ERP accepted the write, and the record never changed", evidence, name)
        if self.in_flight > 0:
            reason = "not applied so far; a request sent earlier may still arrive"
            ok = guarded and not self.refused
            return Finding(PENDING, reason, evidence, name, resend_ok=ok, retry_after=self.in_flight)
        if self.refused:
            return Finding(NOT_APPLIED, f"the ERP refused it: {self.refusal}", evidence, name)
        return Finding(
            NOT_APPLIED, "the record is as it was before the write", evidence, name, resend_ok=True
        )


def _update(erp: Erp, row: Row, waits: _Waits) -> Finding:
    before = row.before["doc"]
    cur = erp.get(row.doctype, row.name)
    if cur is None:
        gone = erp.deletions(row.doctype, row.name)
        return Finding(REVIEW, "the record no longer exists", {"deletions": gone}, row.name)
    evidence = {"read": _stamp(cur)}
    if cur["modified"] == before["modified"]:
        return waits.not_there(evidence, row.name, guarded=True)
    history = erp.versions(row.doctype, row.name, since=_history_from(row))
    evidence["history"] = history
    changing = {f for f, v in row.values.items() if differences({f: v}, before)}
    mine = [h for h in history if h["owner"] == erp.user and changing <= set(h["fields"])]
    missing = differences(row.values, cur)
    who = _people(history, erp.user)
    if mine:
        at = mine[0]["creation"]
        made = f"the change is in the record's history, made by {erp.user} at {at}"
        if not missing:
            return Finding(APPLIED, made, evidence, row.name)
        evidence["differences"] = missing
        if who:
            return Finding(APPLIED, f"{made}; {who} changed it again afterwards", evidence, row.name)
        reason = (
            f"the record's history shows this login changing these fields at {at}, "
            "and they do not hold the planned values"
        )
        return Finding(REVIEW, reason, evidence, row.name)
    if not erp.keeps_history(row.doctype) and cur.get("modified_by") == erp.user and not missing:
        reason = (
            f"no change history is kept for {row.doctype}; "
            "the record was last saved by this login and holds the planned values"
        )
        return Finding(APPLIED, reason, evidence, row.name)
    evidence["differences"] = missing
    by = who or f"{cur.get('modified_by')} at {cur.get('modified')}"
    return Finding(REVIEW, f"the record was changed after it was read, by {by}", evidence, row.name)


def _docstatus(erp: Erp, row: Row, waits: _Waits, target: int) -> Finding:
    before = row.before["doc"]
    start = before.get("docstatus", 0)
    cur = erp.get(row.doctype, row.name)
    if cur is None:
        gone = erp.deletions(row.doctype, row.name)
        return Finding(REVIEW, "the record no longer exists", {"deletions": gone}, row.name)
    evidence = {"read": _stamp(cur)}
    if cur["modified"] == before["modified"]:
        return waits.not_there(evidence, row.name, guarded=True)
    history = erp.versions(row.doctype, row.name, since=_history_from(row))
    evidence["history"] = history
    mine = [h for h in history if h["owner"] == erp.user and h.get("docstatus") == [start, target]]
    untracked = not mine and not erp.keeps_history(row.doctype)
    by_this_login = bool(mine) or (untracked and cur.get("modified_by") == erp.user)
    who = _people(history, erp.user)
    now_is = _STATE.get(cur.get("docstatus"), "in an unknown state")
    if by_this_login and cur.get("docstatus") == target:
        missing = erp.effects(cur)
        if missing:
            evidence["missing"] = missing
            return Finding(PARTIAL, f"the record is {now_is}, but: " + "; ".join(missing), evidence, row.name)
        when = mine[0]["creation"] if mine else cur.get("modified")
        return Finding(APPLIED, f"the record is {now_is}, by this login at {when}", evidence, row.name)
    if mine:
        later = who or "this login, in some other way,"
        reason = (
            f"the write was applied at {mine[0]['creation']}; {later} then changed the record, now {now_is}"
        )
        return Finding(APPLIED, reason, evidence, row.name)
    by = who or f"{cur.get('modified_by')} at {cur.get('modified')}"
    return Finding(
        REVIEW, f"the record was changed after it was read, by {by}; it is now {now_is}", evidence, row.name
    )


def _delete(erp: Erp, row: Row, waits: _Waits) -> Finding:
    before = row.before["doc"]
    cur = erp.get(row.doctype, row.name)
    if cur is None:
        gone = erp.deletions(row.doctype, row.name)
        evidence = {"deletions": gone}
        if not gone:
            return Finding(
                APPLIED, "the record is gone; the ERP kept no record of who deleted it", evidence, row.name
            )
        last = gone[-1]
        if last["owner"] == erp.user:
            return Finding(APPLIED, f"deleted by this login at {last['creation']}", evidence, row.name)
        return Finding(REVIEW, f"deleted by {last['owner']} at {last['creation']}", evidence, row.name)
    evidence = {"read": _stamp(cur)}
    if cur["modified"] == before["modified"]:
        # A delete carries no condition, so a resend has the same exposure as the first send:
        # the record is checked against the before-image, and then deleted.
        return waits.not_there(evidence, row.name, guarded=True)
    history = erp.versions(row.doctype, row.name, since=_history_from(row))
    evidence["history"] = history
    by = _people(history, erp.user) or f"{cur.get('modified_by')} at {cur.get('modified')}"
    return Finding(
        REVIEW, f"the record still exists and was changed after it was read, by {by}", evidence, row.name
    )


def _create_by_key(erp: Erp, row: Row, waits: _Waits, returned: list[str]) -> Finding:
    found = erp.find(row.doctype, [[row.key_field, "=", row.key_value]], list(_STAMP), limit=5)
    evidence = {"key": {row.key_field: row.key_value}, "found": [_stamp(f) for f in found]}
    if not found:
        for name in returned:
            # The ERP said it created a record, and no record carries the key.
            if erp.get(row.doctype, name) is not None:
                evidence["returned"] = returned
                reason = f"{name} was created without the key: {row.doctype} did not keep {row.key_field}"
                return Finding(REVIEW, reason, evidence, name)
        return waits.not_there(evidence, None, guarded=True)
    if len(found) > 1:
        names = ", ".join(f["name"] for f in found)
        reason = f"{len(found)} records carry this key ({names}); the field is not unique in this ERP"
        return Finding(REVIEW, reason, evidence)
    return _created(erp, row, found[0]["name"], evidence)


def _create_by_content(erp: Erp, row: Row, waits: _Waits, returned: list[str], claimed: set[str]) -> Finding:
    """No unique field: look for what this login created since the write was planned."""
    mark = row.before or {}
    filters = [["owner", "=", erp.user]]
    if mark.get("creation"):
        filters.append(["creation", ">=", mark["creation"]])
    recent = erp.find(row.doctype, filters, ["name", "creation"], order_by="creation desc", limit=500)
    skip = set(mark.get("names", [])) | claimed
    names = []
    for r in reversed(recent):
        if r["name"] in skip:
            continue
        doc = erp.get(row.doctype, r["name"])
        if doc is not None and not differences(row.values, doc):
            names.append(r["name"])
    # A record the ERP named in its answer counts even if its content came out different.
    names += [n for n in returned if n not in names and n not in skip and erp.get(row.doctype, n)]
    evidence = {"new_records": names, "returned": returned}
    if not names:
        # Nothing here stops a second copy, so a resend has to wait until no request can arrive.
        return waits.not_there(evidence, None, guarded=False)
    if len(names) > 1:
        reason = f"{len(names)} new records belong to this one write: {', '.join(names)}"
        return Finding(REVIEW, reason, evidence)
    return _created(erp, row, names[0], evidence)


def _created(erp: Erp, row: Row, name: str, evidence: dict) -> Finding:
    doc = erp.get(row.doctype, name)
    if doc is None:
        return Finding(REVIEW, f"{name} was found and then could not be read", evidence, name)
    evidence["read"] = _stamp(doc)
    if doc.get("owner") != erp.user:
        reason = f"{name} holds this key, and {doc.get('owner')} created it at {doc.get('creation')}"
        return Finding(REVIEW, reason, evidence, name)
    wrong = differences(row.values, doc)
    if wrong:
        evidence["differences"] = wrong
        return Finding(REVIEW, f"{name} was created, and its content is not what was planned", evidence, name)
    if doc.get("docstatus") == 1:
        missing = erp.effects(doc)
        if missing:
            evidence["missing"] = missing
            return Finding(PARTIAL, f"{name} is submitted, but: " + "; ".join(missing), evidence, name)
    return Finding(APPLIED, f"{name} was created by this login at {doc.get('creation')}", evidence, name)
