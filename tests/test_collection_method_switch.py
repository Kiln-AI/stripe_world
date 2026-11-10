"""Switching a subscription's `collection_method` on update, both ways.

A send_invoice subscription carries payment terms (`days_until_due`); a charge_automatically
one carries none (spec3 `subscription.days_until_due`: "This value will be `null` for
subscriptions where `collection_method=charge_automatically`"). The switch to
charge_automatically used to keep the terms, hit the row's CHECK and answer INTERNAL, for
example on big_co's past_due Halvorsen subscription. Invoices already issued keep their own
collection settings.
"""

import pytest
import seahaven
from fixtures_src.accounts import OSTRANDER

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError

HALVORSEN_SUB = "sub_1uRw8mndXq8NvK2eTJTzWHKN"
HALVORSEN_OPEN = "in_1waG5wndXq8NvK2er16WuPO9"


def _blank_sub(instance: seahaven.Instance, **params: object) -> dict:
    cus = api_write(instance, "POST", "/v1/customers", {"email": "cm@example.test"})["id"]
    pm = api_write(
        instance, "POST", "/v1/payment_methods", {"type": "card", "card": {"token": "tok_visa"}}
    )["id"]
    api_write(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    api_write(
        instance,
        "POST",
        f"/v1/customers/{cus}",
        {"invoice_settings": {"default_payment_method": pm}},
    )
    prod = api_write(instance, "POST", "/v1/products", {"name": "switch"})["id"]
    price = api_write(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "unit_amount": 2000,
            "currency": "usd",
            "recurring": {"interval": "month"},
        },
    )["id"]
    return api_write(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price}], **params},
    )


@pytest.mark.seahaven(fixture="big_co")
def test_a_past_due_send_invoice_subscription_switches_to_charge_automatically(
    instance: seahaven.Instance,
) -> None:
    before = api_read(
        instance, f"/v1/invoices/{HALVORSEN_OPEN}", stripe_context=OSTRANDER.id, livemode=False
    )
    body = api_write(
        instance,
        "POST",
        f"/v1/subscriptions/{HALVORSEN_SUB}",
        {"collection_method": "charge_automatically"},
        stripe_context=OSTRANDER.id,
        livemode=False,
    )
    assert body["collection_method"] == "charge_automatically"
    assert body["days_until_due"] is None
    assert body["status"] == "past_due"
    after = api_read(
        instance, f"/v1/invoices/{HALVORSEN_OPEN}", stripe_context=OSTRANDER.id, livemode=False
    )
    assert after["status"] == "open"
    assert after["collection_method"] == "send_invoice"
    assert after["due_date"] == before["due_date"]


@pytest.mark.seahaven(fixture="big_co")
def test_the_switch_with_a_default_payment_method_applies(instance: seahaven.Instance) -> None:
    pm = instance.inspect().rows(
        "SELECT id FROM payment_methods WHERE customer ="
        " (SELECT customer FROM subscriptions WHERE id = ?)",
        HALVORSEN_SUB,
    )[0]["id"]
    body = api_write(
        instance,
        "POST",
        f"/v1/subscriptions/{HALVORSEN_SUB}",
        {"collection_method": "charge_automatically", "default_payment_method": pm},
        stripe_context=OSTRANDER.id,
        livemode=False,
    )
    assert body["collection_method"] == "charge_automatically"
    assert body["default_payment_method"] == pm


@pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")
def test_an_active_send_invoice_subscription_switches_back_and_forth(
    instance: seahaven.Instance,
) -> None:
    sub = _blank_sub(instance, collection_method="send_invoice", days_until_due=30)
    body = api_write(
        instance,
        "POST",
        f"/v1/subscriptions/{sub['id']}",
        {"collection_method": "charge_automatically"},
    )
    assert (body["collection_method"], body["days_until_due"]) == ("charge_automatically", None)
    body = api_write(
        instance,
        "POST",
        f"/v1/subscriptions/{sub['id']}",
        {"collection_method": "send_invoice", "days_until_due": 14},
    )
    assert (body["collection_method"], body["days_until_due"]) == ("send_invoice", 14)


@pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")
def test_the_switch_to_send_invoice_needs_terms(instance: seahaven.Instance) -> None:
    sub = _blank_sub(instance)
    with pytest.raises(StripeToolError, match="you must specify 'days_until_due'"):
        api_write(
            instance,
            "POST",
            f"/v1/subscriptions/{sub['id']}",
            {"collection_method": "send_invoice"},
        )
    assert api_read(instance, f"/v1/subscriptions/{sub['id']}")["collection_method"] == (
        "charge_automatically"
    )
