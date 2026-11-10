"""Q-69: which fields of an open (finalized, unpaid) invoice can be updated."""

from tools_dev.scenarios._probe_common import SUFFIX, carded_customer

SCENARIO = "q69_open_invoice_updates"
DESCRIPTION = (
    "Q-69: for an open send_invoice and an open charge_automatically invoice (finalized "
    "with auto_advance=false), one update per field: description, footer, metadata, "
    "default_payment_method, auto_advance, statement_descriptor, custom_fields, "
    "collection_method, days_until_due, due_date, default_tax_rates, discounts, "
    "rendering, account_tax_ids, shipping_details."
)
CLEANUP = {"customer": "/v1/customers"}
# The recording clock + 60 days, per loop pass: literals so the drift check holds.
RECORDED_DUE_DATES = {"send_invoice": 1799456585, "charge_automatically": 1799456591}


def record(r):
    txr = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "Probe ST", "percentage": 8, "inclusive": False},
        binds_as="txr",
    )
    cid = f"PROBE69{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 10, "duration": "forever"})
    cus, _ = carded_customer(r, "q69")
    mc = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_mastercard"}},
        binds_as="mc",
    )
    r.step("POST", "/v1/payment_methods/{pm}/attach", {"customer": cus}, path_refs={"pm": mc})
    for method in ("send_invoice", "charge_automatically"):
        params = {"customer": cus, "auto_advance": False, "collection_method": method}
        if method == "send_invoice":
            params["days_until_due"] = 30
        inv = r.step("POST", "/v1/invoices", params, binds_as=f"{method}_invoice")
        r.step(
            "POST",
            "/v1/invoiceitems",
            {"customer": cus, "invoice": inv, "amount": 4200, "currency": "usd"},
        )
        r.step(
            "POST",
            "/v1/invoices/{invoice}/finalize",
            {"auto_advance": False},
            path_refs={"invoice": inv},
        )
        other = "charge_automatically" if method == "send_invoice" else "send_invoice"
        trials = [
            {"description": "updated desc"},
            {"footer": "updated footer"},
            {"metadata": {"po": "PO-1"}},
            {"default_payment_method": mc},
            {"auto_advance": True},
            {"auto_advance": False},
            {"statement_descriptor": "PROBE CO"},
            {"custom_fields": [{"name": "PO", "value": "123"}]},
            {"collection_method": other},
            {"days_until_due": 45},
            {"due_date": RECORDED_DUE_DATES[method]},
            {"default_tax_rates": [txr]},
            {"discounts": [{"coupon": cid}]},
            {"rendering": {"pdf": {"page_size": "letter"}}},
            {"account_tax_ids": ""},
            {"shipping_details": {"name": "X", "address": {"line1": "1 Main", "country": "US"}}},
        ]
        for prm in trials:
            r.step("POST", "/v1/invoices/{invoice}", prm, path_refs={"invoice": inv})
        r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
