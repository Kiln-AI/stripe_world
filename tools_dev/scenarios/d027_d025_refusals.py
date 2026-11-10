"""D-027: the D-025 refusals whose wording was UNVERIFIED (d025-cheap-fixes.md)."""

from tools_dev.scenarios._probe_common import SUFFIX, carded_customer, monthly_price, plain_customer

SCENARIO = "d027_d025_refusals"
DESCRIPTION = (
    "Q-17a automatic_tax[enabled]=true on subscription create; Q-18 an inactive promotion "
    "code on a subscription; Q-54/Q-17j an invoice item naming another customer's "
    "subscription; Q-17j a recurring price as pricing[price]."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "d27ref")
    cus, _ = carded_customer(r, "d27ref")
    r.step(
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], "automatic_tax": {"enabled": True}},
    )
    coupon_id = f"D27REF{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": coupon_id, "percent_off": 10, "duration": "once"})
    promo = r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": coupon_id}, "code": f"OFF{SUFFIX}"},
        binds_as="promo",
    )
    r.step(
        "POST",
        "/v1/promotion_codes/{promo}",
        {"active": False},
        path_refs={"promo": promo},
    )
    r.step(
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], "discounts": [{"promotion_code": promo}]},
    )
    sub = r.step(
        "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}, binds_as="sub"
    )
    other = plain_customer(r, "d27ref_other")
    r.step(
        "POST",
        "/v1/invoiceitems",
        {"customer": other, "subscription": sub, "amount": 500, "currency": "usd"},
    )
    r.step("POST", "/v1/invoiceitems", {"customer": cus, "pricing": {"price": price}})
