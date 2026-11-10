"""D-027: dispute file-evidence fields (QUIRKS Q-73, D-025 60d2a15)."""

from tools_dev.scenarios._probe_common import plain_customer, ref

SCENARIO = "d027_dispute_file_evidence"
DESCRIPTION = (
    "Q-73: a disputed charge; evidence[receipt] naming a file id that does not exist; "
    "evidence[receipt]=''; uncategorized_file likewise (submit=false throughout)."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "d27file")
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_createDispute"}},
        binds_as="pm",
    )
    pi = r.step(
        "POST",
        "/v1/payment_intents",
        {
            "amount": 4000,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm,
            "confirm": True,
            "payment_method_types": ["card"],
        },
        binds_as="pi",
    )
    r.step("GET", "/v1/disputes", {"payment_intent": pi}, binds_as="disputes")
    d = ref("disputes", "data[0].id")
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {"evidence": {"receipt": "file_doesnotexist000000"}, "submit": False},
        path_refs={"dispute": d},
    )
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {"evidence": {"uncategorized_file": "file_doesnotexist000000"}, "submit": False},
        path_refs={"dispute": d},
    )
    r.step(
        "POST",
        "/v1/disputes/{dispute}",
        {"evidence": {"receipt": ""}, "submit": False},
        path_refs={"dispute": d},
    )
