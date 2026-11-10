"""Q-104: editing an invoice item's amount on a draft invoice moves the invoice's lines and total,
before and after finalize."""

from tools_dev.scenarios._probe_common import plain_customer

SCENARIO = "q104_draft_item_amount_edit"
DESCRIPTION = (
    "Q-104: draft invoice item amount 1000 -> 2500; invoice total before/after the edit and "
    "after finalize."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "q104")
    inv = r.step(
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "collection_method": "send_invoice",
            "days_until_due": 30,
            "auto_advance": False,
        },
        binds_as="inv",
    )
    ii = r.step(
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "invoice": inv,
            "amount": 1000,
            "currency": "usd",
            "description": "Probe item",
        },
        binds_as="ii",
    )
    r.step("GET", "/v1/invoices/{inv}", path_refs={"inv": inv})
    r.step("POST", "/v1/invoiceitems/{ii}", {"amount": 2500}, path_refs={"ii": ii})
    r.step("GET", "/v1/invoices/{inv}", path_refs={"inv": inv})
    r.step("POST", "/v1/invoices/{inv}/finalize", {"auto_advance": False}, path_refs={"inv": inv})
    r.step("GET", "/v1/invoices/{inv}", path_refs={"inv": inv})
