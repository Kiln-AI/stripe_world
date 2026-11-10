"""D-027: switching a subscription's collection_method (6a0bec9, the Halvorsen crash)."""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price

SCENARIO = "d027_collection_switch"
DESCRIPTION = (
    "A send_invoice subscription (days_until_due 30) switched to charge_automatically "
    "(days_until_due clears), then back to send_invoice without days_until_due, then with it."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "d27coll")
    cus, _ = carded_customer(r, "d27coll")
    sub = r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "collection_method": "send_invoice",
            "days_until_due": 30,
        },
        binds_as="sub",
    )
    r.step(
        "POST",
        "/v1/subscriptions/{subscription}",
        {"collection_method": "charge_automatically"},
        path_refs={"subscription": sub},
    )
    r.step(
        "POST",
        "/v1/subscriptions/{subscription}",
        {"collection_method": "send_invoice"},
        path_refs={"subscription": sub},
    )
    r.step(
        "POST",
        "/v1/subscriptions/{subscription}",
        {"collection_method": "send_invoice", "days_until_due": 14},
        path_refs={"subscription": sub},
    )
