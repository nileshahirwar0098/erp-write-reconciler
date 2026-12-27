"""The write log: one SQLite file that outlives the process.

A write is recorded before it is sent, and each attempt is recorded as started before the request
leaves. If the process dies, the log shows a request that may have gone out and has no recorded
outcome. That is the same state a timeout leaves, and it is handled the same way: by reading the ERP.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

from reconciler.model import CREATE, Finding, Write

PLANNED, PREPARED, SENT, RESOLVED = "planned", "prepared", "sent", "resolved"

# Attempt outcomes. None means the outcome was never recorded: the process died around the send.
OK, REFUSED, NO_ANSWER = "ok", "refused", "no_answer"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
    id      TEXT PRIMARY KEY,
    created REAL NOT NULL,
    erp     TEXT NOT NULL,
    login   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS write (
    run_id      TEXT NOT NULL REFERENCES run(id),
    seq         INTEGER NOT NULL,
    key         TEXT NOT NULL,
    op          TEXT NOT NULL,
    doctype     TEXT NOT NULL,
    name        TEXT,
    ref         TEXT,
    body        TEXT NOT NULL,
    key_value   TEXT,
    status      TEXT NOT NULL DEFAULT 'planned',
    before      TEXT,
    label       TEXT,
    reason      TEXT,
    evidence    TEXT,
    result_name TEXT,
    resolved    REAL,
    decision    TEXT,
    note        TEXT,
    round       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, seq),
    UNIQUE (run_id, key)
);
CREATE TABLE IF NOT EXISTS attempt (
    run_id        TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    n             INTEGER NOT NULL,
    started       REAL NOT NULL,
    ended         REAL,
    outcome       TEXT,
    http_status   INTEGER,
    detail        TEXT,
    returned_name TEXT,
    round         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, seq, n)
);
"""


@dataclass
class Row:
    """One write as the log holds it."""

    run_id: str
    seq: int
    key: str
    op: str
    doctype: str
    name: str | None
    ref: str | None
    values: dict
    key_field: str | None
    expect: dict
    key_value: str | None
    status: str
    before: dict | None
    label: str | None
    reason: str | None
    evidence: dict = field(default_factory=dict)
    result_name: str | None = None
    decision: str | None = None
    note: str | None = None
    round: int = 0  # goes up each time a person says "again"


@dataclass
class Attempt:
    n: int
    started: float
    ended: float | None
    outcome: str | None
    http_status: int | None
    detail: str
    returned_name: str | None
    round: int = 0


class InUse(RuntimeError):
    """Another process is running this log."""


class WriteLog:
    def __init__(self, path: str, clock=time.time):
        self.path = path
        self.clock = clock
        self._lock: sqlite3.Connection | None = None
        # Autocommit: each statement is durable when it returns. WAL with synchronous=FULL syncs the
        # log on every commit, so "attempt started" is on disk before the request is sent.
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None
        self.db.close()

    def lock(self) -> None:
        """Take the log for this process, until it closes the log or dies.

        Two processes running one log would each send the next write. The lock is an exclusive
        transaction on a second SQLite file, which the operating system releases with the process.
        """
        held = sqlite3.connect(self.path + ".lock", isolation_level=None, timeout=0)
        try:
            held.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            held.close()
            raise InUse(f"another process is running {self.path}") from None
        self._lock = held

    @contextmanager
    def _together(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # Runs

    def new_run(self, erp: str, login: str, writes: list[Write]) -> str:
        run_id = uuid.uuid4().hex[:12]
        with self._together():
            self.db.execute(
                "INSERT INTO run (id, created, erp, login) VALUES (?, ?, ?, ?)",
                (run_id, self.clock(), erp, login),
            )
            for seq, w in enumerate(writes, start=1):
                key_value = None
                if w.op == CREATE and w.key_field:
                    # A value the plan already carries (an item code) is the key. Otherwise the log
                    # makes one, and it stays the same across every attempt and every restart.
                    planned = w.values.get(w.key_field)
                    key_value = str(planned) if planned not in (None, "") else uuid.uuid4().hex
                body = {"values": w.values, "key_field": w.key_field, "expect": w.expect}
                self.db.execute(
                    "INSERT INTO write (run_id, seq, key, op, doctype, name, ref, body, key_value)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run_id, seq, w.key, w.op, w.doctype, w.name, w.ref, json.dumps(body), key_value),
                )
        return run_id

    def runs(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM run ORDER BY created")]

    def latest_run(self) -> str | None:
        got = self.db.execute("SELECT id FROM run ORDER BY created DESC, rowid DESC LIMIT 1").fetchone()
        return got["id"] if got else None

    def run_info(self, run_id: str) -> dict | None:
        got = self.db.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        return dict(got) if got else None

    # Writes

    @staticmethod
    def _row(r: sqlite3.Row) -> Row:
        body = json.loads(r["body"])
        return Row(
            run_id=r["run_id"],
            seq=r["seq"],
            key=r["key"],
            op=r["op"],
            doctype=r["doctype"],
            name=r["name"],
            ref=r["ref"],
            values=body["values"],
            key_field=body["key_field"],
            expect=body["expect"],
            key_value=r["key_value"],
            status=r["status"],
            before=json.loads(r["before"]) if r["before"] else None,
            label=r["label"],
            reason=r["reason"],
            evidence=json.loads(r["evidence"]) if r["evidence"] else {},
            result_name=r["result_name"],
            decision=r["decision"],
            note=r["note"],
            round=r["round"],
        )

    def rows(self, run_id: str) -> list[Row]:
        got = self.db.execute("SELECT * FROM write WHERE run_id = ? ORDER BY seq", (run_id,))
        return [self._row(r) for r in got]

    def row(self, run_id: str, seq: int) -> Row:
        got = self.db.execute("SELECT * FROM write WHERE run_id = ? AND seq = ?", (run_id, seq)).fetchone()
        return self._row(got)

    def row_by_key(self, run_id: str, key: str) -> Row | None:
        got = self.db.execute("SELECT * FROM write WHERE run_id = ? AND key = ?", (run_id, key)).fetchone()
        return self._row(got) if got else None

    def set_before(self, row: Row, name: str | None, before: dict) -> None:
        """Record what was read before the first send. The write is now ready to go out."""
        self.db.execute(
            "UPDATE write SET status = ?, name = ?, before = ? WHERE run_id = ? AND seq = ?",
            (PREPARED, name, json.dumps(before), row.run_id, row.seq),
        )

    def start_attempt(self, row: Row) -> int:
        """Record that a request is about to leave. Returns the attempt number."""
        with self._together():
            n = self.db.execute(
                "SELECT COALESCE(MAX(n), 0) + 1 FROM attempt WHERE run_id = ? AND seq = ?",
                (row.run_id, row.seq),
            ).fetchone()[0]
            self.db.execute(
                "INSERT INTO attempt (run_id, seq, n, started, round)"
                " SELECT ?, ?, ?, ?, round FROM write WHERE run_id = ? AND seq = ?",
                (row.run_id, row.seq, n, self.clock(), row.run_id, row.seq),
            )
            self.db.execute(
                "UPDATE write SET status = ? WHERE run_id = ? AND seq = ?",
                (SENT, row.run_id, row.seq),
            )
        return n

    def end_attempt(
        self,
        row: Row,
        n: int,
        outcome: str,
        *,
        http_status: int | None = None,
        detail: str = "",
        returned_name: str | None = None,
    ) -> None:
        self.db.execute(
            "UPDATE attempt SET ended = ?, outcome = ?, http_status = ?, detail = ?, returned_name = ?"
            " WHERE run_id = ? AND seq = ? AND n = ?",
            (self.clock(), outcome, http_status, detail[:500], returned_name, row.run_id, row.seq, n),
        )

    def attempts(self, row: Row) -> list[Attempt]:
        got = self.db.execute(
            "SELECT * FROM attempt WHERE run_id = ? AND seq = ? ORDER BY n", (row.run_id, row.seq)
        )
        return [
            Attempt(
                n=r["n"],
                started=r["started"],
                ended=r["ended"],
                outcome=r["outcome"],
                http_status=r["http_status"],
                detail=r["detail"] or "",
                returned_name=r["returned_name"],
                round=r["round"],
            )
            for r in got
        ]

    def send_again(self, row: Row) -> None:
        """Back to ready, with the same before-image: the next request carries the same condition."""
        self.db.execute(
            "UPDATE write SET status = ? WHERE run_id = ? AND seq = ?",
            (PREPARED, row.run_id, row.seq),
        )

    def resolve(self, row: Row, finding: Finding) -> None:
        self.db.execute(
            "UPDATE write SET status = ?, label = ?, reason = ?, evidence = ?, result_name = ?,"
            " resolved = ? WHERE run_id = ? AND seq = ?",
            (
                RESOLVED,
                finding.label,
                finding.reason,
                json.dumps(finding.evidence, default=str),
                finding.name,
                self.clock(),
                row.run_id,
                row.seq,
            ),
        )

    def decide(self, row: Row, decision: str, note: str = "") -> None:
        """Record a person's decision on a write the run stopped at: ``done`` or ``again``."""
        if decision not in ("done", "again"):
            raise ValueError("decision must be done or again")
        self.db.execute(
            "UPDATE write SET decision = ?, note = ? WHERE run_id = ? AND seq = ?",
            (decision, note, row.run_id, row.seq),
        )

    def start_over(self, row: Row) -> None:
        """A person said "again": forget the old before-image and plan the write afresh.

        Earlier attempts stay in the log. They no longer count towards the attempt limit, and they
        still count as requests that may arrive.
        """
        self.db.execute(
            "UPDATE write SET status = ?, before = NULL, label = NULL, reason = NULL, evidence = NULL,"
            " resolved = NULL, decision = NULL, round = round + 1 WHERE run_id = ? AND seq = ?",
            (PLANNED, row.run_id, row.seq),
        )

    def unanswered(self, ops: tuple[str, ...]) -> list[tuple[str, int]]:
        """Writes of these kinds, in any run, that have a request with no recorded answer."""
        marks = ", ".join("?" for _ in ops)
        got = self.db.execute(
            "SELECT DISTINCT a.run_id, a.seq FROM attempt a JOIN write w"
            " ON w.run_id = a.run_id AND w.seq = a.seq"
            f" WHERE w.op IN ({marks}) AND (a.outcome IS NULL OR a.outcome = ?)",
            (*ops, NO_ANSWER),
        )
        return [(r["run_id"], r["seq"]) for r in got]

    def result_name(self, run_id: str, key: str) -> str | None:
        got = self.db.execute(
            "SELECT result_name FROM write WHERE run_id = ? AND key = ?", (run_id, key)
        ).fetchone()
        return got["result_name"] if got else None

    def claimed(self, doctype: str, but: Row) -> set[str]:
        """Records of this doctype that other writes in this log already account for."""
        got = self.db.execute(
            "SELECT result_name FROM write WHERE doctype = ? AND op = ? AND result_name IS NOT NULL"
            " AND NOT (run_id = ? AND seq = ?)",
            (doctype, CREATE, but.run_id, but.seq),
        )
        return {r["result_name"] for r in got}
