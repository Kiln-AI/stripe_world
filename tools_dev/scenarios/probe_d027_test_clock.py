"""D-027 evidence that needs time to pass: a sandbox test clock advanced 35 days.

A probe recording (no replay obligation: this world cuts `test_clock`, and advancing a clock is
absent on the real MCP), checked field by field by `tests/test_d027_clock_evidence.py`:

- Q-57 (F5) `customer.delinquent` after an automatic renewal payment fails, and Q-65's
  `amount_captured` on that failed charge;
- Q-58 (F6) a send_invoice subscription whose invoice passes its due date;
- Q-63 a schedule's second phase that carries `default_tax_rates`.
"""

import time

from tools_dev.scenarios._probe_common import email, monthly_price, ref

SCENARIO = "probe_d027_test_clock"
DESCRIPTION = (
    "A test clock; customer A renews on a card that then declines; customer B has a "
    "send_invoice subscription due in 1 day; customer C has a 2-phase schedule whose second "
    "phase adds a 10% rate. The clock advances 35 days; every object is read back."
)
CLEANUP = {"test_helpers.test_clock": "/v1/test_helpers/test_clocks"}

_DAY = 86_400


def _carded(r, tag, clock, token="tok_visa"):
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": token}},
        binds_as=f"{tag}_pm",
    )
    cus = r.step(
        "POST",
        "/v1/customers",
        {"email": email(tag), "name": f"Probe {tag}", "test_clock": clock},
        binds_as=f"{tag}_customer",
    )
    r.step("POST", "/v1/payment_methods/{pm}/attach", {"customer": cus}, path_refs={"pm": pm})
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {"invoice_settings": {"default_payment_method": pm}},
        path_refs={"customer": cus},
    )
    return cus


def record(r):
    now = int(time.time())
    clock = r.step(
        "POST",
        "/v1/test_helpers/test_clocks",
        {"frozen_time": now, "name": "d027"},
        binds_as="clock",
    )
    rate = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "D27 Phase", "percentage": 10, "inclusive": False},
        binds_as="rate",
    )
    price = monthly_price(r, "d27clk")
    # A: renews on a card that declines.
    a = _carded(r, "d27clk_a", clock)
    sub_a = r.step(
        "POST", "/v1/subscriptions", {"customer": a, "items": [{"price": price}]}, binds_as="sub_a"
    )
    fail = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_chargeCustomerFail"}},
        binds_as="fail_pm",
    )
    r.step("POST", "/v1/payment_methods/{pm}/attach", {"customer": a}, path_refs={"pm": fail})
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {"invoice_settings": {"default_payment_method": fail}},
        path_refs={"customer": a},
    )
    # B: send_invoice, due one day after its invoice.
    b = r.step(
        "POST",
        "/v1/customers",
        {"email": email("d27clk_b"), "name": "Probe d27clk_b", "test_clock": clock},
        binds_as="d27clk_b_customer",
    )
    sub_b = r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": b,
            "items": [{"price": price}],
            "collection_method": "send_invoice",
            "days_until_due": 1,
        },
        binds_as="sub_b",
    )
    # C: a schedule whose second phase adds the rate.
    c = _carded(r, "d27clk_c", clock)
    sched = r.step(
        "POST",
        "/v1/subscription_schedules",
        {
            "customer": c,
            "start_date": "now",
            "end_behavior": "release",
            "phases": [
                {
                    "items": [{"price": price}],
                    "duration": {"interval": "month", "interval_count": 1},
                },
                {
                    "items": [{"price": price}],
                    "default_tax_rates": [rate],
                    "duration": {"interval": "month", "interval_count": 1},
                },
            ],
        },
        binds_as="sched",
    )
    r.step(
        "POST",
        "/v1/test_helpers/test_clocks/{clock}/advance",
        {"frozen_time": now + 35 * _DAY},
        path_refs={"clock": clock},
    )
    for _ in range(60):
        r.step("GET", "/v1/test_helpers/test_clocks/{clock}", path_refs={"clock": clock})
        if r.captured[-1].body.get("status") == "ready":
            break
        time.sleep(5)
    r.step("GET", "/v1/customers/{customer}", path_refs={"customer": a})
    r.step(
        "GET",
        "/v1/subscriptions/{subscription}",
        {"expand": ["latest_invoice"]},
        path_refs={"subscription": sub_a},
    )
    r.step("GET", "/v1/charges", {"customer": a})
    r.step("GET", "/v1/customers/{customer}", path_refs={"customer": b})
    r.step(
        "GET",
        "/v1/subscriptions/{subscription}",
        {"expand": ["latest_invoice"]},
        path_refs={"subscription": sub_b},
    )
    r.step("GET", "/v1/invoices", {"customer": b})
    r.step("GET", "/v1/subscription_schedules/{schedule}", path_refs={"schedule": sched})
    r.step(
        "GET",
        "/v1/subscriptions/{subscription}",
        {"expand": ["latest_invoice"]},
        path_refs={"subscription": ref(sched, "subscription")},
    )
    r.step("GET", "/v1/invoices", {"customer": c})
