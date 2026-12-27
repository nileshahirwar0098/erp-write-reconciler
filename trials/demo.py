"""One short run on a live ERPNext, through the command line, with three things going wrong.

    python trials/demo.py site.json

The plan has four writes. The proxy drops the answer to the second, drops the third before it
reaches the ERP, and lets a second login edit the item just before the fourth arrives. Everything
printed below the commands is the tool's own output.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))

import run_trials as T  # noqa: E402
from faultproxy import FaultProxy  # noqa: E402


def main() -> int:
    site = T.Site(sys.argv[1], timeout=2.0)
    code = f"RC-DEMO-{uuid.uuid4().hex[:4].upper()}"
    plan = {
        "writes": [
            {
                "key": "part",
                "op": "create",
                "doctype": "Item",
                "values": site.item(code),
                "key_field": "item_code",
            },
            {
                "key": "voucher",
                "op": "create",
                "doctype": "Journal Entry",
                "values": site.journal(f"opening balance for {code}", 250.0),
                "key_field": "write_key",
            },
            {"key": "post", "op": "submit", "doctype": "Journal Entry", "ref": "voucher"},
            {
                "key": "rename",
                "op": "update",
                "doctype": "Item",
                "name": code,
                "values": {"item_name": "Bracket, steel"},
                "expect": {"item_name": code},
            },
        ]
    }
    folder = Path(tempfile.mkdtemp(prefix="reconciler-demo-"))
    (folder / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf-8")
    proxy = FaultProxy(site.cfg["url"])

    def consultant_edits():
        seen = site.checker.get("Item", code)["modified"]
        site.consultant.update(
            "Item", code, {"item_name": "Bracket 40 mm (name agreed with the client)"}, if_modified=seen
        )

    proxy.plan(None, "drop_answer", "drop_request", None, ("first", consultant_edits))
    env = {
        **os.environ,
        "PYTHONPATH": str(HERE.parent / "src"),
        "ERP_URL": proxy.url,
        "ERP_API_KEY": site.cfg["agent"]["api_key"],
        "ERP_API_SECRET": site.cfg["agent"]["api_secret"],
    }

    def reconciler(*args: str) -> None:
        print("$ reconciler " + " ".join(f'"{a}"' if " " in a else a for a in args), flush=True)
        done = subprocess.run(
            [sys.executable, "-m", "reconciler", *args], env=env, cwd=folder, capture_output=True, text=True
        )
        print((done.stdout + done.stderr).rstrip().replace(proxy.url, "https://erp.example"))
        print(f"[exit {done.returncode}]\n", flush=True)

    reconciler("run", "plan.json", "--log", "writes.db", "--settle", "5", "--timeout", "2")
    reconciler(
        "decide",
        "post",
        "again",
        "--log",
        "writes.db",
        "--note",
        "voucher is still a draft, checked in the desk",
    )
    reconciler("resume", "--log", "writes.db", "--settle", "5", "--timeout", "2")
    reconciler("show", "rename", "--log", "writes.db")
    reconciler("decide", "rename", "done", "--log", "writes.db", "--note", "keeping the consultant's name")
    reconciler("resume", "--log", "writes.db", "--settle", "5", "--timeout", "2")

    proxy.quiet()
    print("What the proxy did with the agent's write requests:")
    for r in proxy.record:
        did = {
            None: "passed on untouched",
            "drop_answer": "passed on, answer dropped",
            "drop_request": "dropped",
            "first": "passed on after the second user's edit",
        }[r["fault"]]
        fate = f"ERPNext answered {r['status']}" if r["forwarded"] else "never reached ERPNext"
        print(f"  {r['n']}. {r['method']:4} {r['path'][len('/api/resource/') :]:32}  {did:39} {fate}")
    proxy.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
