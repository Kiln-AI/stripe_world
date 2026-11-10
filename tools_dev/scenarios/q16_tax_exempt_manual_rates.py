"""Q-16: does customer.tax_exempt change manual tax-rate taxation?"""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price, plain_customer

SCENARIO = "q16_tax_exempt_manual_rates"
DESCRIPTION = (
    "Q-16: manual exclusive and inclusive 10% tax rates on draft invoices for customers "
    "with tax_exempt none / exempt / reverse; line-level rates and a subscription's "
    "default_tax_rates on an exempt customer."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    excl = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "Probe VAT", "percentage": 10, "inclusive": False},
        binds_as="txr_excl",
    )
    incl = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "Probe VAT incl", "percentage": 10, "inclusive": True},
        binds_as="txr_incl",
    )
    for status in ("none", "exempt", "reverse"):
        for rate, kind in ((excl, "excl"), (incl, "incl")):
            tag = f"q16_{status}_{kind}"
            cus = plain_customer(r, tag, tax_exempt=status)
            inv = r.step(
                "POST",
                "/v1/invoices",
                {
                    "customer": cus,
                    "default_tax_rates": [rate],
                    "auto_advance": False,
                    "collection_method": "send_invoice",
                    "days_until_due": 30,
                },
                binds_as=f"{tag}_invoice",
            )
            r.step(
                "POST",
                "/v1/invoiceitems",
                {
                    "customer": cus,
                    "invoice": inv,
                    "amount": 10000,
                    "currency": "usd",
                    "description": "service",
                },
            )
            r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
            if status == "exempt" and kind == "excl":
                r.step(
                    "POST",
                    "/v1/invoices/{invoice}/finalize",
                    {"auto_advance": False},
                    path_refs={"invoice": inv},
                )
    cus = plain_customer(r, "q16_exempt_line", tax_exempt="exempt")
    inv = r.step(
        "POST",
        "/v1/invoices",
        {"customer": cus, "auto_advance": False},
        binds_as="q16_line_invoice",
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "invoice": inv, "amount": 10000, "currency": "usd", "tax_rates": [excl]},
    )
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
    price = monthly_price(r, "q16")
    cus, _ = carded_customer(r, "q16_exempt_sub", tax_exempt="exempt")
    r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "default_tax_rates": [excl],
            "expand": ["latest_invoice"],
        },
    )
