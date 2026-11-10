"""Shared step builders for the `qNN_*` scenarios (D-026 probes, moved in by D-027).

These scenarios were recorded against a fresh test-mode sandbox for the QUIRKS rows of the
bench register (`stripe-bench/world/QUIRKS.md`, row ids in each module's name). Coupon ids and
promotion-code text that must be unique per account carry `SUFFIX`. It is a constant because the
replay's drift check compares every declared parameter with the cassette byte for byte: to
re-record in an account that already holds these ids, change it here and re-record every
scenario that uses it.
"""

from tools_dev.scenarios._dsl import ref

__all__ = ["DOMAIN", "SUFFIX", "carded_customer", "email", "monthly_price", "plain_customer", "ref"]

SUFFIX = "D27A"
DOMAIN = "conformance.stripeapi.invalid"


def email(tag: str) -> str:
    return f"{tag}@{DOMAIN}"


def carded_customer(r, tag, **extra):
    """A customer with an attached Visa as its invoice default. Returns (customer, pm).

    Attached with the attach call, not customer create's `payment_method`: that create-time
    convenience is a declared cut here (`resources/customers.py` docstring), and these
    scenarios are about the rows they are named for."""
    pm = r.step(
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_visa"}},
        binds_as=f"{tag}_pm",
    )
    cus = r.step(
        "POST",
        "/v1/customers",
        {"email": email(tag), "name": f"Probe {tag}", **extra},
        binds_as=f"{tag}_customer",
    )
    r.step("POST", "/v1/payment_methods/{pm}/attach", {"customer": cus}, path_refs={"pm": pm})
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {"invoice_settings": {"default_payment_method": pm}},
        path_refs={"customer": cus},
    )
    return cus, pm


def plain_customer(r, tag, **extra):
    return r.step(
        "POST",
        "/v1/customers",
        {"email": email(tag), "name": f"Probe {tag}", **extra},
        binds_as=f"{tag}_customer",
    )


def monthly_price(r, tag, amount=2000):
    prod = r.step("POST", "/v1/products", {"name": f"Probe plan {tag}"}, binds_as=f"{tag}_product")
    return r.step(
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "currency": "usd",
            "unit_amount": amount,
            "recurring": {"interval": "month"},
        },
        binds_as=f"{tag}_price",
    )
