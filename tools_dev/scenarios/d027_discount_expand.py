"""D-027: discount expansion on a subscription and its invoice (QUIRKS Q-60, D-023 82bc42a)."""

from tools_dev.scenarios._probe_common import SUFFIX, carded_customer, monthly_price, ref

SCENARIO = "d027_discount_expand"
DESCRIPTION = (
    "Q-60: a subscription with a forever percent coupon, created with expand[]=discounts "
    "and discounts.source.coupon; its first invoice read with discounts, "
    "total_discount_amounts.discount and lines.data.discount_amounts.discount expanded."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    coupon_id = f"D27DISC{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": coupon_id, "percent_off": 20, "duration": "forever"})
    price = monthly_price(r, "d27disc")
    cus, _ = carded_customer(r, "d27disc")
    sub = r.step(
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "discounts": [{"coupon": coupon_id}],
            "expand": ["discounts", "discounts.source.coupon"],
        },
        binds_as="sub",
    )
    r.step(
        "GET",
        "/v1/invoices/{invoice}",
        {
            "expand": [
                "discounts",
                "total_discount_amounts.discount",
                "lines.data.discount_amounts.discount",
            ]
        },
        path_refs={"invoice": ref(sub, "latest_invoice")},
    )
