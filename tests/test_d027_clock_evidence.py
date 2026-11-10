"""D-027: the time-dependent evidence, recorded on a sandbox test clock advanced 35 days
(`tests/conformance/cassettes/probe_d027_test_clock.json`, scenario
`tools_dev/scenarios/probe_d027_test_clock.py`).

The world cannot replay that cassette: it cuts `test_clock`, its clock is frozen (QUIRKS Q-06)
and advancing a clock is absent on the real MCP. So each recorded fact is read out of the
cassette here and the world's own engine is driven to the same moment the way the company
fixtures drive it (`advance_cycle`, `mark_overdue`, the schedule's phase application), and the
two are compared field by field.
"""

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import seahaven

from billing.test_delinquent import DECLINES, _card, _contract, _price, call
from conftest import BLANK_NOW
from seahaven_stripe_world import _time
from seahaven_stripe_world.billing import subscription_lifecycle as lifecycle
from seahaven_stripe_world.resources import subscription_schedules

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

CASSETTE = Path(__file__).parent / "conformance" / "cassettes" / "probe_d027_test_clock.json"


def _recorded() -> dict[str, Any]:
    """The nine reads after the clock settled, by name (the scenario's last nine steps)."""
    steps = json.loads(CASSETTE.read_text())["steps"]
    names = (
        "a",
        "sub_a",
        "charges_a",
        "b",
        "sub_b",
        "invoices_b",
        "schedule",
        "sub_c",
        "invoices_c",
    )
    return dict(zip(names, (step["recorded_body"] for step in steps[-9:]), strict=True))


def test_the_clock_settled_before_the_reads() -> None:
    steps = json.loads(CASSETTE.read_text())["steps"]
    polls = [s for s in steps if s["method"] == "GET" and s["path"].endswith("{clock}")]
    assert polls[-1]["recorded_body"]["status"] == "ready"


def test_q57_q65_an_automatic_renewal_failure(instance: seahaven.Instance) -> None:
    """Recorded: the renewal on a card that declines leaves the subscription past_due, the
    customer delinquent, and each failed charge with `amount_captured: 0`."""
    live = _recorded()
    assert live["a"]["delinquent"] is True
    assert live["sub_a"]["status"] == "past_due"
    assert live["sub_a"]["latest_invoice"]["billing_reason"] == "subscription_cycle"
    failed = [c for c in live["charges_a"]["data"] if c["status"] == "failed"]
    assert failed and all(c["amount_captured"] == 0 and c["captured"] is False for c in failed)

    cus = call(instance, "POST", "/v1/customers", {"email": "clock@example.test"})["id"]
    _card(instance, cus, {"token": "tok_visa"})
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": _price(instance)}]},
    )
    _card(instance, cus, DECLINES)
    with instance.bulk() as ctx:
        lifecycle.advance_cycle(ctx, sub["id"])
    assert call(instance, "GET", f"/v1/customers/{cus}")["delinquent"] is True
    assert call(instance, "GET", f"/v1/subscriptions/{sub['id']}")["status"] == "past_due"
    (world_failed,) = [
        c
        for c in call(instance, "GET", "/v1/charges", {"customer": cus})["data"]
        if c["status"] == "failed"
    ]
    assert (world_failed["amount_captured"], world_failed["captured"]) == (0, False)
    # Live wrote one failed charge per attempt (three after 35 days of retries); the world
    # writes one per invoice: QUIRKS Q-59, a declared difference (id-shifting, kept).
    assert len(failed) == live["sub_a"]["latest_invoice"]["attempt_count"]


def test_q58_a_send_invoice_subscription_past_its_due_date(instance: seahaven.Instance) -> None:
    """Recorded: the unpaid send_invoice subscription is past_due and its customer delinquent."""
    live = _recorded()
    assert live["sub_b"]["status"] == "past_due"
    assert live["b"]["delinquent"] is True
    assert all(i["status"] == "open" for i in live["invoices_b"]["data"])

    cus, sub, invoice = _contract(instance)
    with instance.bulk() as ctx:
        at = dataclasses.replace(
            ctx, clock=seahaven.Clock.from_iso(_time.from_unix(invoice["due_date"]))
        )
        lifecycle.mark_overdue(at, invoice["id"])
    assert call(instance, "GET", f"/v1/subscriptions/{sub['id']}")["status"] == "past_due"
    assert call(instance, "GET", f"/v1/customers/{cus}")["delinquent"] is True


def test_q63_a_phase_that_adds_a_rate_taxes_the_subscription(instance: seahaven.Instance) -> None:
    """Recorded: when the schedule's second phase (with a 10% rate) starts, the subscription
    carries the rate and its renewal is taxed 200 on 2000."""
    live = _recorded()
    phase_rate = live["schedule"]["phases"][1]["default_tax_rates"][0]
    phase_rate = phase_rate if isinstance(phase_rate, str) else phase_rate["id"]
    rates = [r if isinstance(r, str) else r["id"] for r in live["sub_c"]["default_tax_rates"]]
    assert rates == [phase_rate]
    renewal = live["invoices_c"]["data"][0]
    assert (renewal["billing_reason"], renewal["subtotal"], renewal["total"]) == (
        "subscription_cycle",
        2000,
        2200,
    )

    cus = call(instance, "POST", "/v1/customers", {"email": "phase@example.test"})["id"]
    _card(instance, cus, {"token": "tok_visa"})
    price = _price(instance)
    rate = call(
        instance,
        "POST",
        "/v1/tax_rates",
        {"display_name": "p", "percentage": 10, "inclusive": False},
    )["id"]
    sub = call(
        instance, "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}
    )
    with instance.bulk() as ctx:
        subscription_schedules._apply_phase_to_subscription(
            ctx, sub["id"], {"items": [{"price": price}], "default_tax_rates": [rate]}
        )
        lifecycle.advance_cycle(ctx, sub["id"])
    fresh = call(instance, "GET", f"/v1/subscriptions/{sub['id']}", {"expand": ["latest_invoice"]})
    assert [r["id"] for r in fresh["default_tax_rates"]] == [rate]
    assert (fresh["latest_invoice"]["subtotal"], fresh["latest_invoice"]["total"]) == (3000, 3300)
