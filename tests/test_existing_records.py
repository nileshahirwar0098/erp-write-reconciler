"""Updates, submits, cancels and deletes: what the label is after each way a write can go wrong."""

from __future__ import annotations

import pytest
from conftest import AGENT, PERSON, item, journal
from fake_erp import ACCEPTED_ONLY, LATE, LOST, LOST_ANSWER, QUEUED

from reconciler.model import APPLIED, NOT_APPLIED, PARTIAL, PENDING, REVIEW, SATISFIED
from reconciler.runner import FINISHED, PROVEN, STOPPED, WAITING

RENAME = [
    {"key": "rename", "op": "update", "doctype": "Item", "name": "A-1", "values": {"item_name": "Gadget"}}
]


@pytest.fixture
def an_item(agent):
    agent.insert("Item", item())


def name_of(world):
    return world.docs[("Item", "A-1")]["item_name"]


def agent_changes(world, doctype="Item", name="A-1"):
    return [h for h in world.history if h["name"] == name and h["doctype"] == doctype and h["owner"] == AGENT]


# Updates


def test_update_that_goes_through_is_applied(world, bench, an_item):
    b = bench(RENAME)
    assert b.run().status == FINISHED
    row = b.row("rename")
    assert row.label == APPLIED and "history" in row.reason
    assert name_of(world) == "Gadget" and b.sent() == 2  # the item, then the update


def test_lost_request_is_pending_then_not_applied(world, bench, an_item):
    world.faults = [LOST]
    b = bench(RENAME)
    early = b.run(wait=False)
    assert early.status == WAITING and early.finding.label == PENDING
    assert early.finding.resend_ok  # the ERP would refuse a second copy, so a resend need not wait
    late = b.run()  # waits out the settle window in virtual time
    assert late.status == STOPPED and late.finding.label == NOT_APPLIED and late.finding.resend_ok
    assert name_of(world) == "Widget" and b.sent() == 2


def test_lost_answer_is_applied_and_nothing_is_sent_twice(world, bench, an_item):
    world.faults = [LOST_ANSWER]
    b = bench(RENAME, resend=PROVEN)
    assert b.run().status == FINISHED
    assert b.row("rename").label == APPLIED
    assert len(agent_changes(world)) == 1 and b.sent() == 2


def test_lost_request_is_sent_again_under_proven(world, bench, an_item):
    world.faults = [LOST]
    b = bench(RENAME, resend=PROVEN)
    assert b.run().status == FINISHED
    assert name_of(world) == "Gadget" and len(agent_changes(world)) == 1
    assert [a.outcome for a in b.log.attempts(b.row("rename"))] == ["no_answer", "ok"]


def test_late_request_and_resend_apply_once(world, bench, an_item):
    """The first request arrives 30 seconds late, after the resend. The ERP refuses it."""
    world.faults = [(LATE, 30.0)]
    b = bench(RENAME, resend=PROVEN)
    assert b.run().status == FINISHED
    world.clock.sleep(60)
    assert world.held == [] and len(agent_changes(world)) == 1 and name_of(world) == "Gadget"


def test_late_request_is_found_without_a_resend(world, bench, an_item):
    world.faults = [(LATE, 30.0)]
    b = bench(RENAME)
    assert b.run().status == FINISHED  # waited, and found it had arrived
    assert b.row("rename").label == APPLIED and b.sent() == 2


def test_someone_edits_before_the_write_lands(world, bench, person, an_item):
    """The record changes between the read and the write. The ERP refuses the write."""
    b = bench(RENAME)
    seen = world.docs[("Item", "A-1")]["modified"]
    world.before_write = lambda: person.update("Item", "A-1", {"item_name": "Sprocket"}, if_modified=seen)
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert PERSON in result.finding.reason
    assert name_of(world) == "Sprocket"  # the person's change is intact


def test_someone_edits_after_a_lost_request(world, bench, person, an_item):
    world.faults = [LOST]
    b = bench(RENAME, resend=PROVEN)
    seen = world.docs[("Item", "A-1")]["modified"]
    assert b.run(wait=False, resend="never").status == WAITING
    person.update("Item", "A-1", {"description": "checked by hand"}, if_modified=seen)
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert name_of(world) == "Widget" and b.sent() == 2  # not sent again over the person's change


def test_someone_sets_the_same_value_after_a_lost_request(world, bench, person, an_item):
    """The record ends up holding the planned value, and this write did not put it there."""
    world.faults = [LOST]
    b = bench(RENAME, resend=PROVEN)
    b.send_and_die("rename")
    person.update("Item", "A-1", {"item_name": "Gadget"}, if_modified=world.docs[("Item", "A-1")]["modified"])
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert PERSON in result.finding.reason and agent_changes(world) == [] and b.sent() == 2


def test_someone_edits_after_the_write_landed(world, bench, person, an_item):
    world.faults = [LOST_ANSWER]
    b = bench(RENAME)
    b.send_and_die("rename")
    person.update(
        "Item", "A-1", {"item_name": "Sprocket"}, if_modified=world.docs[("Item", "A-1")]["modified"]
    )
    assert b.run().status == FINISHED
    row = b.row("rename")
    assert row.label == APPLIED and "changed it again afterwards" in row.reason and PERSON in row.reason


def test_an_earlier_change_by_this_login_is_not_taken_for_this_write(world, bench, person, an_item):
    """Two renames in a row. The second is lost and a person edits the item: the first rename proves nothing."""
    plan = [
        {"key": "first", "op": "update", "doctype": "Item", "name": "A-1", "values": {"item_name": "Gadget"}},
        {"key": "second", "op": "update", "doctype": "Item", "name": "A-1", "values": {"item_name": "Gizmo"}},
    ]
    world.faults = [None, LOST]
    b = bench(plan)
    assert b.run(wait=False).status == WAITING  # the first went through, the second is in doubt
    person.update(
        "Item", "A-1", {"item_name": "Sprocket"}, if_modified=world.docs[("Item", "A-1")]["modified"]
    )
    result = b.run()
    assert (result.status, result.key, result.finding.label) == (STOPPED, "second", REVIEW)
    assert PERSON in result.finding.reason and AGENT not in result.finding.reason


def test_update_without_change_history(world, bench, an_item):
    world.keeps_history = False
    world.faults = [LOST_ANSWER]
    b = bench(RENAME)
    assert b.run().status == FINISHED
    assert "no change history" in b.row("rename").reason


def test_update_checks_what_the_approver_saw(world, bench, an_item):
    b = bench([{**RENAME[0], "expect": {"item_name": "Sprocket"}}])
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "approved against 'Sprocket'" in result.finding.reason and b.sent() == 1


def test_update_already_in_place_sends_nothing(world, bench, an_item):
    b = bench([{**RENAME[0], "values": {"item_name": "Widget"}}])
    assert b.run().status == FINISHED
    assert b.row("rename").label == SATISFIED and b.sent() == 1


def test_update_of_a_missing_record(world, bench):
    result = bench(RENAME).run()
    assert (
        result.status == STOPPED
        and result.finding.label == REVIEW
        and "does not exist" in result.finding.reason
    )


def test_update_the_erp_refuses(world, bench, an_item):
    b = bench([{**RENAME[0], "values": {"item_group": ""}}], resend=PROVEN)
    result = b.run()
    assert result.status == STOPPED and result.finding.label == NOT_APPLIED
    assert "the ERP refused it: MandatoryError" in result.finding.reason
    assert b.sent() == 2  # never sent again


def test_record_deleted_after_a_lost_request(world, bench, person, an_item):
    world.faults = [LOST]
    b = bench(RENAME)
    assert b.run(wait=False).status == WAITING
    person.delete("Item", "A-1")
    result = b.run()
    assert result.finding.label == REVIEW and "no longer exists" in result.finding.reason
    assert result.finding.evidence["deletions"][0]["owner"] == PERSON


def test_erp_down_for_the_read_back(world, bench, an_item):
    world.faults = [LOST_ANSWER]
    b = bench(RENAME)
    world.before_write = lambda: setattr(world, "down", 3)
    waiting = b.run(wait=False)
    assert waiting.status == WAITING and "did not answer" in waiting.finding.reason
    assert b.run().status == FINISHED and b.row("rename").label == APPLIED and b.sent() == 2


# Submit and cancel

SUBMIT = [{"key": "post", "op": "submit", "doctype": "Journal Entry", "name": "JE-00001"}]
CANCEL = [{"key": "undo", "op": "cancel", "doctype": "Journal Entry", "name": "JE-00001"}]


@pytest.fixture
def a_draft(agent):
    return agent.insert("Journal Entry", journal())


def status_of(world):
    return world.docs[("Journal Entry", "JE-00001")]["docstatus"]


@pytest.mark.parametrize("fault", [None, LOST_ANSWER])
def test_submit_is_applied(world, bench, a_draft, fault):
    world.faults = [fault]
    b = bench(SUBMIT, resend=PROVEN)
    assert b.run().status == FINISHED
    assert b.row("post").label == APPLIED and status_of(world) == 1
    assert len(agent_changes(world, "Journal Entry", "JE-00001")) == 1 and b.sent() == 2


def test_submit_lost_is_not_applied(world, bench, a_draft):
    world.faults = [LOST]
    result = bench(SUBMIT).run()
    assert result.finding.label == NOT_APPLIED and status_of(world) == 0


def test_submit_without_ledger_rows_is_partial(world, bench, a_draft):
    world.skip_ledger = True
    result = bench(SUBMIT).run()
    assert result.status == STOPPED and result.finding.label == PARTIAL
    assert "the ledger has no rows" in result.finding.reason


def test_someone_else_submits_after_a_lost_request(world, bench, person, a_draft):
    world.faults = [LOST]
    b = bench(SUBMIT, resend=PROVEN)
    assert b.run(wait=False, resend="never").status == WAITING
    person.set_docstatus("Journal Entry", "JE-00001", 1, if_modified=a_draft["modified"])
    result = b.run()
    assert result.finding.label == REVIEW and PERSON in result.finding.reason and b.sent() == 2


def test_submit_applied_then_cancelled_by_someone(world, bench, person, a_draft):
    world.faults = [LOST_ANSWER]
    b = bench(SUBMIT)
    b.send_and_die("post")
    person.set_docstatus(
        "Journal Entry", "JE-00001", 2, if_modified=world.docs[("Journal Entry", "JE-00001")]["modified"]
    )
    assert b.run().status == FINISHED
    row = b.row("post")
    assert row.label == APPLIED and "then changed the record, now cancelled" in row.reason


def test_submit_of_a_submitted_record_sends_nothing(world, bench, agent, a_draft):
    agent.set_docstatus("Journal Entry", "JE-00001", 1, if_modified=a_draft["modified"])
    b = bench(SUBMIT)
    assert b.run().status == FINISHED and b.row("post").label == SATISFIED and b.sent() == 2


def test_cancel(world, bench, agent, a_draft):
    agent.set_docstatus("Journal Entry", "JE-00001", 1, if_modified=a_draft["modified"])
    world.faults = [LOST_ANSWER]
    b = bench(CANCEL, resend=PROVEN)
    assert b.run().status == FINISHED
    assert b.row("undo").label == APPLIED and status_of(world) == 2 and b.sent() == 3
    assert ("Journal Entry", "JE-00001") not in world.ledger


def test_cancel_of_a_draft_is_for_a_person(world, bench, a_draft):
    result = bench(CANCEL).run()
    assert result.finding.label == REVIEW and "a draft" in result.finding.reason


def test_accepted_and_done_later(world, bench, a_draft):
    """The ERP says yes at once and does the work in the background."""
    world.faults = [QUEUED]
    b = bench(SUBMIT, resend=PROVEN)
    early = b.run(wait=False)
    assert early.status == WAITING and "accepted the write" in early.finding.reason
    assert not early.finding.resend_ok
    world.deliver()
    assert b.run().status == FINISHED and b.row("post").label == APPLIED and b.sent() == 2


def test_accepted_and_never_done(world, bench, a_draft):
    world.faults = [ACCEPTED_ONLY]
    result = bench(SUBMIT, resend=PROVEN).run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "never changed" in result.finding.reason


# Deletes

DELETE = [{"key": "drop", "op": "delete", "doctype": "Item", "name": "A-1"}]


@pytest.mark.parametrize("fault", [None, LOST_ANSWER])
def test_delete_is_applied(world, bench, an_item, fault):
    world.faults = [fault]
    b = bench(DELETE, resend=PROVEN)
    assert b.run().status == FINISHED
    assert b.row("drop").label == APPLIED and "deleted by this login" in b.row("drop").reason
    assert ("Item", "A-1") not in world.docs and b.sent() == 2


def test_delete_lost_then_sent_again(world, bench, an_item):
    world.faults = [LOST]
    b = bench(DELETE, resend=PROVEN)
    assert b.run().status == FINISHED and ("Item", "A-1") not in world.docs and b.sent() == 3


def test_someone_else_deletes_after_a_lost_request(world, bench, person, an_item):
    world.faults = [LOST]
    b = bench(DELETE)
    assert b.run(wait=False).status == WAITING
    person.delete("Item", "A-1")
    result = b.run()
    assert result.finding.label == REVIEW and f"deleted by {PERSON}" in result.finding.reason


def test_delete_of_a_changed_record_is_for_a_person(world, bench, person, an_item):
    world.faults = [LOST]
    b = bench(DELETE, resend=PROVEN)
    assert b.run(wait=False, resend="never").status == WAITING
    person.update(
        "Item", "A-1", {"item_name": "Keep me"}, if_modified=world.docs[("Item", "A-1")]["modified"]
    )
    result = b.run()
    assert result.finding.label == REVIEW and ("Item", "A-1") in world.docs


def test_delete_of_a_missing_record_sends_nothing(world, bench):
    b = bench(DELETE)
    assert b.run().status == FINISHED and b.row("drop").label == SATISFIED and b.sent() == 0
