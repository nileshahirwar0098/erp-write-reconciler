# erp-write-reconciler

An agent sends a write to an ERP and gets no answer: a timeout, a dropped connection, a 502 from a gateway. Nobody knows whether the write was applied. Sending it again can post a voucher twice. Leaving it can leave a setup half done.

This tool works out which it was from the ERP's own records and says so, with the evidence.

It was written against one line on [Lab0's approval gate page](https://lab0.ai/erp-ai-agent-read-only-to-write-approval-gate-policy), read on 27 December 2026:

> In Lab0, any write whose outcome is unknown stops and hands the journal entry to a consultant for manual reconciliation.

Stopping is the safe rule. It leaves the consultant two questions to answer by hand: did the write land, and may it be sent again? This repository answers both for ERPNext, which the same page names among the platforms where Lab0 verifies writes by reading them back. I built it from Lab0's public pages only. I have not seen Lab0's code, and I cannot tell from outside which of the cases below it already settles.

## Results

Everything below ran against ERPNext 16.64.1 (Frappe 16.68.0) in Docker. A proxy between the tool and the ERP breaks write requests on purpose: it drops the request, drops the answer, answers 502 after the ERP applied the write, answers late, or delivers the request late. The truth each label is checked against comes from the proxy's record and from reads by a second login the tool never uses.

| Trial | Result |
|---|---|
| 480 single writes: 8 kinds of write, 6 ways for the request to go (one clean, 5 broken), 10 times each. Resend off. | 480 of 480 labels right. No write was sent more than once. |
| 110 scripted cases, 11 kinds, 10 times each: a second user edits, creates, submits or deletes around a lost request or a lost answer; the record changed since approval; ERPNext refuses the write; the key field is not unique. | 110 of 110 right. |
| 150 plans of 4 to 8 writes (810 writes), with 384 of 946 write requests broken. Resend on. | 150 of 150 plans finished with every write applied exactly once. |
| 40 plans of 12 or more writes (588 writes). The tool's own process was killed 96 times, 34 of them in the middle of a request, and resumed. 124 write requests broken as well. Resend on. | 40 of 40 plans finished with every write applied exactly once. |
| 10 plans of 14 or more writes (156 writes). ERPNext's backend container was killed in the middle of each run and started again; 5 write requests got no answer. Resend on. | 10 of 10 plans finished with every write applied exactly once. |
| For comparison, the same failures against a client that sends again when it gets no answer: 120 creates, and 20 updates made while a second user edits the record. | 80 of 120 creates left a duplicate record. 20 of 20 updates overwrote the second user's edit. |
| 23 facts about ERPNext that the tool relies on (`trials/probes.py`). | 23 of 23 hold. |

The 408 unit tests pass, and so do 5,000 random plans with lost requests, lost answers, late deliveries and crashes against a stand-in ERP.

The trials use a 1.5 second caller timeout and a 6 second settle time so that they finish in minutes. The defaults are 30 and 150 seconds. Raw results are in [trials/results](trials/results).

## What it does

A plan is a list of writes: create, update, submit, cancel, delete. For each one the tool

1. reads the record and keeps what it saw, or for a create checks that its key is free;
2. writes the request to a local log (SQLite) before the request leaves;
3. sends it, where the ERP allows, in a form the ERP will refuse if it arrives twice or late: an update, submit or cancel carries the `modified` value that was read, and a create can carry a key in a field the ERP keeps unique;
4. reads the ERP back, whatever the answer was, and gives the write one label.

| Label | Meaning |
|---|---|
| `applied` | The write is in the ERP, made by this login. |
| `not_applied` | It is not there, and no request for it can still arrive. |
| `partial` | The record changed, and something that must follow from it is missing, such as ledger rows for a submitted voucher. |
| `review` | The ERP's records do not settle it, or another user changed the record. A person decides. |
| `satisfied` | The planned state was already there. Nothing was sent. |

By default the tool never sends a write a second time (`--resend never`), which is Lab0's own rule. It stops at the first write that is not `applied` and waits for a person to record `done` or `again`. With `--resend proven` it sends a write again by itself only when a second copy cannot land: the read-back shows the write missing, and either the ERP would refuse a second copy (stale `modified`, duplicate key) or enough time has passed that the first request can no longer arrive.

## One run

`trials/demo.py` runs a four-write plan through the command line against the live site. The proxy drops the answer to the second write, drops the third before it reaches the ERP, and lets a second user rename the item just before the fourth arrives. This is the tool's output:

```text
$ reconciler run plan.json --log writes.db --settle 5 --timeout 2
run d4fc5c15d8a1 on https://erp.example as agent@example.com
  1  part     create Item                             applied      RC-DEMO-45AF was created by this login at 2026-12-27 09:55:06.251940
  2  voucher  create Journal Entry                    applied      ACC-JV-2026-02016 was created by this login at 2026-12-27 09:55:06.473037
  3  post     submit Journal Entry ACC-JV-2026-02016  not_applied  the record is as it was before the write
  4  rename   update Item RC-DEMO-45AF                not started

stopped at post: not_applied. the record is as it was before the write
see: reconciler show post --log writes.db
[exit 2]

$ reconciler decide post again --log writes.db --note "voucher is still a draft, checked in the desk"
post: again
[exit 0]

$ reconciler resume --log writes.db --settle 5 --timeout 2
run d4fc5c15d8a1 on https://erp.example as agent@example.com
  1  part     create Item                             applied  RC-DEMO-45AF was created by this login at 2026-12-27 09:55:06.251940
  2  voucher  create Journal Entry                    applied  ACC-JV-2026-02016 was created by this login at 2026-12-27 09:55:06.473037
  3  post     submit Journal Entry ACC-JV-2026-02016  applied  the record is submitted, by this login at 2026-12-27 09:55:12.231348
  4  rename   update Item RC-DEMO-45AF                review   the record was changed after it was read, by consultant@example.com at 2026-12-27 09:55:12.503442

stopped at rename: review. the record was changed after it was read, by consultant@example.com at 2026-12-27 09:55:12.503442
see: reconciler show rename --log writes.db
[exit 2]

$ reconciler show rename --log writes.db
write rename: update Item RC-DEMO-45AF
values: {"item_name": "Bracket, steel"}
request 1 at 2026-12-27 14:55:12 UTC: refused (TimestampMismatchError: Error: RC-DEMO-45AF (Item) has been modified after you have opened it. Please refresh to get the latest document.)
label: review
reason: the record was changed after it was read, by consultant@example.com at 2026-12-27 09:55:12.503442
before the write: {"item_name": "RC-DEMO-45AF"}
evidence:
{
  ...
  "history": [
    {
      "version": "115dgd60at",
      "owner": "consultant@example.com",
      "creation": "2026-12-27 09:55:12.503442",
      "fields": [
        "item_name"
      ],
      "docstatus": null
    }
  ],
  "differences": [
    "item_name: 'Bracket 40 mm (name agreed with the client)', planned 'Bracket, steel'"
  ]
}
[exit 0]

$ reconciler decide rename done --log writes.db --note "keeping the consultant's name"
rename: done
[exit 0]

$ reconciler resume --log writes.db --settle 5 --timeout 2
run d4fc5c15d8a1 on https://erp.example as agent@example.com
  1  part     create Item                             applied        RC-DEMO-45AF was created by this login at 2026-12-27 09:55:06.251940
  2  voucher  create Journal Entry                    applied        ACC-JV-2026-02016 was created by this login at 2026-12-27 09:55:06.473037
  3  post     submit Journal Entry ACC-JV-2026-02016  applied        the record is submitted, by this login at 2026-12-27 09:55:12.231348
  4  rename   update Item RC-DEMO-45AF                review (done)  the record was changed after it was read, by consultant@example.com at 2026-12-27 09:55:12.503442

finished: every write is accounted for
[exit 0]
```

What the proxy did with the five write requests, from its own record:

```text
  1. POST Item                              passed on untouched                     ERPNext answered 200
  2. POST Journal Entry                     passed on, answer dropped               ERPNext answered 200
  3. PUT  Journal Entry/ACC-JV-2026-02016   dropped                                 never reached ERPNext
  4. PUT  Journal Entry/ACC-JV-2026-02016   passed on untouched                     ERPNext answered 200
  5. PUT  Item/RC-DEMO-45AF                 passed on after the second user's edit  ERPNext answered 417
```

Request 2 got no answer and its write is `applied`: the voucher was found by its key. Request 3 got no answer and its write is `not_applied`: the voucher was still a draft once the request could no longer arrive. Request 5 was refused, and the label says who changed the record.

Times in the ERP's records are in the site's time zone. The log's own times are UTC.

## Cases

| Case | What the tool does | Tried on |
|---|---|---|
| The request never reached the ERP | `not_applied`, once no request can still arrive | live ERPNext |
| The ERP applied the write and the answer was lost, or a gateway answered 502 | `applied`, from the read-back | live ERPNext |
| The request arrives after the caller gave up | Stays `pending` while it can still arrive, then `applied` | live ERPNext |
| The request is lost, then another user sets the very values that were planned | `review`. The record matches the plan, and its history names the other user | live ERPNext |
| The write lands, then another user changes the field again | `applied`. The record no longer matches the plan, and its history shows both changes | live ERPNext |
| Another user edits the record between the read and the write | ERPNext refuses the write (417). `review`, and the edit is intact | live ERPNext |
| The agent's own previous write changed the same field, then a request is lost and another user edits | `review`. Only changes entered after the before-image count | live ERPNext |
| A create gets no answer on a record type ERPNext does not keep unique (Journal Entry, Customer) | Found by its key, or by login and content. No trial ended with a second copy | live ERPNext |
| The plan names a key field that is not unique in the ERP | Nothing is sent | live ERPNext |
| The tool's process is killed between sending a request and recording the answer | Same as a timeout. `resume` reads back and carries on | live ERPNext |
| The ERP's backend is killed in the middle of a run | Waits. Sends nothing while it cannot read | live ERPNext |
| A late create arrives after a later write deleted the record that would have blocked it | The next write does not start while a create or delete may still arrive | stand-in ERP |
| A submit is accepted and its ledger rows are missing | `partial` | stand-in ERP |

## How a label is decided

The answer to a request is a hint. Every label comes from reading the ERP afterwards, including after a 200.

### Update, submit, cancel

1. The record still has the `modified` value from before the write: the write is not there.
2. The record changed, and its change history (ERPNext's `Version` rows) shows this login making this change after the before-image was taken: the write is there.
3. Anything else changed it: `review`, with the history attached.

Matching values prove nothing on their own. Another user may have typed the same values, so rule 2 asks the history who made the change.

### Create

With a key: the plan names a field the ERP keeps unique (`key_field`). If the plan's values already fill it, as with an item code, that value is the key. If not, the tool puts its own id for the write there. Before sending anything it asks the ERP's definition of the record type whether the field is unique, and refuses to use one that is not. After the send, one lookup by key settles it.

Without a key: the tool notes which records this login had already created, and afterwards looks for a new record by this login whose content matches the plan. Nothing in the ERP stops a second copy here, so a resend waits until the first request can no longer arrive.

### Delete

The record is gone and `Deleted Document` names this login: `applied`. Gone, and it names someone else: `review`.

### "Not there" takes time to become final

A request that timed out may still be on its way. `not_applied` becomes final `--settle` seconds after the last unanswered request (150 by default; nginx and gunicorn in frappe_docker's stock setup time out at 120). Until then the write is `pending`.

A late update, submit or cancel is refused by the ERP once the record has moved on. A late create or delete can still do damage: the create can land after a later write deleted the record that would have blocked it, and the delete can remove a record that a later write created under the same name. So the run does not start the next write while a create or delete sent earlier may still arrive.

### Crashes

The log entry for a request is on disk before the request leaves (SQLite, WAL, `synchronous=FULL`). A process killed in the middle of a request leaves what a timeout leaves: a request that may or may not have arrived. `resume` reads the ERP back and carries on. One process runs a log at a time: a second `run` or `resume` on the same log is refused while the first is alive.

## What ERPNext 16 does

`trials/probes.py` checks 23 facts the tool relies on against the live site. All 23 hold on 16.64.1. The ones that matter to anyone writing to ERPNext from an agent:

- `PUT /api/resource/<doctype>/<name>` that carries the `modified` value it read is refused with 417 `TimestampMismatchError` once the record has changed. Without `modified` the same request overwrites the other user's change and reports success. Of two such updates sent together, exactly one was applied in 20 of 20 rounds.
- A second Customer with the same name is not refused. ERPNext names it `<name> - 1`. The same Journal Entry sent twice makes two vouchers. A field marked unique does stop a second create (417 `UniqueValidationError`), and two creates with one key sent together made one voucher in 20 of 20 rounds.
- A field the record type does not have is dropped from a create without an error. A key in such a field protects nothing, which is why the tool checks the field first.
- A submit that carries a stale `modified` is refused. A second submit with a fresh `modified` is accepted and only moves the timestamp.
- The history row for a change is stamped a few milliseconds after the record's own `modified`. So "history since the record's timestamp" includes the change that produced that timestamp. An earlier version of this tool read history that way, and could credit a lost write with the agent's own previous change to the same field. The mark is now taken from the history itself when the before-image is read.
- An HTTP error whose body ERPNext did not write, such as a 502 from nginx, says nothing about the write. The tool treats it as no answer.

## Limits

- ERPNext 16.64.1 only. Not run on ERPNext 15. The rules need three things from an ERP: a write it refuses when the record changed since the read, a field it keeps unique, and a change history that names the user. I have not tried them on SAP, Oracle, NetSuite or Dynamics.
- `--settle` is an assumption: a request that was sent has arrived or died within that many seconds. If one arrives later, a `not_applied` label is out of date. A duplicate can come of it only for a create without a key that was sent again, so give creates a key.
- A delete carries no condition in ERPNext's REST API. An edit made between the tool's last read and its delete is lost with the record.
- A create without a key is matched by login and content. Two processes that write the same content with the same login at the same time cannot be told apart. Use one log per login.
- Updates were tried on top-level fields, not on rows of child tables.
- `partial` never occurred on ERPNext, which writes a submit and its ledger rows in one database transaction. It is covered against the stand-in ERP only. So is the rule for record types that keep no change history.
- A plan runs one write at a time, in order.
- The tool trusts the order of the timestamps the ERP writes. On an ERP that runs on several servers whose clocks disagree, an applied write can come out as `review`, and a create without a key can be missed.
- From the desk, ERPNext queues the submit of a Stock Reconciliation with more than 100 rows as a background job. That path was read in ERPNext's source and not run here.

## Run it

Python 3.10 or later, no other packages. The trials ran on Python 3.12 on Windows, and the unit tests also pass on 3.10 on Linux. The login needs an API key and read access to `Version` and `Deleted Document`.

```bash
pip install .
export ERP_URL=https://erp.example ERP_API_KEY=... ERP_API_SECRET=...

reconciler run plan.json --log writes.db      # record the plan and run it
reconciler status --log writes.db             # one line per write
reconciler show KEY --log writes.db           # requests, label, reason and evidence for one write
reconciler decide KEY again --log writes.db --note "checked in the desk"
reconciler resume --log writes.db             # carry on after a stop, a kill or a restart
```

Exit status: 0 finished, 2 stopped for a person, 3 waiting, 1 error.

A plan:

```json
{
  "writes": [
    {"key": "part", "op": "create", "doctype": "Item", "key_field": "item_code",
     "values": {"item_code": "BR-40", "item_name": "BR-40", "item_group": "Consumable", "stock_uom": "Nos"}},
    {"key": "voucher", "op": "create", "doctype": "Journal Entry", "key_field": "write_key",
     "values": {"posting_date": "2026-12-27", "company": "Reconciler Trial Co", "accounts": [
       {"account": "Cash - RTC", "debit_in_account_currency": 250},
       {"account": "Capital Stock - RTC", "credit_in_account_currency": 250}]}},
    {"key": "post", "op": "submit", "doctype": "Journal Entry", "ref": "voucher"},
    {"key": "rename", "op": "update", "doctype": "Item", "name": "BR-40",
     "values": {"item_name": "Bracket, steel"}, "expect": {"item_name": "BR-40"}}
  ]
}
```

`ref` points at an earlier create in the same plan. `expect` holds the values the approver saw. If the record no longer has them, the write is not sent. `write_key` is a unique custom field on Journal Entry, the one change the trials make to ERPNext's own setup.

### Tests

```bash
pip install pytest
pytest                                              # 408 tests, about 25 seconds
SEEDS=5000 pytest tests/test_runner.py -k random    # the long random run, about 5 minutes
```

The tests run against `tests/fake_erp.py`, an in-memory ERP with virtual time that behaves the way the probes saw ERPNext behave and can lose, delay and reorder requests on cue. The random test builds plans, loses requests and answers, delivers some late, kills the runner at random points, and checks that the ERP ends up as if every write had gone through once. It found one of the rules above, the hold before the next write, by producing a plan that broke without it.

### Trials on your own ERPNext

Use a site you can throw away. The trials create, submit, cancel and delete records.

```bash
# 1. ERPNext from frappe_docker's pwd.yml, with the setup wizard done
# 2. Three logins and the unique field; prints the site file
docker compose cp trials/setup_site.py backend:/tmp/setup_site.py
docker compose exec -T backend bash -c "cd sites && ../env/bin/python /tmp/setup_site.py http://127.0.0.1:8080" > site.json

python trials/probes.py site.json
python trials/run_trials.py site.json --part labels
python trials/run_trials.py site.json --part people
python trials/run_trials.py site.json --part once
python trials/run_trials.py site.json --part naive
python trials/crash_fuzz.py site.json
python trials/crash_fuzz.py site.json --restart-backend path/to/the/compose/folder
python trials/demo.py site.json
python trials/summary.py                            # the results table above
```

## Layout

| Path | What is in it |
|---|---|
| `src/reconciler/decide.py` | The rules: what to read before a write, and how to label it afterwards. They take a connector, a planned write and the requests already sent, and do not touch the log's storage |
| `src/reconciler/runner.py` | Order, waiting, resending, and the hold before the next write |
| `src/reconciler/log.py` | The write log |
| `src/reconciler/erpnext.py` | ERPNext over its REST API |
| `src/reconciler/erp.py` | The eleven calls a connector for another ERP has to provide |
| `tests/` | Unit tests and the stand-in ERP |
| `trials/` | The fault proxy, the trials against a live site, and their results |

## How this was made

Built with Claude Code. The trials ran on my laptop on 27 December 2026.

## License

MIT. See [LICENSE](LICENSE).
