"""Q-51: subscription create payment_behavior=default_incomplete for a customer with no card."""

from tools_dev.scenarios._probe_common import monthly_price, plain_customer

SCENARIO = "q51_default_incomplete_no_card"
DESCRIPTION = (
    "Q-51: a cardless customer; subscription create with default_incomplete, with the "
    "default payment_behavior, and with error_if_incomplete."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "q51")
    cus = plain_customer(r, "q51")
    r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "payment_behavior": "default_incomplete",
            "expand": ["latest_invoice.payments"],
        },
    )
    r.step("POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]})
    r.step(
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], "payment_behavior": "error_if_incomplete"},
    )
