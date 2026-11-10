"""`POST /v1/invoices/create_preview` (QUIRKS Q-08, stripe-bench D-025): the preview is the
billing engine's own answer, and it is read-only on the store — no row, no event, no
counter, no id drawn from `ctx.ids`."""

from typing import Any

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError
from seahaven_stripe_world.world import world

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

PREVIEW = "/v1/invoices/create_preview"


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def preview(instance: seahaven.Instance, **params: Any) -> dict[str, Any]:
    return call(instance, "POST", PREVIEW, params)


def customer(instance: seahaven.Instance, *, card: bool = True) -> str:
    cus = call(instance, "POST", "/v1/customers", {"email": "p@example.test"})["id"]
    if card:
        pm = call(
            instance,
            "POST",
            "/v1/payment_methods",
            {"type": "card", "card": {"token": "tok_visa"}},
        )["id"]
        call(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
        call(
            instance,
            "POST",
            f"/v1/customers/{cus}",
            {"invoice_settings": {"default_payment_method": pm}},
        )
    return cus


def monthly_price(instance: seahaven.Instance, amount: int = 3000) -> str:
    prod = call(instance, "POST", "/v1/products", {"name": "Seats"})["id"]
    return call(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "unit_amount": amount,
            "currency": "usd",
            "recurring": {"interval": "month"},
        },
    )["id"]


def subscribe(instance: seahaven.Instance, cus: str, price: str, **extra: Any) -> dict[str, Any]:
    return call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": price, "quantity": 2}], **extra},
    )


def snapshot(instance: seahaven.Instance) -> dict[str, list[dict[str, Any]]]:
    """Every row of every table, `counters` and `events` included."""
    db = instance.inspect()
    names = [
        row["name"]
        for row in db.rows(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%'"
        )
    ]
    return {name: db.rows(f"SELECT * FROM {name}") for name in names}


# --- the shape ------------------------------------------------------------------------


def test_the_next_renewal_is_previewed_as_an_upcoming_draft(instance) -> None:
    cus = customer(instance)
    price = monthly_price(instance)
    sub = subscribe(instance, cus, price)
    period_end = sub["items"]["data"][0]["current_period_end"]
    body = preview(instance, subscription=sub["id"])
    assert body["object"] == "invoice"
    assert body["id"].startswith("upcoming_in_")
    assert body["billing_reason"] == "upcoming"
    assert body["status"] == "draft"
    assert body["customer"] == cus
    assert body["number"] is None
    # Stamped at the boundary it bills at, looking back over the period that closes there.
    assert body["created"] == period_end
    assert body["period_end"] == period_end
    assert body["parent"]["subscription_details"]["subscription"] == sub["id"]
    (line,) = body["lines"]["data"]
    assert line["id"].startswith("il_tmp_")
    assert line["invoice"] == body["id"]
    assert line["amount"] == 6000
    assert line["period"]["start"] == period_end
    assert body["total"] == body["amount_due"] == 6000
    # The preview is not an invoice: it does not list, and its id does not resolve.
    listed = call(instance, "GET", "/v1/invoices", {"customer": cus})["data"]
    assert body["id"] not in {invoice["id"] for invoice in listed}
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "GET", f"/v1/invoices/{body['id']}")
    assert exc_info.value.status == 404


def test_a_customer_alone_is_refused(instance) -> None:
    """Recorded (D-027 cassette d027_invoice_preview): a customer with no `subscription` and no
    `subscription_details.items` is a 400 with no code, even one with subscriptions."""
    cus = customer(instance)
    subscribe(instance, cus, monthly_price(instance))
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, customer=cus)
    assert exc_info.value.status == 400
    error = exc_info.value.stripe_body["error"]
    assert error["message"] == (
        "You must provide at least one of: `subscription`, `schedule`, "
        "`subscription_details.items`, `schedule_details.phases`, `invoice_items`."
    )
    assert "code" not in error


# --- read-only on the store -------------------------------------------------------------


def test_a_preview_writes_nothing(instance) -> None:
    cus = customer(instance)
    price = monthly_price(instance)
    sub = subscribe(instance, cus, price)
    item = sub["items"]["data"][0]["id"]
    call(instance, "POST", "/v1/invoiceitems", {"customer": cus, "amount": 500, "currency": "usd"})
    before = snapshot(instance)
    log_before = len(instance.change_log())
    for params in (
        {"subscription": sub["id"]},
        {
            "subscription": sub["id"],
            "subscription_details": {
                "items": [{"id": item, "quantity": 5}],
                "proration_behavior": "always_invoice",
            },
        },
        {
            "subscription": sub["id"],
            "subscription_details": {"items": [{"id": item, "quantity": 5}]},
        },
        {"customer": cus, "subscription_details": {"items": [{"price": price}]}},
    ):
        preview(instance, **params)
    assert snapshot(instance) == before
    assert len(instance.change_log()) == log_before


def test_a_preview_draws_no_id_from_the_instance_stream() -> None:
    """The next real create mints the same id whether a preview or a plain read ran first.
    (Every call draws its own `req_` request id, so the control is another call, not none.)"""

    def run(with_preview: bool) -> str:
        with world.instance(None, now=BLANK_NOW, clock_mode="fixed", seed=11) as inst:
            cus = customer(inst)
            sub = subscribe(inst, cus, monthly_price(inst))
            if with_preview:
                preview(
                    inst,
                    subscription=sub["id"],
                    subscription_details={
                        "items": [{"id": sub["items"]["data"][0]["id"], "quantity": 4}],
                        "proration_behavior": "always_invoice",
                    },
                )
            else:
                call(inst, "GET", f"/v1/subscriptions/{sub['id']}")
            return call(inst, "POST", "/v1/customers", {"email": "next@example.test"})["id"]

    assert run(with_preview=True) == run(with_preview=False)


def test_a_preview_is_the_same_under_a_replay() -> None:
    def run() -> dict[str, Any]:
        with world.instance(None, now=BLANK_NOW, clock_mode="fixed", seed=3) as inst:
            cus = customer(inst)
            sub = subscribe(inst, cus, monthly_price(inst))
            return preview(inst, subscription=sub["id"])

    assert run() == run()


# --- subscription_details -----------------------------------------------------------------


def test_an_always_invoice_change_previews_the_invoice_the_update_would_bill(instance) -> None:
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    item = sub["items"]["data"][0]["id"]
    change = {"items": [{"id": item, "quantity": 5}], "proration_behavior": "always_invoice"}
    body = preview(instance, subscription=sub["id"], subscription_details=change)
    assert all(
        line["parent"]["subscription_item_details"]["proration"] for line in body["lines"]["data"]
    )
    # The proration lines name the ii_ ids of the pending items the update would write
    # (recorded), which do not exist after the preview.
    for line in body["lines"]["data"]:
        ii = line["parent"]["subscription_item_details"]["invoice_item"]
        assert ii.startswith("ii_")
        with pytest.raises(StripeToolError):
            call(instance, "GET", f"/v1/invoiceitems/{ii}")
    assert body["billing_reason"] == "upcoming"
    assert body["parent"]["subscription_details"]["subscription_proration_date"] == body["created"]
    updated = call(instance, "POST", f"/v1/subscriptions/{sub['id']}", change)
    real = call(instance, "GET", f"/v1/invoices/{updated['latest_invoice']}")
    assert body["total"] == real["total"]
    assert [line["amount"] for line in body["lines"]["data"]] == [
        line["amount"] for line in real["lines"]["data"]
    ]
    assert [line["description"] for line in body["lines"]["data"]] == [
        line["description"] for line in real["lines"]["data"]
    ]


def test_a_create_prorations_change_previews_the_next_renewal_with_its_prorations(
    instance,
) -> None:
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    item = sub["items"]["data"][0]["id"]
    body = preview(
        instance,
        subscription=sub["id"],
        subscription_details={"items": [{"id": item, "quantity": 5}]},
    )
    prorations = [
        line
        for line in body["lines"]["data"]
        if line["parent"]["subscription_item_details"]["proration"]
    ]
    plan = [
        line
        for line in body["lines"]["data"]
        if not line["parent"]["subscription_item_details"]["proration"]
    ]
    assert len(prorations) == 2
    (renewal,) = plan
    assert renewal["amount"] == 5 * 3000
    assert body["created"] == sub["items"]["data"][0]["current_period_end"]
    # Nothing changed on the real subscription.
    fresh = call(instance, "GET", f"/v1/subscriptions/{sub['id']}")
    assert fresh["items"]["data"][0]["quantity"] == 2


def test_pending_items_coupons_and_tax_rates_reach_the_preview(instance) -> None:
    cus = customer(instance)
    price = monthly_price(instance)
    coupon = call(instance, "POST", "/v1/coupons", {"percent_off": 10, "duration": "forever"})
    tax = call(
        instance,
        "POST",
        "/v1/tax_rates",
        {"display_name": "Sales tax", "inclusive": False, "percentage": 5},
    )
    sub = subscribe(
        instance,
        cus,
        price,
        discounts=[{"coupon": coupon["id"]}],
        default_tax_rates=[tax["id"]],
    )
    call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "amount": 1000, "currency": "usd", "description": "setup"},
    )
    body = preview(instance, subscription=sub["id"])
    descriptions = [line["description"] for line in body["lines"]["data"]]
    assert "setup" in descriptions
    assert body["subtotal"] == 6000 + 1000
    assert body["total_discount_amounts"][0]["amount"] == 700
    assert body["total_taxes"][0]["amount"] == round((7000 - 700) * 0.05)
    assert body["total"] == 6300 + 315
    # The pending item is still pending.
    pending = call(instance, "GET", "/v1/invoiceitems", {"customer": cus, "pending": True})
    assert [item["description"] for item in pending["data"]] == ["setup"]


def test_the_discounts_parameter_overrides_the_subscription_discounts(instance) -> None:
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    coupon = call(
        instance, "POST", "/v1/coupons", {"amount_off": 1000, "currency": "usd", "duration": "once"}
    )
    body = preview(instance, subscription=sub["id"], discounts=[{"coupon": coupon["id"]}])
    assert body["total"] == 5000
    # The coupon was not redeemed by the preview.
    assert call(instance, "GET", f"/v1/coupons/{coupon['id']}")["times_redeemed"] == 0


def test_a_would_be_subscription_is_previewed_without_a_payment_method(instance) -> None:
    cus = customer(instance, card=False)
    price = monthly_price(instance)
    body = preview(instance, customer=cus, subscription_details={"items": [{"price": price}]})
    # Recorded (D-027 cassette d027_invoice_preview).
    assert body["collection_method"] == "charge_automatically"
    assert body["due_date"] is None
    assert body["billing_reason"] == "subscription_create"
    assert (body["auto_advance"], body["next_payment_attempt"]) == (False, None)
    assert body["automatically_finalizes_at"] is None
    (line,) = body["lines"]["data"]
    assert line["amount"] == 3000
    assert call(instance, "GET", "/v1/subscriptions", {"customer": cus})["data"] == []


def test_a_customer_with_only_pending_items_is_refused(instance) -> None:
    """Pending items alone name nothing to preview (`invoice_items` is cut here)."""
    cus = customer(instance)
    call(instance, "POST", "/v1/invoiceitems", {"customer": cus, "amount": 1500, "currency": "usd"})
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, customer=cus)
    assert exc_info.value.status == 400


# --- refusals -------------------------------------------------------------------------------


def test_nothing_upcoming_is_invoice_upcoming_none(instance) -> None:
    """Unrecorded (declared): a subscription with nothing to bill next."""
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    call(instance, "POST", f"/v1/subscriptions/{sub['id']}", {"cancel_at_period_end": True})
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, subscription=sub["id"])
    assert exc_info.value.status == 404
    error = exc_info.value.stripe_body["error"]
    assert error["code"] == "invoice_upcoming_none"
    assert error["message"] == f"No upcoming invoices for customer: {cus}"


def test_a_subscription_ending_at_period_end_has_no_upcoming_invoice(instance) -> None:
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    call(instance, "POST", f"/v1/subscriptions/{sub['id']}", {"cancel_at_period_end": True})
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, subscription=sub["id"])
    assert exc_info.value.stripe_body["error"]["code"] == "invoice_upcoming_none"


def test_the_parameter_refusals(instance) -> None:
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance)
    assert exc_info.value.status == 400
    assert exc_info.value.stripe_body["error"]["code"] == "parameter_missing"
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, subscription="sub_missing")
    assert exc_info.value.status == 400
    assert exc_info.value.stripe_body["error"]["message"] == "No such subscription: 'sub_missing'"
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, customer="cus_missing")
    assert exc_info.value.stripe_body["error"]["param"] == "customer"
    with pytest.raises(StripeToolError) as exc_info:
        preview(instance, customer="cus_x", schedule="sub_sched_x")
    assert exc_info.value.stripe_body["error"]["code"] == "parameter_unknown"


def test_an_engine_refusal_inside_the_dry_run_leaves_nothing_behind(instance) -> None:
    cus = customer(instance)
    sub = subscribe(instance, cus, monthly_price(instance))
    before = snapshot(instance)
    with pytest.raises(StripeToolError):
        preview(
            instance,
            subscription=sub["id"],
            subscription_details={"items": [{"price": "price_missing"}]},
        )
    assert snapshot(instance) == before


@pytest.mark.seahaven(fixture="small_co")
def test_previews_on_the_company_fixture_write_nothing(instance) -> None:
    from fixtures_src.accounts import WRENFIELD

    ctx = {"stripe_context": WRENFIELD.id, "livemode": False}
    subs = api_read(instance, "/v1/subscriptions", {"limit": 100, "status": "active"}, **ctx)
    assert subs["data"]
    before = snapshot(instance)
    for sub in subs["data"][:10]:
        body = api_write(instance, "POST", PREVIEW, {"subscription": sub["id"]}, **ctx)
        assert body["id"].startswith("upcoming_in_")
        assert body["customer"] == sub["customer"]
    assert snapshot(instance) == before
    assert instance.change_log() == []
