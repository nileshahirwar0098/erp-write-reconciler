"""Run a plan, and pick one up again after any kind of stop.

Every write goes through the same steps: read what is there, record it, record the attempt, send,
read back, label. Starting again after a crash enters at whichever step the log shows, so a
restart never sends a write whose fate has not been read from the ERP first.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from reconciler import decide as rules
from reconciler.erp import Erp, NoAnswer, Refused
from reconciler.log import NO_ANSWER, OK, PLANNED, PREPARED, REFUSED, RESOLVED, Row, WriteLog
from reconciler.model import (
    APPLIED,
    CANCEL,
    CREATE,
    DELETE,
    DONE,
    NOT_APPLIED,
    PENDING,
    REVIEW,
    SUBMIT,
    UPDATE,
    Finding,
)

# When may a write be sent a second time without a person saying so?
NEVER = "never"  # only label; a person decides every resend
PROVEN = "proven"  # when the read-back shows it is not there and a second copy cannot land

FINISHED, STOPPED, WAITING = "finished", "stopped", "waiting"


@dataclass
class Result:
    status: str  # finished | stopped (a person is needed) | waiting (ask again later)
    key: str | None = None
    finding: Finding | None = None


class Runner:
    def __init__(
        self,
        erp: Erp,
        log: WriteLog,
        *,
        resend: str = NEVER,
        settle: float = 150.0,
        max_attempts: int = 3,
        patience: float | None = None,
        clock=time.time,
        sleep=time.sleep,
    ):
        """``settle``: seconds after which a request that was sent can no longer reach the ERP.
        ``patience``: how long one write may keep the run waiting before the run reports "waiting".
        """
        if resend not in (NEVER, PROVEN):
            raise ValueError("resend must be never or proven")
        self.erp, self.log = erp, log
        self.resend, self.settle, self.max_attempts = resend, settle, max_attempts
        self.patience = settle + 60.0 if patience is None else patience
        self.clock, self.sleep = clock, sleep

    def run(self, run_id: str, *, wait: bool = True) -> Result:
        """Take the run as far as it can go. Safe to call again at any time."""
        for row in self.log.rows(run_id):
            if row.status == RESOLVED:
                if row.label in DONE or row.decision == "done":
                    continue
                if row.decision != "again":
                    return Result(STOPPED, row.key, _finding_of(row))
                self.log.start_over(row)
                row = self.log.row(row.run_id, row.seq)
            if row.status in (PLANNED, PREPARED):
                stop = self._let_earlier_requests_land(row, wait)
                if stop is not None:
                    return stop
            stop = self._settle(row.run_id, row.seq, wait)
            if stop is not None:
                return stop
        return Result(FINISHED)

    def _let_earlier_requests_land(self, upcoming: Row, wait: bool) -> Result | None:
        """Do not start a write while a create or delete request sent earlier may still arrive.

        A late update, submit or cancel is harmless: it carries a timestamp the record no longer
        has. A late create can land if a later write has deleted the record that blocked it, and a
        late delete can land on a record a later write created under the same name.
        """
        while True:
            seconds = self._loose_for(upcoming)
            if seconds <= 0:
                return None
            if not wait:
                reason = "a create or delete request sent earlier may still arrive; the next write waits"
                return Result(WAITING, upcoming.key, Finding(PENDING, reason, retry_after=seconds))
            self.sleep(min(seconds, 5.0))

    def _loose_for(self, upcoming: Row) -> float:
        now, longest = self.clock(), 0.0
        for run_id, seq in self.log.unanswered((CREATE, DELETE)):
            if (run_id, seq) == (upcoming.run_id, upcoming.seq):
                continue
            row = self.log.row(run_id, seq)
            attempts = self.log.attempts(row)
            silent = [a for a in attempts if a.outcome in (None, NO_ANSWER)]
            answered = any(a.outcome == OK and a.round == row.round for a in attempts)
            if row.label == APPLIED and not answered and len(silent) == 1:
                continue  # its one silent request is the one that landed
            longest = max([longest] + [a.started + self.settle - now for a in silent])
        return longest

    def _settle(self, run_id: str, seq: int, wait: bool) -> Result | None:
        """Bring one write to a final label. Returns None when the run may move on."""
        give_up = self.clock() + self.patience
        while True:
            row = self.log.row(run_id, seq)
            attempts = self.log.attempts(row)
            sent = len([a for a in attempts if a.round == row.round])

            if row.status == PLANNED:
                name = row.name or (self.log.result_name(run_id, row.ref) if row.ref else None)
                try:
                    before = rules.prepare(self.erp, row, name)
                except NoAnswer as e:
                    waiting = Finding(PENDING, f"the ERP did not answer ({e})", retry_after=2.0)
                    if not wait or self.clock() >= give_up:
                        return Result(WAITING, row.key, waiting)
                    self.sleep(2.0)
                    continue
                if isinstance(before, Finding):
                    self.log.resolve(row, before)
                    return None if before.label in DONE else Result(STOPPED, row.key, before)
                self.log.set_before(row, name, before)
                continue

            if row.status == PREPARED:
                self._send(row)
                continue

            found = rules.decide(
                self.erp,
                row,
                attempts,
                now=self.clock(),
                settle=self.settle,
                claimed=self.log.claimed(row.doctype, but=row),
            )
            proven = self.resend == PROVEN and found.resend_ok
            if found.label in (PENDING, NOT_APPLIED) and proven and sent < self.max_attempts:
                # Not there, and a second copy cannot land: send it again.
                self.sleep(min(0.25 * 2**sent, 5.0))
                self.log.send_again(row)
                continue
            if found.label == PENDING:
                if not wait or self.clock() >= give_up:
                    return Result(WAITING, row.key, found)
                self.sleep(max(0.05, min(found.retry_after, 2.0)))
                continue
            if found.label == NOT_APPLIED and proven:
                found.reason += f"; sent {sent} times without an answer"
            self.log.resolve(row, found)
            return None if found.label in DONE else Result(STOPPED, row.key, found)

    def _send(self, row: Row) -> None:
        """Send one request. The attempt is on disk before it leaves, and its outcome after."""
        n = self.log.start_attempt(row)
        try:
            doc = self._call(row)
        except Refused as e:
            self.log.end_attempt(row, n, REFUSED, http_status=e.status, detail=f"{e.kind}: {e.message}")
        except NoAnswer as e:
            self.log.end_attempt(row, n, NO_ANSWER, detail=str(e))
        else:
            name = doc.get("name") if isinstance(doc, dict) else None
            self.log.end_attempt(row, n, OK, http_status=200, returned_name=name)

    def _call(self, row: Row):
        if row.op == CREATE:
            doc = dict(row.values)
            if row.key_field:
                doc[row.key_field] = row.key_value
            return self.erp.insert(row.doctype, doc)
        seen = row.before["doc"]["modified"]
        if row.op == UPDATE:
            return self.erp.update(row.doctype, row.name, row.values, if_modified=seen)
        if row.op == SUBMIT:
            return self.erp.set_docstatus(row.doctype, row.name, 1, if_modified=seen)
        if row.op == CANCEL:
            return self.erp.set_docstatus(row.doctype, row.name, 2, if_modified=seen)
        if row.op == DELETE:
            return self.erp.delete(row.doctype, row.name)
        raise ValueError(row.op)


def _finding_of(row: Row) -> Finding:
    return Finding(row.label or REVIEW, row.reason or "", row.evidence, row.result_name)
