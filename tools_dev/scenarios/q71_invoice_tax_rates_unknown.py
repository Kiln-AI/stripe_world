"""Q-71: `tax_rates` (not a real invoice param) on invoice create and update."""

from tools_dev.scenarios._probe_common import carded_customer

SCENARIO = "q71_invoice_tax_rates_unknown"
DESCRIPTION = "Q-71: invoice create with tax_rates[0]; invoice update with tax_rates[0]."
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    txr = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "Probe ST", "percentage": 8, "inclusive": False},
        binds_as="txr",
    )
    cus, _ = carded_customer(r, "q71")
    r.step("POST", "/v1/invoices", {"customer": cus, "tax_rates": [txr], "auto_advance": False})
    inv = r.step(
        "POST", "/v1/invoices", {"customer": cus, "auto_advance": False}, binds_as="invoice"
    )
    r.step("POST", "/v1/invoices/{invoice}", {"tax_rates": [txr]}, path_refs={"invoice": inv})
