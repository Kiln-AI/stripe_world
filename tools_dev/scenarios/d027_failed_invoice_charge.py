"""D-027: a subscription's first invoice declined (QUIRKS Q-65, D-023 82bc42a; Q-57)."""

from tools_dev.scenarios._probe_common import email, monthly_price

SCENARIO = "d027_failed_invoice_charge"
DESCRIPTION = (
    "Q-65/Q-57: a customer whose default card attaches but declines every charge "
    "(tok_chargeCustomerFail); a subscription create that declines (allow_incomplete); the "
    "failed charge (amount_captured), the incomplete subscription's invoice, the customer."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "d27fail")
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_chargeCustomerFail"}},
        binds_as="pm",
    )
    cus = r.step(
        "POST",
        "/v1/customers",
        {"email": email("d27fail"), "name": "Probe d27fail"},
        binds_as="customer",
    )
    r.step("POST", "/v1/payment_methods/{pm}/attach", {"customer": cus}, path_refs={"pm": pm})
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {"invoice_settings": {"default_payment_method": pm}},
        path_refs={"customer": cus},
    )
    r.step(
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], "expand": ["latest_invoice"]},
        binds_as="sub",
    )
    r.step("GET", "/v1/charges", {"customer": cus})
    r.step("GET", "/v1/customers/{customer}", path_refs={"customer": cus})
