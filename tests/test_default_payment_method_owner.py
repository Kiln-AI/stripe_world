"""A default payment method must belong to the customer it bills (QUIRKS Q-50).

Stripe refuses another customer's card, or an unattached one, as a customer's
`invoice_settings.default_payment_method` and as a subscription's or invoice's
`default_payment_method`, on create and on update. The customer's own card is accepted.
"""

from typing import Any

import pytest
import seahaven

from conftest import BLANK_NOW, api_write
from seahaven_stripe_world.errors import StripeToolError

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

MESSAGE = "The customer does not have a payment method with the ID {pm}."


def _customer_with_card(instance: seahaven.Instance, name: str) -> tuple[str, str]:
    cus = api_write(instance, "POST", "/v1/customers", {"name": name})["id"]
    pm = api_write(
        instance,
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"number": "4242424242424242", "exp_month": 12,
                                  "exp_year": 2030, "cvc": "123"}},
    )["id"]  # fmt: skip
    api_write(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    return cus, pm


def _price(instance: seahaven.Instance) -> str:
    product = api_write(instance, "POST", "/v1/products", {"name": "Seat"})["id"]
    return api_write(
        instance,
        "POST",
        "/v1/prices",
        {"product": product, "unit_amount": 1000, "currency": "usd",
         "recurring": {"interval": "month"}},
    )["id"]  # fmt: skip


def _refused(call: Any, pm: str, param: str) -> None:
    with pytest.raises(StripeToolError) as raised:
        call()
    error = raised.value.stripe_body["error"]
    assert raised.value.status == 400
    assert error["type"] == "invalid_request_error"
    assert error["message"].startswith(MESSAGE.format(pm=pm))
    assert error["param"] == param


def test_customer_default_must_be_its_own_card(instance: seahaven.Instance) -> None:
    jane, own = _customer_with_card(instance, "Jane Work")
    _other, foreign = _customer_with_card(instance, "Jane Personal")
    param = "invoice_settings[default_payment_method]"
    settings = {"invoice_settings": {"default_payment_method": foreign}}
    _refused(lambda: api_write(instance, "POST", f"/v1/customers/{jane}", settings), foreign, param)
    _refused(lambda: api_write(instance, "POST", "/v1/customers", settings), foreign, param)
    ok = api_write(
        instance, "POST", f"/v1/customers/{jane}",
        {"invoice_settings": {"default_payment_method": own}},
    )  # fmt: skip
    assert ok["invoice_settings"]["default_payment_method"] == own


def test_subscription_default_must_be_the_customers_card(instance: seahaven.Instance) -> None:
    jane, own = _customer_with_card(instance, "Jane Work")
    _other, foreign = _customer_with_card(instance, "Jane Personal")
    items = [{"price": _price(instance)}]
    create = {"customer": jane, "items": items, "default_payment_method": foreign}
    _refused(
        lambda: api_write(instance, "POST", "/v1/subscriptions", create),
        foreign,
        "default_payment_method",
    )
    sub = api_write(
        instance, "POST", "/v1/subscriptions",
        {"customer": jane, "items": items, "default_payment_method": own},
    )  # fmt: skip
    assert sub["default_payment_method"] == own
    _refused(
        lambda: api_write(
            instance, "POST", f"/v1/subscriptions/{sub['id']}", {"default_payment_method": foreign}
        ),
        foreign,
        "default_payment_method",
    )


def test_invoice_default_must_be_the_customers_card(instance: seahaven.Instance) -> None:
    jane, own = _customer_with_card(instance, "Jane Work")
    _other, foreign = _customer_with_card(instance, "Jane Personal")
    create = {"customer": jane, "default_payment_method": foreign}
    _refused(
        lambda: api_write(instance, "POST", "/v1/invoices", create),
        foreign,
        "default_payment_method",
    )
    draft = api_write(
        instance, "POST", "/v1/invoices", {"customer": jane, "default_payment_method": own}
    )
    assert draft["default_payment_method"] == own
    _refused(
        lambda: api_write(
            instance, "POST", f"/v1/invoices/{draft['id']}", {"default_payment_method": foreign}
        ),
        foreign,
        "default_payment_method",
    )


def test_payment_intent_refuses_a_foreign_card(instance: seahaven.Instance) -> None:
    """Already the recorded behavior (cassette 04): pinned here beside the others."""
    jane, _own = _customer_with_card(instance, "Jane Work")
    _other, foreign = _customer_with_card(instance, "Jane Personal")
    with pytest.raises(StripeToolError, match="does not belong to the Customer"):
        api_write(
            instance,
            "POST",
            "/v1/payment_intents",
            {"amount": 4900, "currency": "usd", "customer": jane,
             "payment_method": foreign, "confirm": True},
        )  # fmt: skip
