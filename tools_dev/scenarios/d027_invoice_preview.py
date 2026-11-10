"""D-027: invoice preview (QUIRKS Q-08, D-025 a63c45f)."""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price, plain_customer, ref

SCENARIO = "d027_invoice_preview"
DESCRIPTION = (
    "Q-08: POST /v1/invoices/create_preview for a subscription's next renewal; for a "
    "quantity change with always_invoice; for a would-be subscription of a customer; and for a "
    "customer with nothing upcoming (the refusal)."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "d27prev", amount=2500)
    cus, _ = carded_customer(r, "d27prev")
    sub = r.step(
        "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}, binds_as="sub"
    )
    r.step("POST", "/v1/invoices/create_preview", {"subscription": sub})
    r.step(
        "POST",
        "/v1/invoices/create_preview",
        {
            "subscription": sub,
            "subscription_details": {
                "items": [{"id": ref(sub, "items.data[0].id"), "quantity": 2}],
                "proration_behavior": "always_invoice",
            },
        },
    )
    other = plain_customer(r, "d27prev_new")
    r.step(
        "POST",
        "/v1/invoices/create_preview",
        {"customer": other, "subscription_details": {"items": [{"price": price}]}},
    )
    r.step("POST", "/v1/invoices/create_preview", {"customer": other})
