"""What the reconciler needs from an ERP, and the two ways a call can fail."""

from __future__ import annotations

from typing import Protocol


class Refused(Exception):
    """The ERP answered and said no. On its side the request is over."""

    def __init__(self, status: int, kind: str, message: str = ""):
        super().__init__(f"{status} {kind}: {message}".strip(": "))
        self.status, self.kind, self.message = status, kind, message


class NoAnswer(Exception):
    """No usable answer came back. The request may have run, may not have, or may still arrive."""


class Erp(Protocol):
    user: str  # the login the writes are made as

    def get(self, doctype: str, name: str) -> dict | None:
        """The whole record, or None when it does not exist."""

    def find(
        self, doctype: str, filters: list, fields: list[str], order_by: str = "", limit: int = 50
    ) -> list[dict]:
        """Records matching ``[field, operator, value]`` filters."""

    def insert(self, doctype: str, doc: dict) -> dict: ...

    def update(self, doctype: str, name: str, values: dict, if_modified: str) -> dict:
        """Set fields, but only if the record's ``modified`` is still ``if_modified``."""

    def set_docstatus(self, doctype: str, name: str, docstatus: int, if_modified: str) -> dict:
        """Submit (1) or cancel (2), under the same condition."""

    def delete(self, doctype: str, name: str) -> None: ...

    def versions(self, doctype: str, name: str, since: str) -> list[dict]:
        """The record's change history after ``since``, oldest first.

        Each entry: ``{"owner", "creation", "fields": [...], "docstatus": [old, new] or None}``.
        """

    def deletions(self, doctype: str, name: str) -> list[dict]:
        """Who deleted a record of this name, and when: ``[{"owner", "creation"}]``."""

    def unique(self, doctype: str, field: str) -> bool:
        """Does the ERP itself refuse a second record with the same value in this field?"""

    def keeps_history(self, doctype: str) -> bool:
        """Does the ERP record every change to records of this type, with who made it?"""

    def effects(self, doc: dict) -> list[str]:
        """What is wrong among the things that must follow from this record's state.

        A submitted voucher must have its ledger rows; a draft or cancelled one must have none.
        An empty list means nothing is known to be wrong.
        """
