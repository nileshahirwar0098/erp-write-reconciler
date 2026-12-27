"""The ERPNext adapter against a small local web server: which answers count as an answer."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from reconciler.erp import NoAnswer, Refused
from reconciler.erpnext import ERPNext

FRAPPE_417 = {
    "exception": "frappe.exceptions.TimestampMismatchError: Error: A-1 (Item) has been modified after you have opened it.",
    "exc_type": "TimestampMismatchError",
    "_server_messages": json.dumps(
        [json.dumps({"message": "Error: <b>A-1</b> (Item) has been modified after you have opened it."})]
    ),
}


class Stub(BaseHTTPRequestHandler):
    """Answers according to the path, and remembers what it was sent."""

    seen: list[dict] = []

    def log_message(self, *args):
        pass

    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        Stub.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": json.loads(body) if body else None,
            }
        )
        path = self.path.split("?")[0]
        if path.endswith("/refused"):
            return self._send(417, json.dumps(FRAPPE_417))
        if path.endswith("/missing"):
            return self._send(404, json.dumps({"exc_type": "DoesNotExistError"}))
        if path.endswith("/gateway"):
            return self._send(502, "<html><body>502 Bad Gateway</body></html>", "text/html")
        if path.endswith("/gateway-json"):
            return self._send(504, json.dumps({"message": "upstream timed out"}))
        if path.endswith("/garbled"):
            return self._send(200, '{"data": {"name": "A-')
        if path.endswith("/hangup"):
            self.close_connection = True
            return self.connection.close()
        if path.endswith("/slow"):
            time.sleep(1.5)
            return self._send(200, json.dumps({"data": {"name": "late"}}))
        if path == "/api/method/frappe.desk.form.load.getdoctype":
            return self._send(200, json.dumps({"docs": DOCTYPE, "user_settings": "{}"}))
        if path == "/api/resource/Version":
            return self._send(200, json.dumps({"data": VERSIONS}))
        return self._send(
            200, json.dumps({"data": {"name": "A-1", "modified": "2026-12-27 08:42:35.685536"}})
        )

    def _send(self, status, text, kind="application/json"):
        raw = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_DELETE = _answer


# Rows shaped like the ones a live ERPNext 16.64.1 returned from its Version doctype:
# changed is [field, old, new], row_changed is [table, index, row name, changes], added is [table, row].
VERSIONS = [
    {
        "name": "v1",
        "owner": "consultant@example.com",
        "creation": "2026-12-27 08:42:33.100000",
        "data": json.dumps(
            {"added": [], "changed": [["item_name", "A", "B"]], "removed": [], "row_changed": []}
        ),
    },
    {
        "name": "v2",
        "owner": "agent@example.com",
        "creation": "2026-12-27 08:42:35.698316",
        "data": json.dumps(
            {
                "added": [["taxes", {"idx": 1}]],
                "changed": [["docstatus", 0, 1], ["remark", "", "x"]],
                "removed": [],
                "row_changed": [["accounts", 0, "abc", [["debit", 1, 2]]]],
            }
        ),
    },
]


# The parts of a doctype definition the adapter reads. ERPNext sends the child tables' definitions too.
DOCTYPE = [
    {
        "name": "Journal Entry",
        "track_changes": 1,
        "fields": [
            {"fieldname": "user_remark", "unique": 0},
            {"fieldname": "write_key", "unique": 1},
        ],
    },
    {"name": "Journal Entry Account", "fields": [{"fieldname": "reference_name", "unique": 1}]},
]


@pytest.fixture(scope="module")
def erp():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ERPNext(f"http://127.0.0.1:{server.server_port}", "key", "secret", "agent@example.com", timeout=0.6)
    server.shutdown()


def test_an_answer_from_erpnext_is_a_refusal_with_its_reason(erp):
    with pytest.raises(Refused) as e:
        erp.update("Item", "refused", {"item_name": "x"}, if_modified="t0")
    assert (e.value.status, e.value.kind) == (417, "TimestampMismatchError")
    assert e.value.message == "Error: A-1 (Item) has been modified after you have opened it."


@pytest.mark.parametrize("name", ["gateway", "gateway-json", "garbled", "hangup", "slow"])
def test_anything_else_is_no_answer(erp, name):
    """A gateway's error page, a cut-off body, a dropped connection, a timeout: none says what the ERP did."""
    with pytest.raises(NoAnswer):
        erp.update("Item", name, {"item_name": "x"}, if_modified="t0")


def test_nothing_listening_is_no_answer():
    with pytest.raises(NoAnswer):
        ERPNext("http://127.0.0.1:9", "k", "s", "u", timeout=0.5).get("Item", "A-1")


def test_a_missing_record_reads_as_none(erp):
    assert erp.get("Item", "missing") is None


def test_writes_carry_the_condition_and_the_login(erp):
    Stub.seen.clear()
    erp.update("Sales Invoice", "ACC/SINV 1", {"remarks": "x"}, if_modified="2026-12-27 08:00:00.000001")
    erp.set_docstatus("Journal Entry", "JE-1", 1, if_modified="t1")
    erp.delete("Item", "A-1")
    update, submit, delete = Stub.seen
    assert update["path"] == "/api/resource/Sales%20Invoice/ACC%2FSINV%201"  # names are escaped whole
    assert update["body"] == {"remarks": "x", "modified": "2026-12-27 08:00:00.000001"}
    assert submit["body"] == {"docstatus": 1, "modified": "t1"} and submit["method"] == "PUT"
    assert delete["method"] == "DELETE" and delete["body"] is None
    assert {s["auth"] for s in Stub.seen} == {"token key:secret"}


def test_history_rows_are_read_into_who_and_what(erp):
    history = erp.versions("Item", "A-1", since="2026-12-27 08:42:32.865662")
    assert [(h["owner"], h["fields"], h["docstatus"]) for h in history] == [
        ("consultant@example.com", ["item_name"], None),
        ("agent@example.com", ["accounts", "remark", "taxes"], [0, 1]),
    ]


def test_unique_fields_and_history_come_from_the_doctype_itself_asked_for_once(erp):
    Stub.seen.clear()
    assert erp.unique("Journal Entry", "write_key")
    assert not erp.unique("Journal Entry", "user_remark")
    assert not erp.unique("Journal Entry", "reference_name")  # a child table's field
    assert not erp.unique("Journal Entry", "no_such_field")
    assert erp.keeps_history("Journal Entry")
    assert [s["path"] for s in Stub.seen] == [
        "/api/method/frappe.desk.form.load.getdoctype?doctype=Journal+Entry"
    ]
