"""The commands that only read or mark the log. "run" and "resume" need an ERP: see trials/."""

from __future__ import annotations

import pytest
from conftest import item
from fake_erp import LOST

from reconciler.cli import main
from reconciler.log import InUse, WriteLog

PLAN = [
    {"key": "part", "op": "create", "doctype": "Item", "values": item(), "key_field": "item_code"},
    {"key": "rename", "op": "update", "doctype": "Item", "name": "A-1", "values": {"item_name": "Gadget"}},
    {"key": "drop", "op": "delete", "doctype": "Item", "name": "A-1"},
]


def stopped_run(world, bench):
    world.faults = [None, LOST]
    b = bench(PLAN)
    b.run()
    b.log.close()
    return b


def test_status_lists_every_write(world, bench, capsys):
    b = stopped_run(world, bench)
    assert main(["status", "--log", b.path]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"run {b.run_id} on fake as agent@example.com")
    assert "applied" in lines[1] and "A-1 was created by this login" in lines[1]
    assert "not_applied" in lines[2] and "as it was before the write" in lines[2]
    assert "not started" in lines[3]


def test_show_gives_the_requests_and_the_evidence(world, bench, capsys):
    b = stopped_run(world, bench)
    assert main(["show", "rename", "--log", b.path]) == 0
    out = capsys.readouterr().out
    assert "write rename: update Item A-1" in out
    assert "request 1 at" in out and "no_answer (the request was lost)" in out
    assert 'before the write: {"item_name": "Widget"}' in out
    assert "label: not_applied" in out and '"modified_by": "agent@example.com"' in out


def test_decide_marks_a_stopped_write_and_refuses_any_other(world, bench, capsys):
    b = stopped_run(world, bench)
    assert main(["decide", "rename", "again", "--log", b.path, "--note", "checked the item by hand"]) == 0
    assert main(["decide", "part", "done", "--log", b.path]) == 1  # it was applied; nothing to decide
    assert main(["decide", "nope", "done", "--log", b.path]) == 1
    err = capsys.readouterr().err
    assert "not waiting for a decision" in err and "no write with key 'nope'" in err
    assert main(["status", "--log", b.path]) == 0
    assert "not_applied (again)" in capsys.readouterr().out


def test_running_without_the_erp_settings_is_an_error(tmp_path, capsys, monkeypatch):
    for name in ("ERP_URL", "ERP_API_KEY", "ERP_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert main(["run", "plan.json", "--log", str(tmp_path / "x.db")]) == 1
    assert "set ERP_URL, ERP_API_KEY, ERP_API_SECRET" in capsys.readouterr().err


def test_a_log_that_is_not_there_is_an_error_and_is_not_created(tmp_path, capsys):
    missing = tmp_path / "typo.db"
    for command in (["status"], ["resume"], ["show", "part"], ["decide", "part", "done"]):
        assert main([*command, "--log", str(missing)]) == 1
    assert "there is no log at" in capsys.readouterr().err and not missing.exists()


def test_one_process_at_a_time_runs_a_log(tmp_path):
    first, second = WriteLog(str(tmp_path / "w.db")), WriteLog(str(tmp_path / "w.db"))
    first.lock()
    with pytest.raises(InUse):
        second.lock()
    first.close()
    second.lock()  # free again once the first holder is gone
    second.close()


def test_a_second_run_on_the_same_log_is_refused_before_anything_is_sent(world, bench, capsys, monkeypatch):
    b = stopped_run(world, bench)
    for name in ("ERP_URL", "ERP_API_KEY", "ERP_API_SECRET"):
        monkeypatch.setenv(name, "unused")
    holder = WriteLog(b.path)
    holder.lock()
    assert main(["resume", "--log", b.path]) == 1
    assert "another process is running" in capsys.readouterr().err
    holder.close()
