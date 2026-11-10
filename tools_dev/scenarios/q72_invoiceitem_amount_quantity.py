"""Q-72: invoice item with both amount and quantity (plus the unit_amount forms)."""

from tools_dev.scenarios._probe_common import carded_customer

SCENARIO = "q72_invoiceitem_amount_quantity"
DESCRIPTION = (
    "Q-72 / Q-17j: invoice items with amount=1000+quantity=3, "
    "unit_amount_decimal=1000+quantity=3, and bare unit_amount=1000+quantity=2; then the "
    "invoice."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus, _ = carded_customer(r, "q72")
    inv = r.step(
        "POST", "/v1/invoices", {"customer": cus, "auto_advance": False}, binds_as="invoice"
    )
    base = {"customer": cus, "invoice": inv, "currency": "usd"}
    r.step("POST", "/v1/invoiceitems", {**base, "amount": 1000, "quantity": 3})
    r.step("POST", "/v1/invoiceitems", {**base, "unit_amount_decimal": "1000", "quantity": 3})
    r.step("POST", "/v1/invoiceitems", {**base, "unit_amount": 1000, "quantity": 2})
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
