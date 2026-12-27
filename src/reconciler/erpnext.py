"""ERPNext (Frappe) over its REST API. Standard library only.

What this adapter relies on, each checked against a running ERPNext 16 in ``trials/probes.py``:

* A ``PUT`` that carries the ``modified`` value it read is refused with 417 if the record has
  changed since. That is ERPNext's own edit-conflict check, reached through the API.
* ``PUT`` with ``docstatus`` 1 or 2 submits or cancels, under the same check.
* A field marked unique is enforced by the database, so a second create with the same value fails.
  The doctype's own definition, which any login that can open its form may read, says which are.
* The ``Version`` doctype records who changed which fields and when, for every doctype whose
  definition has ``track_changes`` on. ``Deleted Document`` does the same for deletes.
"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request

from reconciler.erp import NoAnswer, Refused

# Keys that mark a response body as written by Frappe itself. An error without them came from
# something in front of it (nginx, a load balancer), which cannot say what the ERP did.
_FROM_FRAPPE = ("exc_type", "exception", "exc", "_server_messages", "_error_message")


class ERPNext:
    def __init__(self, url: str, api_key: str, api_secret: str, user: str, *, timeout: float = 30.0):
        self.url = url.rstrip("/")
        self.user = user
        self.timeout = timeout
        self._auth = f"token {api_key}:{api_secret}"
        self._meta: dict[str, dict] = {}

    @classmethod
    def connect(cls, url: str, api_key: str, api_secret: str, *, timeout: float = 30.0) -> ERPNext:
        """Ask the ERP which login the key belongs to, and check it can read the change history."""
        erp = cls(url, api_key, api_secret, "", timeout=timeout)
        erp.user = erp._call("GET", "/api/method/frappe.auth.get_logged_user")["message"]
        for doctype in ("Version", "Deleted Document"):
            try:
                erp.find(doctype, [], ["name"], limit=1)
            except Refused as e:
                raise Refused(
                    e.status, e.kind, f"{erp.user} cannot read {doctype}; the labels depend on it"
                ) from e
        return erp

    # Reads

    def get(self, doctype: str, name: str) -> dict | None:
        try:
            return self._call("GET", _path(doctype, name))["data"]
        except Refused as e:
            if e.status == 404:
                return None
            raise

    def find(
        self, doctype: str, filters: list, fields: list[str], order_by: str = "", limit: int = 50
    ) -> list[dict]:
        query = {"fields": json.dumps(fields), "filters": json.dumps(filters), "limit_page_length": limit}
        if order_by:
            query["order_by"] = order_by
        return self._call("GET", _path(doctype), query=query)["data"]

    def versions(self, doctype: str, name: str, since: str) -> list[dict]:
        rows = self.find(
            "Version",
            [["ref_doctype", "=", doctype], ["docname", "=", name], ["creation", ">", since]],
            ["name", "owner", "creation", "data"],
            order_by="creation asc",
            limit=200,
        )
        out = []
        for r in rows:
            data = json.loads(r["data"]) if r.get("data") else {}
            changed = data.get("changed") or []
            fields = [c[0] for c in changed if c[0] != "docstatus"]
            # Child table edits are listed by table field.
            fields += [c[0] for c in (data.get("row_changed") or [])]
            fields += [c[0] for c in (data.get("added") or []) + (data.get("removed") or [])]
            status = next(([int(c[1]), int(c[2])] for c in changed if c[0] == "docstatus"), None)
            out.append(
                {
                    "version": r["name"],
                    "owner": r["owner"],
                    "creation": r["creation"],
                    "fields": sorted(set(fields)),
                    "docstatus": status,
                }
            )
        return out

    def deletions(self, doctype: str, name: str) -> list[dict]:
        return self.find(
            "Deleted Document",
            [["deleted_doctype", "=", doctype], ["deleted_name", "=", name]],
            ["owner", "creation"],
            order_by="creation asc",
        )

    def unique(self, doctype: str, field: str) -> bool:
        return field in self._definition(doctype)["unique"]

    def keeps_history(self, doctype: str) -> bool:
        return self._definition(doctype)["history"]

    def _definition(self, doctype: str) -> dict:
        """What the doctype's own definition says: its unique fields, and whether changes are tracked."""
        if doctype not in self._meta:
            answer = self._call(
                "GET", "/api/method/frappe.desk.form.load.getdoctype", query={"doctype": doctype}
            )
            meta = next((d for d in answer.get("docs") or [] if d.get("name") == doctype), {})
            self._meta[doctype] = {
                "unique": {f["fieldname"] for f in meta.get("fields") or [] if f.get("unique")},
                "history": bool(meta.get("track_changes")),
            }
        return self._meta[doctype]

    def effects(self, doc: dict) -> list[str]:
        """A submitted Journal Entry must have balanced ledger rows. A draft or cancelled one must have none live."""
        if doc.get("doctype") != "Journal Entry":
            return []
        rows = self.find(
            "GL Entry",
            [
                ["voucher_type", "=", "Journal Entry"],
                ["voucher_no", "=", doc["name"]],
                ["is_cancelled", "=", 0],
            ],
            ["debit", "credit"],
            limit=500,
        )
        debit = sum(r["debit"] or 0 for r in rows)
        credit = sum(r["credit"] or 0 for r in rows)
        state = doc.get("docstatus")
        if state != 1:
            if not rows:
                return []
            return [
                f"{len(rows)} ledger rows are still live"
                if state == 2
                else f"a draft has {len(rows)} ledger rows"
            ]
        if not rows:
            return ["the ledger has no rows for it"]
        if abs(debit - credit) > 0.005 or abs(debit - (doc.get("total_debit") or 0)) > 0.005:
            return [f"the ledger rows do not add up (debit {debit}, credit {credit})"]
        return []

    # Writes

    def insert(self, doctype: str, doc: dict) -> dict:
        return self._call("POST", _path(doctype), body=doc)["data"]

    def update(self, doctype: str, name: str, values: dict, if_modified: str) -> dict:
        return self._call("PUT", _path(doctype, name), body={**values, "modified": if_modified})["data"]

    def set_docstatus(self, doctype: str, name: str, docstatus: int, if_modified: str) -> dict:
        body = {"docstatus": docstatus, "modified": if_modified}
        return self._call("PUT", _path(doctype, name), body=body)["data"]

    def delete(self, doctype: str, name: str) -> None:
        self._call("DELETE", _path(doctype, name))

    # Transport

    def _call(self, method: str, path: str, *, query: dict | None = None, body: dict | None = None) -> dict:
        url = self.url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": self._auth, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as e:
            raise _error(e.code, e.read()) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise NoAnswer(f"{type(e).__name__}: {getattr(e, 'reason', e)}") from None
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise NoAnswer("the answer could not be read") from None
        if not isinstance(parsed, dict):
            raise NoAnswer("the answer was not an object")
        return parsed


def _path(doctype: str, name: str | None = None) -> str:
    path = "/api/resource/" + urllib.parse.quote(doctype, safe="")
    return path + ("/" + urllib.parse.quote(name, safe="") if name is not None else "")


def _error(status: int, raw: bytes) -> Exception:
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict) or not any(k in body for k in _FROM_FRAPPE):
        return NoAnswer(f"HTTP {status} that ERPNext did not write")
    kind = body.get("exc_type") or str(body.get("exception", "")).split(":")[0].split(".")[-1] or "Error"
    return Refused(status, kind, _message(body))


def _message(body: dict) -> str:
    """The first message ERPNext meant for a person, without markup."""
    text = ""
    try:
        messages = json.loads(body.get("_server_messages") or "[]")
        if messages:
            text = json.loads(messages[0]).get("message", "")
    except (ValueError, AttributeError, TypeError):
        text = ""
    if not text:
        text = str(body.get("exception") or body.get("_error_message") or "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:300]
