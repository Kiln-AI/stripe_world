"""Q-44: charging an expired test card."""

from tools_dev.scenarios._probe_common import plain_customer

SCENARIO = "q44_expired_card_decline"
DESCRIPTION = (
    "Q-44: a card made from tok_chargeDeclinedExpiredCard (its expiry as created), a "
    "PaymentIntent confirmed with it, the failed charge. (A card whose expiry has really "
    "passed cannot be made in test mode: raw card numbers are refused, D-026.)"
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "q44")
    # Made from the token first: real Stripe also takes `pm_card_chargeDeclinedExpiredCard`
    # as `payment_method` (the D-026 recording did), which this world does not.
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_chargeDeclinedExpiredCard"}},
        binds_as="pm",
    )
    r.step(
        "POST",
        "/v1/payment_intents",
        {
            "amount": 2500,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm,
            "confirm": True,
            "payment_method_types": ["card"],
        },
    )
    r.step("GET", "/v1/charges", {"customer": cus})
