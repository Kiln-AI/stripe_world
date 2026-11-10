"""D-027: an immediate proration invoice of a taxed subscription (QUIRKS Q-41)."""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price, ref

SCENARIO = "d027_proration_tax"
DESCRIPTION = (
    "Q-41: a subscription with a 10% default rate, its quantity raised 1 -> 3 with "
    "proration_behavior=always_invoice; the proration invoice read back."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    rate = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "D27 Sales", "percentage": 10, "inclusive": False},
        binds_as="rate",
    )
    price = monthly_price(r, "d27pro", amount=3000)
    cus, _ = carded_customer(r, "d27pro")
    sub = r.step(
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], "default_tax_rates": [rate]},
        binds_as="sub",
    )
    r.step(
        "POST",
        "/v1/subscriptions/{subscription}",
        {
            "items": [{"id": ref(sub, "items.data[0].id"), "quantity": 3}],
            "proration_behavior": "always_invoice",
        },
        path_refs={"subscription": sub},
        binds_as="updated",
    )
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": ref("updated", "latest_invoice")})
