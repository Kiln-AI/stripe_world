"""Payment Links (QUIRKS Q-04a, stripe-bench D-025): the five operations the real MCP
catalogues — create, list, retrieve, update and the line-items list — with their events."""

from typing import Any

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def price(instance: seahaven.Instance, amount: int = 2500, **extra: Any) -> str:
    prod = call(instance, "POST", "/v1/products", {"name": "Field kit"})["id"]
    return call(
        instance,
        "POST",
        "/v1/prices",
        {"product": prod, "unit_amount": amount, "currency": "usd", **extra},
    )["id"]


def link(instance: seahaven.Instance, *lines: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return call(instance, "POST", "/v1/payment_links", {"line_items": list(lines), **extra})


def test_create_answers_the_documented_defaults(instance) -> None:
    one_time = price(instance)
    body = link(instance, {"price": one_time, "quantity": 2})
    assert body["object"] == "payment_link"
    assert body["id"].startswith("plink_")
    assert len(body["id"]) == len("plink_") + 24
    assert body["active"] is True
    assert body["livemode"] is True
    assert body["url"].startswith("https://buy.stripe.com/")
    assert body["currency"] == "usd"
    assert body["after_completion"] == {
        "hosted_confirmation": {"custom_message": None},
        "type": "hosted_confirmation",
    }
    assert body["billing_address_collection"] == "auto"
    assert body["customer_creation"] == "if_required"
    # Recorded (D-027 cassette d027_payment_links).
    assert body["payment_method_collection"] == "if_required"
    assert body["submit_type"] == "auto"
    assert body["invoice_creation"]["enabled"] is False
    assert body["subscription_data"] is None
    assert body["metadata"] == {}
    assert "line_items" not in body
    events = call(instance, "GET", "/v1/events", {"type": "payment_link.created"})["data"]
    assert [event["data"]["object"]["id"] for event in events] == [body["id"]]


def test_a_test_mode_url(instance) -> None:
    del instance
    from seahaven_stripe_world.world import world

    with world.instance(None, now=BLANK_NOW, startup={"livemode": False}) as inst:
        from seahaven_stripe_world.startup import ACCOUNT_ID

        ctx = {"stripe_context": ACCOUNT_ID, "livemode": False}
        prod = api_write(inst, "POST", "/v1/products", {"name": "kit"}, **ctx)["id"]
        price_id = api_write(
            inst,
            "POST",
            "/v1/prices",
            {"product": prod, "unit_amount": 100, "currency": "usd"},
            **ctx,
        )["id"]
        body = api_write(
            inst,
            "POST",
            "/v1/payment_links",
            {"line_items": [{"price": price_id, "quantity": 1}]},
            **ctx,
        )
        assert body["url"].startswith("https://buy.stripe.com/test_")
        assert body["livemode"] is False


def test_a_recurring_link_carries_subscription_data(instance) -> None:
    monthly = price(instance, recurring={"interval": "month"})
    body = link(instance, {"price": monthly, "quantity": 1})
    # Recorded (D-027 cassette d027_payment_links): invoice creation disabled, payment methods
    # always collected, and the trial end creates an invoice without a payment method.
    assert body["invoice_creation"]["enabled"] is False
    assert body["payment_method_collection"] == "always"
    assert body["subscription_data"]["invoice_settings"] == {"issuer": {"type": "self"}}
    assert body["subscription_data"]["trial_settings"] == {
        "end_behavior": {"missing_payment_method": "create_invoice"}
    }


def test_line_items_list_and_expand_in_creation_order(instance) -> None:
    first, second = price(instance, 1000), price(instance, 300)
    body = link(
        instance,
        {"price": first, "quantity": 2},
        {"price": second, "quantity": 1, "adjustable_quantity": {"enabled": True, "maximum": 5}},
    )
    items = call(instance, "GET", f"/v1/payment_links/{body['id']}/line_items")
    assert items["url"] == f"/v1/payment_links/{body['id']}/line_items"
    assert [item["price"]["id"] for item in items["data"]] == [first, second]
    head, tail = items["data"]
    assert head["object"] == "item"
    assert head["id"].startswith("li_")
    assert head["amount_subtotal"] == head["amount_total"] == 2000
    assert head["description"] == "Field kit"
    assert head["adjustable_quantity"] is None
    assert tail["adjustable_quantity"] == {"enabled": True, "maximum": 5, "minimum": None}
    expanded = call(instance, "GET", f"/v1/payment_links/{body['id']}", {"expand": ["line_items"]})[
        "line_items"
    ]
    assert [item["id"] for item in expanded["data"]] == [item["id"] for item in items["data"]]
    page = call(
        instance,
        "GET",
        f"/v1/payment_links/{body['id']}/line_items",
        {"limit": 1, "starting_after": head["id"]},
    )
    assert [item["id"] for item in page["data"]] == [tail["id"]]


def test_update_and_list_by_active(instance) -> None:
    kept = link(instance, {"price": price(instance), "quantity": 1})
    body = link(instance, {"price": price(instance), "quantity": 1})
    (item,) = call(instance, "GET", f"/v1/payment_links/{body['id']}/line_items")["data"]
    updated = call(
        instance,
        "POST",
        f"/v1/payment_links/{body['id']}",
        {
            "active": False,
            "inactive_message": "Sold out",
            "metadata": {"campaign": "spring"},
            "after_completion": {"type": "redirect", "redirect": {"url": "https://example.test"}},
            "line_items": [{"id": item["id"], "quantity": 4}],
        },
    )
    assert updated["active"] is False
    assert updated["inactive_message"] == "Sold out"
    assert updated["metadata"] == {"campaign": "spring"}
    assert updated["after_completion"] == {
        "redirect": {"url": "https://example.test"},
        "type": "redirect",
    }
    (fresh,) = call(instance, "GET", f"/v1/payment_links/{body['id']}/line_items")["data"]
    assert fresh["quantity"] == 4
    assert call(instance, "GET", f"/v1/payment_links/{body['id']}") == updated
    inactive = call(instance, "GET", "/v1/payment_links", {"active": False})["data"]
    active = call(instance, "GET", "/v1/payment_links", {"active": True})["data"]
    assert [one["id"] for one in inactive] == [body["id"]]
    assert [one["id"] for one in active] == [kept["id"]]
    assert [one["id"] for one in call(instance, "GET", "/v1/payment_links")["data"]] == [
        body["id"],
        kept["id"],
    ]
    (event,) = call(instance, "GET", "/v1/events", {"type": "payment_link.updated"})["data"]
    assert event["data"]["previous_attributes"]["active"] is True


def test_the_refusals(instance) -> None:
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "POST", "/v1/payment_links", {})
    assert exc_info.value.stripe_body["error"]["code"] == "parameter_missing"
    with pytest.raises(StripeToolError) as exc_info:
        link(instance, {"price": "price_missing", "quantity": 1})
    assert exc_info.value.stripe_body["error"]["message"] == "No such price: 'price_missing'"
    assert exc_info.value.stripe_body["error"]["param"] == "line_items[0][price]"
    archived = price(instance)
    call(instance, "POST", f"/v1/prices/{archived}", {"active": False})
    with pytest.raises(StripeToolError) as exc_info:
        link(instance, {"price": archived, "quantity": 1})
    assert "inactive" in exc_info.value.stripe_body["error"]["message"]
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "GET", "/v1/payment_links/plink_missing")
    assert exc_info.value.status == 404
    with pytest.raises(StripeToolError) as exc_info:
        link(instance, {"price": price(instance), "quantity": 1}, shipping_options=[])
    assert exc_info.value.stripe_body["error"]["code"] == "parameter_unknown"
    body = link(instance, {"price": price(instance), "quantity": 1})
    with pytest.raises(StripeToolError) as exc_info:
        call(
            instance,
            "POST",
            f"/v1/payment_links/{body['id']}",
            {"line_items": [{"id": "li_missing", "quantity": 2}]},
        )
    assert exc_info.value.stripe_body["error"]["param"] == "line_items[0][id]"
