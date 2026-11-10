"""Q-17/Q-54: `subscription` on invoice item create and on invoice create."""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price

SCENARIO = "q54_invoice_subscription_param"
DESCRIPTION = (
    "Q-17 / Q-54: an active subscription; an invoice item with subscription=<sub>; an "
    "invoice create with subscription=<sub>; read the invoice."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "q54")
    cus, _ = carded_customer(r, "q54")
    sub = r.step(
        "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}, binds_as="sub"
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "subscription": sub,
            "amount": 700,
            "currency": "usd",
            "description": "extra seat",
        },
    )
    inv = r.step(
        "POST",
        "/v1/invoices",
        {"customer": cus, "subscription": sub, "auto_advance": False},
        binds_as="invoice",
    )
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
