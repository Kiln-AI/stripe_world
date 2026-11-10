"""Q-18: discounts[][promotion_code] on subscription create."""

from tools_dev.scenarios._probe_common import SUFFIX, carded_customer, monthly_price

SCENARIO = "q18_sub_promotion_code"
DESCRIPTION = (
    "Q-18: subscription create with discounts[0][promotion_code]; then the code's times_redeemed."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cid = f"PROBE18{SUFFIX}"
    price = monthly_price(r, "q18")
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 20, "duration": "forever"})
    pc = r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": cid}, "code": f"SUB{SUFFIX}"},
        binds_as="promo",
    )
    cus, _ = carded_customer(r, "q18")
    r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "discounts": [{"promotion_code": pc}],
            "expand": ["discounts", "latest_invoice"],
        },
    )
    r.step("GET", "/v1/promotion_codes/{promo}", path_refs={"promo": pc})
