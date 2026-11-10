"""`customer.delinquent`, an overdue send_invoice subscription, and a failed charge's
`amount_captured` (FIXTURE_GATE F5, F6; QUIRKS Q-57, Q-58, Q-65).

spec3 `customer.delinquent` (2026-08-26.dahlia) is last-writer-wins over the customer's invoices:
"Paying an invoice or marking it uncollectible via the API will set this field to false. An
automatic payment failure or passing the `invoice.due_date` will set this field to `true`. If an
invoice becomes uncollectible by dunning, `delinquent` doesn't reset to `false`."
"""

import dataclasses

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world import _time
from seahaven_stripe_world.billing import dunning
from seahaven_stripe_world.billing import subscription_lifecycle as lifecycle
from seahaven_stripe_world.errors import StripeToolError

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

DECLINES = {"number": "4000000000000341", "exp_month": 1, "exp_year": 2031}


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def _card(instance: seahaven.Instance, cus: str, card: dict) -> str:
    pm = call(instance, "POST", "/v1/payment_methods", {"type": "card", "card": card})["id"]
    call(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    call(
        instance,
        "POST",
        f"/v1/customers/{cus}",
        {"invoice_settings": {"default_payment_method": pm}},
    )
    return pm


def _price(instance: seahaven.Instance) -> str:
    prod = call(instance, "POST", "/v1/products", {"name": "delinquent suite"})["id"]
    return call(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "unit_amount": 3000,
            "currency": "usd",
            "recurring": {"interval": "month"},
        },
    )["id"]


def _delinquent(instance: seahaven.Instance, cus: str) -> bool:
    return call(instance, "GET", f"/v1/customers/{cus}")["delinquent"]


def _renewal_declined(instance: seahaven.Instance) -> tuple[str, str]:
    """An active subscription whose card is swapped for a declining one before its renewal, then
    renewed: (customer, the open renewal invoice)."""
    cus = call(instance, "POST", "/v1/customers", {"email": "late@example.test"})["id"]
    _card(instance, cus, {"token": "tok_visa"})
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": _price(instance)}]},
    )
    assert sub["status"] == "active"
    _card(instance, cus, DECLINES)
    with instance.bulk() as ctx:
        lifecycle.advance_cycle(ctx, sub["id"])
    fresh = call(instance, "GET", f"/v1/subscriptions/{sub['id']}")
    assert fresh["status"] == "past_due"
    return cus, fresh["latest_invoice"]


def test_an_automatic_renewal_failure_sets_delinquent(instance: seahaven.Instance) -> None:
    cus, _invoice = _renewal_declined(instance)
    assert _delinquent(instance, cus) is True


def test_paying_any_invoice_resets_delinquent(instance: seahaven.Instance) -> None:
    cus, invoice = _renewal_declined(instance)
    assert _delinquent(instance, cus) is True
    call(instance, "POST", f"/v1/invoices/{invoice}/pay", {"paid_out_of_band": True})
    assert _delinquent(instance, cus) is False


def test_marking_uncollectible_through_the_api_resets_delinquent(
    instance: seahaven.Instance,
) -> None:
    cus, invoice = _renewal_declined(instance)
    assert _delinquent(instance, cus) is True
    call(instance, "POST", f"/v1/invoices/{invoice}/mark_uncollectible", {})
    assert _delinquent(instance, cus) is False


def test_voiding_leaves_delinquent_alone(instance: seahaven.Instance) -> None:
    """Voiding is not one of spec3's documented state changes for the field."""
    cus, invoice = _renewal_declined(instance)
    call(instance, "POST", f"/v1/invoices/{invoice}/void", {})
    assert _delinquent(instance, cus) is True


def test_an_automatic_retry_sets_delinquent_even_when_blocked(instance: seahaven.Instance) -> None:
    """A schedule retry fails whether or not the issuer saw it (a hard decline is counted, not
    sent): either way it is an automatic payment failure."""
    cus, invoice = _renewal_declined(instance)
    with instance.bulk() as ctx:
        ctx.db.execute("UPDATE customers SET delinquent = 0 WHERE id = ?", cus)
        dunning.record_failed_attempt(ctx, invoice, decline_code="stolen_card")
    assert _delinquent(instance, cus) is True


def test_a_requested_payment_failure_is_not_automatic(instance: seahaven.Instance) -> None:
    """A subscription create's first charge and a manual `/pay` are requests, not automatic
    collection: their declines leave the field false."""
    cus = call(instance, "POST", "/v1/customers", {"email": "onsession@example.test"})["id"]
    _card(instance, cus, DECLINES)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": _price(instance)}],
            "payment_behavior": "allow_incomplete",
        },
    )
    assert sub["status"] == "incomplete"
    with pytest.raises(StripeToolError):
        call(instance, "POST", f"/v1/invoices/{sub['latest_invoice']}/pay", {})
    assert _delinquent(instance, cus) is False


def test_a_failed_invoice_charge_captured_nothing(instance: seahaven.Instance) -> None:
    """Cassette 04 records `amount_captured: 0` on a failed charge."""
    cus, _invoice = _renewal_declined(instance)
    (failed,) = [
        c
        for c in call(instance, "GET", "/v1/charges", {"customer": cus})["data"]
        if c["status"] == "failed"
    ]
    assert failed["captured"] is False
    assert failed["amount"] == 3000
    assert failed["amount_captured"] == 0


# --- an overdue send_invoice subscription (F6) ----------------------------------------------------


def _contract(instance: seahaven.Instance) -> tuple[str, dict, dict]:
    """A send_invoice subscription with its first invoice finalized: (customer, sub, invoice)."""
    cus = call(instance, "POST", "/v1/customers", {"email": "terms@example.test"})["id"]
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": _price(instance)}],
            "collection_method": "send_invoice",
            "days_until_due": 30,
        },
    )
    invoice = call(instance, "POST", f"/v1/invoices/{sub['latest_invoice']}/finalize", {})
    assert invoice["status"] == "open"
    return cus, sub, invoice


def _at(ctx: seahaven.Ctx, unix: int) -> seahaven.Ctx:
    return dataclasses.replace(ctx, clock=seahaven.Clock.from_iso(_time.from_unix(unix)))


def test_passing_the_due_date_makes_a_send_invoice_subscription_past_due(
    instance: seahaven.Instance,
) -> None:
    """spec3 `subscription.status`: "If subscription `collection_method=send_invoice` it becomes
    `past_due` when its invoice is not paid by the due date." The customer turns delinquent, and
    paying the invoice brings both back."""
    cus, sub, invoice = _contract(instance)
    assert call(instance, "GET", f"/v1/subscriptions/{sub['id']}")["status"] == "active"
    with instance.bulk() as ctx:
        lifecycle.mark_overdue(_at(ctx, invoice["due_date"]), invoice["id"])
    assert call(instance, "GET", f"/v1/subscriptions/{sub['id']}")["status"] == "past_due"
    assert _delinquent(instance, cus) is True
    types = [e["type"] for e in call(instance, "GET", "/v1/events", {"limit": 2})["data"]]
    assert types == ["invoice.overdue", "customer.subscription.updated"]
    call(instance, "POST", f"/v1/invoices/{invoice['id']}/pay", {"paid_out_of_band": True})
    assert call(instance, "GET", f"/v1/subscriptions/{sub['id']}")["status"] == "active"
    assert _delinquent(instance, cus) is False


def test_nothing_is_overdue_before_its_due_date(instance: seahaven.Instance) -> None:
    _cus, _sub, invoice = _contract(instance)
    with instance.bulk() as ctx, pytest.raises(seahaven.WorldBug):
        lifecycle.mark_overdue(_at(ctx, invoice["due_date"] - 1), invoice["id"])
