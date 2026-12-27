"""Prepare a fresh ERPNext site for the trials. Runs inside the ERPNext backend container:

    docker compose cp trials/setup_site.py backend:/tmp/setup_site.py
    docker compose exec -T backend bash -c "cd sites && ../env/bin/python /tmp/setup_site.py URL" > site.json

URL is where the site answers from the machine that runs the trials (default http://127.0.0.1:8080).
A second argument names the site inside the bench (default "frontend", as in frappe_docker's pwd.yml).

It makes three local logins with API keys (the agent, a consultant who edits records by hand, and
a checker that only reads), adds one unique field to Journal Entry, and prints what the trials need.
Run the setup wizard first.
"""

import json
import sys

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field

ROLES = [
    "System Manager",
    "Accounts Manager",
    "Accounts User",
    "Item Manager",
    "Stock Manager",
    "Stock User",
    "Sales Manager",
    "Sales User",
    "Sales Master Manager",
]


def login(email: str, first_name: str) -> dict:
    if not frappe.db.exists("User", email):
        frappe.get_doc(
            {"doctype": "User", "email": email, "first_name": first_name, "send_welcome_email": 0}
        ).insert(ignore_permissions=True)
    user = frappe.get_doc("User", email)
    user.add_roles(*ROLES)
    secret = frappe.generate_hash(length=24)
    user.api_key = user.api_key or frappe.generate_hash(length=15)
    user.api_secret = secret
    user.save(ignore_permissions=True)
    return {"user": email, "api_key": user.api_key, "api_secret": secret}


def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
    frappe.init(site=sys.argv[2] if len(sys.argv) > 2 else "frontend", sites_path=".")
    frappe.connect()
    frappe.set_user("Administrator")
    company = frappe.get_all("Company", pluck="name")[0]
    out = {
        "url": url.rstrip("/"),
        "versions": {app: frappe.get_attr(f"{app}.__version__") for app in ("frappe", "erpnext")},
        "company": company,
        "agent": login("agent@example.com", "Agent"),
        "consultant": login("consultant@example.com", "Consultant"),
        "checker": login("checker@example.com", "Checker"),
    }
    # The one change to the ERP's own setup: a unique field that carries the write's key.
    if not frappe.db.exists("Custom Field", {"dt": "Journal Entry", "fieldname": "write_key"}):
        create_custom_field(
            "Journal Entry",
            {
                "fieldname": "write_key",
                "label": "Write Key",
                "fieldtype": "Data",
                "unique": 1,
                "no_copy": 1,
                "read_only": 1,
                "hidden": 1,
            },
        )
    leaves = frappe.get_all(
        "Account",
        filters={"company": company, "is_group": 0},
        fields=["name", "account_type", "root_type"],
        order_by="name",
    )
    cash = [a.name for a in leaves if a.account_type == "Cash"]
    equity = [a.name for a in leaves if a.root_type == "Equity"]
    out["accounts"] = {"debit": cash[0], "credit": equity[0]}
    out["defaults"] = {
        "cust_master_name": frappe.defaults.get_global_default("cust_master_name"),
        "item_naming_by": frappe.db.get_default("item_naming_by"),
        "item_group": frappe.get_all("Item Group", filters={"is_group": 0}, pluck="name", limit=1)[0],
        "customer_group": frappe.get_all("Customer Group", filters={"is_group": 0}, pluck="name", limit=1)[0],
        "territory": frappe.get_all("Territory", filters={"is_group": 0}, pluck="name", limit=1)[0],
    }
    frappe.db.commit()
    sys.stdout.write(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
