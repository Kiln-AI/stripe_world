"""Q-21: dispute evidence update with submit=false stages without submitting?"""

from tools_dev.scenarios._probe_common import plain_customer, ref

SCENARIO = "q21_dispute_evidence_submit_false"
DESCRIPTION = (
    "Q-21: a tok_createDispute card charged, then evidence with submit=false, a re-read, an"
    " update with submit omitted (default), and a submit=false edit after submission."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "q21")
    # The PaymentMethod is made from the dispute token first: real Stripe also takes the
    # `pm_card_createDispute` shortcut as `payment_method`, which this world does not.
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_createDispute"}},
        binds_as="dispute_pm",
    )
    pi = r.step(
        "POST",
        "/v1/payment_intents",
        {
            "amount": 5000,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm,
            "confirm": True,
            "payment_method_types": ["card"],
        },
        binds_as="pi",
    )
    r.step("GET", "/v1/disputes", {"payment_intent": pi}, binds_as="dispute_list")
    d = ref("dispute_list", "data[0].id")
    r.step("GET", "/v1/disputes/{dispute}", path_refs={"dispute": d})
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {
            "evidence": {
                "uncategorized_text": "Staged note, not submitted",
                "customer_name": "Probe Person",
            },
            "submit": False,
        },
        path_refs={"dispute": d},
    )
    r.step("GET", "/v1/disputes/{dispute}", path_refs={"dispute": d})
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {"evidence": {"product_description": "Probe widget"}},
        path_refs={"dispute": d},
    )
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {"evidence": {"uncategorized_text": "late edit"}, "submit": False},
        path_refs={"dispute": d},
    )
