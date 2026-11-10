"""Q-64: GET /v1/balance_transactions?payout= and the payout's own transaction."""

from tools_dev.scenarios._probe_common import plain_customer

SCENARIO = "q64_payout_filter"
DESCRIPTION = (
    "Q-64 (inconclusive): a card charge, the balance, a manual payout attempt "
    "and the payout list. The sandbox has no external bank account (none can be added by "
    "API on one's own account), so the payout is refused and no automatic payout exists "
    "to filter on."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "q64")
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_visa"}},
        binds_as="pm",
    )
    r.step(
        "POST",
        "/v1/payment_intents",
        {
            "amount": 10000,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm,
            "confirm": True,
            "payment_method_types": ["card"],
        },
    )
    r.step("GET", "/v1/balance")
    r.step("POST", "/v1/payouts", {"amount": 1000, "currency": "usd"})
    r.step("GET", "/v1/payouts", {"limit": 10})
