"""Q-17: invoice default_tax_rates and discounts on create and update."""

from tools_dev.scenarios._probe_common import SUFFIX, carded_customer

SCENARIO = "q17_invoice_tax_discount_params"
DESCRIPTION = (
    "Q-17: invoice create with default_tax_rates and discounts[0][coupon], a 10000 item, "
    "totals; then update clearing both, and update setting both again."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cid = f"PROBE17{SUFFIX}"
    txr = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "Probe ST", "percentage": 8, "inclusive": False},
        binds_as="txr",
    )
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 10, "duration": "forever"})
    cus, _ = carded_customer(r, "q17")
    inv = r.step(
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "default_tax_rates": [txr],
            "discounts": [{"coupon": cid}],
            "auto_advance": False,
        },
        binds_as="invoice",
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "invoice": inv, "amount": 10000, "currency": "usd"},
    )
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
    r.step(
        "POST",
        "/v1/invoices/{invoice}",
        {"default_tax_rates": "", "discounts": ""},
        path_refs={"invoice": inv},
    )
    r.step(
        "POST",
        "/v1/invoices/{invoice}",
        {"default_tax_rates": [txr], "discounts": [{"coupon": cid}]},
        path_refs={"invoice": inv},
    )
