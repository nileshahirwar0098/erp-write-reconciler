"""Creates: with a unique field to go by, and without one."""

from __future__ import annotations

import pytest
from conftest import AGENT, PERSON, item, journal
from fake_erp import LATE, LOST, LOST_ANSWER

from reconciler.model import APPLIED, NOT_APPLIED, PARTIAL, PENDING, REVIEW, SATISFIED
from reconciler.runner import FINISHED, PROVEN, STOPPED, WAITING

# A unique field the ERP enforces: the log's own key for a voucher, the item code for an item.
VOUCHER = [
    {"key": "open", "op": "create", "doctype": "Journal Entry", "values": journal(), "key_field": "write_key"}
]
ITEM = [{"key": "part", "op": "create", "doctype": "Item", "values": item(), "key_field": "item_code"}]
# Nothing unique to go by.
PLAIN = [{"key": "open", "op": "create", "doctype": "Journal Entry", "values": journal()}]


def vouchers(world) -> int:
    return world.count("Journal Entry")


# With a unique field


@pytest.mark.parametrize("fault", [None, LOST_ANSWER])
def test_keyed_create_is_applied(world, bench, fault):
    world.faults = [fault]
    b = bench(VOUCHER, resend=PROVEN)
    assert b.run().status == FINISHED
    row = b.row("open")
    assert row.label == APPLIED and row.result_name == "JE-00001"
    assert vouchers(world) == 1 and b.sent() == 1
    assert world.docs[("Journal Entry", "JE-00001")]["write_key"] == row.key_value


def test_keyed_create_lost_is_not_applied(world, bench):
    world.faults = [LOST]
    b = bench(VOUCHER)
    early = b.run(wait=False)
    assert early.finding.label == PENDING and early.finding.resend_ok
    late = b.run()
    assert late.status == STOPPED and late.finding.label == NOT_APPLIED and vouchers(world) == 0


def test_keyed_create_lost_is_sent_again(world, bench):
    world.faults = [LOST]
    b = bench(VOUCHER, resend=PROVEN)
    assert b.run().status == FINISHED and vouchers(world) == 1 and b.sent() == 2


def test_late_keyed_create_and_resend_make_one_record(world, bench):
    """The first request arrives after the resend. The unique field refuses it."""
    world.faults = [(LATE, 30.0)]
    b = bench(VOUCHER, resend=PROVEN)
    assert b.run().status == FINISHED
    world.clock.sleep(60)
    assert world.held == [] and vouchers(world) == 1


def test_key_stays_the_same_across_a_restart(world, bench):
    world.faults = [LOST]
    b = bench(VOUCHER, resend=PROVEN)
    key = b.row("open").key_value
    b.run(wait=False, resend="never")
    b.reopen()
    assert b.row("open").key_value == key
    assert b.run().status == FINISHED
    assert world.docs[("Journal Entry", "JE-00001")]["write_key"] == key


def test_natural_key_already_there_with_the_planned_content(world, bench, agent):
    agent.insert("Item", item())
    b = bench(ITEM)
    assert b.run().status == FINISHED
    assert b.row("part").label == SATISFIED and b.row("part").result_name == "A-1" and b.sent() == 1


def test_natural_key_already_there_with_other_content(world, bench, person):
    person.insert("Item", item(item_name="Something else"))
    result = bench(ITEM).run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "already used by A-1" in result.finding.reason and PERSON in result.finding.reason


def test_someone_else_creates_the_same_key_meanwhile(world, bench, person):
    world.faults = [LOST]
    b = bench(ITEM, resend=PROVEN)
    assert b.run(wait=False, resend="never").status == WAITING
    person.insert("Item", item())
    result = b.run()
    assert result.finding.label == REVIEW and PERSON in result.finding.reason
    assert world.count("Item") == 1 and b.sent() == 1


def test_key_field_the_doctype_does_not_have(world, bench):
    """ERPNext would drop the field and create the record without its key. Nothing is sent."""
    world.fields["Journal Entry"] = {"user_remark", "accounts"}
    b = bench(VOUCHER, resend=PROVEN)
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "has no unique field 'write_key'" in result.finding.reason
    assert vouchers(world) == 0 and b.sent() == 0


def test_key_field_that_is_not_unique(world, bench):
    """A field anyone may repeat proves nothing about a second copy. Nothing is sent."""
    plan = [{**VOUCHER[0], "key_field": "user_remark"}]
    world.faults = [LOST_ANSWER]
    b = bench(plan, resend=PROVEN)
    result = b.run()
    assert result.finding.label == REVIEW and "has no unique field 'user_remark'" in result.finding.reason
    assert vouchers(world) == 0 and b.sent() == 0


def test_erp_blanks_the_key_on_the_way_in(world, bench):
    """The field is unique, and something in the ERP emptied it: the record is there without its key."""
    world.rewrites["Journal Entry"] = {"write_key": None}
    result = bench(VOUCHER, resend=PROVEN).run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "created without the key" in result.finding.reason and vouchers(world) == 1


def test_erp_changes_a_value_on_the_way_in(world, bench):
    world.rewrites["Journal Entry"] = {"user_remark": "OPENING"}
    result = bench(VOUCHER).run()
    assert result.finding.label == REVIEW and "not what was planned" in result.finding.reason
    assert result.finding.evidence["differences"] == ["user_remark: 'OPENING', planned 'opening'"]


def test_create_submitted_in_one_request_without_ledger_rows(world, bench):
    world.skip_ledger = True
    result = bench([{**VOUCHER[0], "values": journal(docstatus=1)}]).run()
    assert result.finding.label == PARTIAL


def test_keyed_create_the_erp_refuses(world, bench):
    b = bench([{**ITEM[0], "values": {"item_code": "A-1", "item_name": "Widget"}}], resend=PROVEN)
    result = b.run()
    assert result.finding.label == NOT_APPLIED and "MandatoryError" in result.finding.reason and b.sent() == 1


# Without a unique field


@pytest.mark.parametrize("fault", [None, LOST_ANSWER])
def test_plain_create_is_applied(world, bench, fault):
    world.faults = [fault]
    b = bench(PLAIN, resend=PROVEN)
    assert b.run().status == FINISHED
    assert b.row("open").label == APPLIED and b.row("open").result_name == "JE-00001"
    assert vouchers(world) == 1 and b.sent() == 1


def test_plain_create_lost_waits_before_it_is_sent_again(world, bench):
    """Nothing in the ERP stops a second copy, so the resend waits until no request can arrive."""
    world.faults = [LOST]
    b = bench(PLAIN, resend=PROVEN)
    early = b.run(wait=False)
    assert early.status == WAITING and not early.finding.resend_ok and b.sent() == 1
    started = world.clock.now
    assert b.run().status == FINISHED
    assert world.clock.now - started >= 149 and vouchers(world) == 1 and b.sent() == 2


def test_plain_create_arriving_late_is_found_not_repeated(world, bench):
    world.faults = [(LATE, 90.0)]
    b = bench(PLAIN, resend=PROVEN)
    assert b.run().status == FINISHED
    assert vouchers(world) == 1 and b.sent() == 1


def test_plain_create_outliving_the_settle_time_is_a_duplicate(world, bench):
    """The limit of working without a unique field: a request that arrives after the settle time.

    The resend is made once the settle time has passed. The first request then arrives anyway.
    """
    world.faults = [(LATE, 400.0)]
    b = bench(PLAIN, resend=PROVEN, settle=150.0)
    assert b.run().status == FINISHED
    world.clock.sleep(500)
    assert vouchers(world) == 2


def test_two_identical_plain_creates_are_told_apart(world, bench):
    plan = [{**PLAIN[0], "key": "first"}, {**PLAIN[0], "key": "second"}]
    world.faults = [None, LOST_ANSWER]
    b = bench(plan, resend=PROVEN)
    assert b.run().status == FINISHED
    assert (b.row("first").result_name, b.row("second").result_name) == ("JE-00001", "JE-00002")
    assert vouchers(world) == 2 and b.sent() == 2


def test_two_new_records_for_one_write_are_for_a_person(world, bench):
    world.faults = [LOST_ANSWER]
    b = bench(PLAIN, resend=PROVEN)
    b.send_and_die("open")
    world.login(AGENT).insert("Journal Entry", journal())  # something else writing as the same login
    result = b.run()
    assert result.status == STOPPED and result.finding.label == REVIEW
    assert "2 new records" in result.finding.reason and b.sent() == 2


def test_records_from_before_the_plan_are_not_mistaken_for_it(world, bench, agent):
    agent.insert("Journal Entry", journal())  # same content, made earlier by the same login
    world.faults = [LOST]
    b = bench(PLAIN)
    result = b.run()
    assert result.finding.label == NOT_APPLIED and vouchers(world) == 1


def test_customer_named_by_a_field_that_is_not_unique(world, bench):
    """ERPNext renames a second Customer of the same name, so the name is no key."""
    plan = [{"key": "cust", "op": "create", "doctype": "Customer", "values": {"customer_name": "Acme"}}]
    world.faults = [LOST_ANSWER]
    b = bench(plan, resend=PROVEN)
    assert b.run().status == FINISHED
    assert world.count("Customer") == 1 and b.row("cust").result_name == "Acme"
