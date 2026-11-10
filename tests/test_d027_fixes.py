"""D-027: the fixes the D-026/D-027 recordings demanded, one test per fix, through the real tool
chain. The cassettes under `tests/conformance/cassettes/` (`q*`, `d027_*`) replay each recorded
request against the world; these tests pin the rule each fix implements, including the cases
the recordings could not reach (a paid invoice, a reused coupon id's old discounts, ...)."""

import json
from pathlib import Path

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

CASSETTES = Path(__file__).parent / "conformance" / "cassettes"


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def refused(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, method, path, params)
    return exc_info.value.status, exc_info.value.stripe_body["error"]


def customer(instance: seahaven.Instance, *, card: dict | None = None, **extra) -> str:
    cus = call(instance, "POST", "/v1/customers", {"email": "d027@example.test", **extra})["id"]
    if card is None:
        return cus
    pm = call(instance, "POST", "/v1/payment_methods", {"type": "card", "card": card})["id"]
    call(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    call(
        instance,
        "POST",
        f"/v1/customers/{cus}",
        {"invoice_settings": {"default_payment_method": pm}},
    )
    return cus


def monthly(instance: seahaven.Instance, amount: int = 2000) -> str:
    prod = call(instance, "POST", "/v1/products", {"name": "d027"})["id"]
    return call(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "currency": "usd",
            "unit_amount": amount,
            "recurring": {"interval": "month"},
        },
    )["id"]


def rate(instance: seahaven.Instance, percentage: int, *, inclusive: bool = False) -> str:
    return call(
        instance,
        "POST",
        "/v1/tax_rates",
        {"display_name": "d027", "percentage": percentage, "inclusive": inclusive},
    )["id"]


def draft_with_item(instance: seahaven.Instance, cus: str, amount: int = 10000, **extra) -> str:
    inv = call(instance, "POST", "/v1/invoices", {"customer": cus, "auto_advance": False, **extra})
    call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "invoice": inv["id"], "amount": amount, "currency": "usd"},
    )
    return inv["id"]


# --- Q-16: tax_exempt and manual rates ---------------------------------------------------------


@pytest.mark.parametrize("exempt", ["exempt", "reverse"])
def test_q16_exempt_customers_pay_no_manual_tax(instance: seahaven.Instance, exempt: str) -> None:
    cus = customer(instance, tax_exempt=exempt)
    excl = draft_with_item(instance, cus, default_tax_rates=[rate(instance, 10)])
    body = call(instance, "GET", f"/v1/invoices/{excl}")
    assert (body["subtotal"], body["total"], body["total_taxes"]) == (10000, 10000, [])
    incl = draft_with_item(instance, cus, default_tax_rates=[rate(instance, 10, inclusive=True)])
    body = call(instance, "GET", f"/v1/invoices/{incl}")
    # The inclusive rate is backed out of the price (recorded 9091 of 10000).
    assert (body["subtotal"], body["total"], body["amount_due"]) == (9091, 9091, 9091)
    assert body["lines"]["data"][0]["amount"] == 10000
    assert body["lines"]["data"][0]["taxes"] == []


def test_q16_a_taxed_customers_inclusive_line_is_net_of_tax(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    inv = draft_with_item(instance, cus, default_tax_rates=[rate(instance, 10, inclusive=True)])
    body = call(instance, "GET", f"/v1/invoices/{inv}")
    line = body["lines"]["data"][0]
    assert (line["amount"], line["subtotal"]) == (10000, 9091)
    assert [(t["amount"], t["taxable_amount"]) for t in line["taxes"]] == [(909, 9091)]
    assert (body["subtotal"], body["subtotal_excluding_tax"], body["total"]) == (10000, 9091, 10000)


def test_q16_an_exempt_subscription_is_untaxed(instance: seahaven.Instance) -> None:
    cus = customer(instance, card={"token": "tok_visa"}, tax_exempt="exempt")
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly(instance)}],
            "default_tax_rates": [rate(instance, 10)],
            "expand": ["latest_invoice"],
        },
    )
    assert sub["latest_invoice"]["total"] == 2000
    assert sub["latest_invoice"]["total_taxes"] == []


# --- Q-17g/h: "" empties an invoice's rates and discounts --------------------------------------


def test_q17_empty_string_clears_rates_and_discounts(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    call(
        instance, "POST", "/v1/coupons", {"id": "D27TEN", "percent_off": 10, "duration": "forever"}
    )
    inv = call(
        instance,
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "default_tax_rates": [rate(instance, 8)],
            "discounts": [{"coupon": "D27TEN"}],
        },
    )
    # A discounted draft with no lines names the discount at amount 0 (recorded).
    assert [e["amount"] for e in inv["total_discount_amounts"]] == [0]
    body = call(
        instance, "POST", f"/v1/invoices/{inv['id']}", {"default_tax_rates": "", "discounts": ""}
    )
    assert body["default_tax_rates"] == [] and body["discounts"] == []


# --- Q-19: the reactivation refusal ------------------------------------------------------------


def test_q19_reactivation_refusal_is_the_recorded_text(instance: seahaven.Instance) -> None:
    call(instance, "POST", "/v1/coupons", {"id": "D27GONE", "percent_off": 5, "duration": "once"})
    promo = call(
        instance,
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": "D27GONE"}},
    )
    call(instance, "DELETE", "/v1/coupons/D27GONE")
    status, error = refused(
        instance, "POST", f"/v1/promotion_codes/{promo['id']}", {"active": True}
    )
    assert status == 400
    assert error["message"] == (
        "This promotion code's coupon is no longer valid, so the code can't be reactivated. "
        "Create a new coupon and promotion code instead."
    )
    assert "param" not in error and "code" not in error


# --- Q-21: submit=false stages evidence --------------------------------------------------------


def _dispute(instance: seahaven.Instance) -> str:
    cus = customer(instance)
    pm = call(
        instance,
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_createDispute"}},
    )
    pi = call(
        instance,
        "POST",
        "/v1/payment_intents",
        {
            "amount": 5000,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm["id"],
            "confirm": True,
        },
    )
    return call(instance, "GET", "/v1/disputes", {"payment_intent": pi["id"]})["data"][0]["id"]


def test_q21_submit_false_stages_and_a_later_update_submits(instance: seahaven.Instance) -> None:
    dp = _dispute(instance)
    body = call(
        instance,
        "POST",
        f"/v1/disputes/{dp}",
        {"evidence": {"uncategorized_text": "staged"}, "submit": False},
    )
    assert body["status"] == "needs_response"
    assert body["evidence_details"]["submission_count"] == 0
    assert body["evidence_details"]["has_evidence"] is True
    body = call(instance, "POST", f"/v1/disputes/{dp}", {"evidence": {"product_description": "w"}})
    assert body["status"] == "under_review"
    assert body["evidence_details"]["submission_count"] == 1
    assert body["evidence"]["uncategorized_text"] == "staged"
    status, error = refused(
        instance,
        "POST",
        f"/v1/disputes/{dp}",
        {"evidence": {"uncategorized_text": "late"}, "submit": False},
    )
    assert status == 400
    assert error["message"].startswith("You've reached the maximum number of evidence submissions")
    # Metadata alone still updates a submitted dispute.
    assert call(instance, "POST", f"/v1/disputes/{dp}", {"metadata": {"k": "v"}})["metadata"] == {
        "k": "v"
    }


def test_q21_a_staged_magic_string_settles_only_when_submitted(instance: seahaven.Instance) -> None:
    dp = _dispute(instance)
    staged = call(
        instance,
        "POST",
        f"/v1/disputes/{dp}",
        {"evidence": {"uncategorized_text": "winning_evidence"}, "submit": False},
    )
    assert staged["status"] == "needs_response"
    assert (
        call(instance, "POST", f"/v1/disputes/{dp}", {"evidence": {"product_description": "w"}})[
            "status"
        ]
        == "won"
    )


# --- Q-44: the expired-card decline shape, on the invoice path too -----------------------------


def test_q44_an_expired_card_declines_with_the_recorded_shape(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    pm = call(
        instance,
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_chargeDeclinedExpiredCard"}},
    )
    status, error = refused(
        instance,
        "POST",
        "/v1/payment_intents",
        {
            "amount": 2500,
            "currency": "usd",
            "customer": cus,
            "payment_method": pm["id"],
            "confirm": True,
        },
    )
    assert status == 402
    assert (error["type"], error["code"], error["decline_code"], error["param"]) == (
        "card_error",
        "expired_card",
        "expired_card",
        "exp_month",
    )
    assert error["message"] == "Your card has expired."
    assert error["payment_intent"]["last_payment_error"]["param"] == "exp_month"
    (charge,) = call(instance, "GET", "/v1/charges", {"customer": cus})["data"]
    assert charge["outcome"]["reason"] == "expired_card"
    assert (
        charge["outcome"]["seller_message"] == "The bank returned the decline code `expired_card`."
    )


# --- Q-45: the whole-number decimal echoes normalised ------------------------------------------


def test_q45_whole_decimal_reads_back_normalised(instance: seahaven.Instance) -> None:
    prod = call(instance, "POST", "/v1/products", {"name": "d027"})["id"]
    price = call(
        instance,
        "POST",
        "/v1/prices",
        {"product": prod, "currency": "usd", "unit_amount_decimal": "1500.00"},
    )
    assert (price["unit_amount"], price["unit_amount_decimal"]) == (1500, "1500")
    price = call(
        instance,
        "POST",
        "/v1/prices",
        {"product": prod, "currency": "usd", "unit_amount_decimal": "123.45"},
    )
    assert (price["unit_amount"], price["unit_amount_decimal"]) == (None, "123.45")


# --- Q-47 / Q-48: a deleted coupon's id is reusable; its codes still list --------------------


def test_q47_q48_a_deleted_coupon_id_is_reusable_and_its_old_world_keeps(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance, card={"token": "tok_visa"})
    call(
        instance,
        "POST",
        "/v1/coupons",
        {"id": "D27REUSE", "percent_off": 50, "duration": "forever"},
    )
    old_code = call(
        instance,
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": "D27REUSE"}},
    )
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly(instance)}],
            "discounts": [{"coupon": "D27REUSE"}],
        },
    )
    call(instance, "DELETE", "/v1/coupons/D27REUSE")
    listed = call(instance, "GET", "/v1/promotion_codes", {"coupon": "D27REUSE"})["data"]
    assert [(p["id"], p["active"]) for p in listed] == [(old_code["id"], False)]
    status, error = refused(instance, "GET", "/v1/promotion_codes", {"coupon": "D27NEVER"})
    assert status == 400 and error["message"] == "No such coupon: 'D27NEVER'"
    fresh = call(
        instance, "POST", "/v1/coupons", {"id": "D27REUSE", "percent_off": 10, "duration": "once"}
    )
    assert (fresh["id"], fresh["percent_off"], fresh["valid"]) == ("D27REUSE", 10, True)
    assert call(instance, "GET", "/v1/coupons/D27REUSE")["percent_off"] == 10
    # The old code still names the id it was made for, stays inactive and cannot come back.
    old = call(instance, "GET", f"/v1/promotion_codes/{old_code['id']}")
    assert old["promotion"]["coupon"] == "D27REUSE" and old["active"] is False
    status, _ = refused(instance, "POST", f"/v1/promotion_codes/{old_code['id']}", {"active": True})
    assert status == 400
    # The subscription's discount keeps the deleted coupon's terms and names the public id.
    body = call(instance, "GET", f"/v1/subscriptions/{sub['id']}", {"expand": ["discounts"]})
    assert body["discounts"][0]["source"]["coupon"] == "D27REUSE"
    # Its terms bill on: the next renewal is still half off (unrecorded: which coupon an
    # expansion of the old discount's `source.coupon` shows; here the id resolves to the new one).
    preview = call(instance, "POST", "/v1/invoices/create_preview", {"subscription": sub["id"]})
    assert (preview["subtotal"], preview["total"]) == (2000, 1000)


# --- Q-51: default_incomplete without a card ---------------------------------------------------


def test_q51_default_incomplete_needs_no_card(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    price = monthly(instance)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "payment_behavior": "default_incomplete",
            "expand": ["latest_invoice"],
        },
    )
    assert sub["status"] == "incomplete"
    invoice = sub["latest_invoice"]
    assert (invoice["status"], invoice["attempt_count"], invoice["attempted"]) == ("open", 0, False)
    for behavior in (None, "error_if_incomplete"):
        params = {"customer": cus, "items": [{"price": price}]}
        if behavior is not None:
            params["payment_behavior"] = behavior
        status, error = refused(instance, "POST", "/v1/subscriptions", params)
        assert status == 400
        assert error["message"].endswith(
            "https://docs.stripe.com/billing/invoices/subscription#collect-payment."
        )


# --- Q-55 / Q-76: an address update replaces the whole address ---------------------------------


def test_q55_address_update_replaces_and_keeps_empty_strings(instance: seahaven.Instance) -> None:
    full = {
        "line1": "1 Main",
        "line2": "Suite 5",
        "city": "Austin",
        "state": "TX",
        "postal_code": "78701",
        "country": "US",
    }
    cus = customer(instance, address=full)
    body = call(instance, "POST", f"/v1/customers/{cus}", {"address": {"line2": ""}})
    assert body["address"] == {
        "city": None,
        "country": None,
        "line1": None,
        "line2": "",
        "postal_code": None,
        "state": None,
    }
    body = call(instance, "POST", f"/v1/customers/{cus}", {"address": {"line1": "2 Main"}})
    assert body["address"]["line1"] == "2 Main" and body["address"]["line2"] is None


# --- Q-66: a code may not outlast or out-redeem its coupon -------------------------------------


def test_q66_code_limits_are_bounded_by_the_coupon(instance: seahaven.Instance) -> None:
    redeem_by = 1795136581  # well after BLANK_NOW
    call(
        instance,
        "POST",
        "/v1/coupons",
        {
            "id": "D27CAP",
            "percent_off": 10,
            "duration": "once",
            "max_redemptions": 5,
            "redeem_by": redeem_by,
        },
    )
    promo = {"type": "coupon", "coupon": "D27CAP"}
    _, error = refused(
        instance, "POST", "/v1/promotion_codes", {"promotion": promo, "max_redemptions": 10}
    )
    assert (
        error["message"]
        == "You cannot set `max_redemptions`: 10 when the coupon has `max_redemptions`: 5."
    )
    _, error = refused(
        instance, "POST", "/v1/promotion_codes", {"promotion": promo, "expires_at": redeem_by + 1}
    )
    assert error["message"] == (
        f"You cannot set `expires_at` to a timestamp after the coupon's `redeem_by`: {redeem_by}."
    )
    ok = call(instance, "POST", "/v1/promotion_codes", {"promotion": promo, "max_redemptions": 5})
    assert ok["max_redemptions"] == 5


# --- Q-69: an open invoice takes four fields ---------------------------------------------------


def test_q69_open_invoice_takes_four_fields_and_refuses_the_rest(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance, card={"token": "tok_visa"})
    other = call(
        instance,
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": {"token": "tok_mastercard"}},
    )
    call(instance, "POST", f"/v1/payment_methods/{other['id']}/attach", {"customer": cus})
    inv = draft_with_item(instance, cus)
    # On a draft the cut fields are still unknown parameters (QUIRKS Q-17i).
    _, error = refused(
        instance, "POST", f"/v1/invoices/{inv}", {"custom_fields": [{"name": "PO", "value": "1"}]}
    )
    assert error["code"] == "parameter_unknown"
    call(instance, "POST", f"/v1/invoices/{inv}/finalize", {"auto_advance": False})
    body = call(
        instance,
        "POST",
        f"/v1/invoices/{inv}",
        {
            "default_payment_method": other["id"],
            "statement_descriptor": "D27 CO",
            "rendering": {"pdf": {"page_size": "a4"}},
            "auto_advance": True,
        },
    )
    assert body["default_payment_method"] == other["id"]
    assert body["statement_descriptor"] == "D27 CO"
    assert body["rendering"] == {
        "amount_tax_display": None,
        "pdf": {"page_size": "a4"},
        "template": None,
        "template_version": None,
    }
    assert body["next_payment_attempt"] == body["created"] + 3600
    assert (
        call(instance, "POST", f"/v1/invoices/{inv}", {"auto_advance": False})[
            "next_payment_attempt"
        ]
        is None
    )
    expected = {
        "description": ("Finalized invoices can't be updated in this way", "description"),
        "days_until_due": (
            "This invoice is no longer a draft and cannot be updated.",
            "days_until_due",
        ),
        "custom_fields": ("Finalized invoices can't be updated in this way", "custom_fields"),
        "account_tax_ids": (
            "This invoice is no longer a draft and cannot be updated.",
            "merchant_tax_ids",
        ),
        "shipping_details": (
            "This invoice is no longer a draft and cannot be updated.",
            "shipping_details_param",
        ),
    }
    values = {
        "description": "x",
        "days_until_due": 45,
        "custom_fields": [{"name": "PO", "value": "1"}],
        "account_tax_ids": "",
        "shipping_details": {"name": "X", "address": {"line1": "1", "country": "US"}},
    }
    for field, (message, param) in expected.items():
        _, error = refused(instance, "POST", f"/v1/invoices/{inv}", {field: values[field]})
        assert (error["message"], error.get("param")) == (message, param), field
    # A paid invoice keeps refusing all of them.
    call(instance, "POST", f"/v1/invoices/{inv}/pay", {"paid_out_of_band": True})
    _, error = refused(instance, "POST", f"/v1/invoices/{inv}", {"statement_descriptor": "LATE"})
    assert error["message"] == "Finalized invoices can't be updated in this way"


# --- Q-71 / Q-72: recorded suggestions and the amount-with-quantity refusal --------------------


def test_q71_q72_unknown_parameters_carry_only_the_recorded_suggestions(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    _, error = refused(instance, "POST", "/v1/invoices", {"customer": cus, "tax_rates": ["txr_1"]})
    assert error["message"] == "Received unknown parameter: tax_rates. Did you mean tax_percent?"
    _, error = refused(
        instance, "POST", "/v1/invoiceitems", {"customer": cus, "unit_amount": 1, "currency": "usd"}
    )
    assert (
        error["message"]
        == "Received unknown parameter: unit_amount. Did you mean unit_amount_decimal?"
    )
    _, error = refused(instance, "POST", "/v1/invoices", {"customer": cus, "nope": 1})
    assert error["message"] == "Received unknown parameter: nope"


def test_q72_amount_refuses_quantity_and_the_item_amount_is_the_total(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    inv = call(instance, "POST", "/v1/invoices", {"customer": cus, "auto_advance": False})["id"]
    _, error = refused(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "invoice": inv, "currency": "usd", "amount": 1000, "quantity": 3},
    )
    assert (error["message"], error["param"]) == (
        "You may only specify one of these parameters: amount, quantity.",
        "amount",
    )
    item = call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "invoice": inv,
            "currency": "usd",
            "unit_amount_decimal": "1000",
            "quantity": 3,
        },
    )
    assert (item["amount"], item["quantity"]) == (3000, 3)
    assert call(instance, "GET", f"/v1/invoices/{inv}")["total"] == 3000


# --- Q-04e: the Connect reads ------------------------------------------------------------------


def test_q04e_connect_reads_answer_a_non_platform_account(instance: seahaven.Instance) -> None:
    for path in ("/v1/accounts", "/v1/transfers", "/v1/application_fees"):
        body = call(instance, "GET", path, {"limit": 3})
        assert body == {"object": "list", "data": [], "has_more": False, "url": path}
    status, error = refused(instance, "GET", "/v1/transfers/tr_doesnotexist000")
    assert status == 404
    assert (error["message"], error["param"]) == (
        "No such transfer: 'tr_doesnotexist000'",
        "transfer",
    )


# --- D-025 surfaces the recordings corrected ---------------------------------------------------


def test_preview_needs_a_subscription_or_items(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    status, error = refused(instance, "POST", "/v1/invoices/create_preview", {"customer": cus})
    assert status == 400
    assert error["message"] == (
        "You must provide at least one of: `subscription`, `schedule`, "
        "`subscription_details.items`, `schedule_details.phases`, `invoice_items`."
    )
    body = call(
        instance,
        "POST",
        "/v1/invoices/create_preview",
        {"customer": cus, "subscription_details": {"items": [{"price": monthly(instance)}]}},
    )
    assert body["billing_reason"] == "subscription_create"
    assert (
        body["auto_advance"],
        body["automatically_finalizes_at"],
        body["webhooks_delivered_at"],
    ) == (
        False,
        None,
        None,
    )
    assert body["ending_balance"] == 0
    assert body["parent"]["subscription_details"]["subscription_proration_date"] == body["created"]


def test_payment_link_defaults_are_the_recorded_ones(instance: seahaven.Instance) -> None:
    prod = call(instance, "POST", "/v1/products", {"name": "d027 link"})["id"]
    once = call(
        instance, "POST", "/v1/prices", {"product": prod, "currency": "usd", "unit_amount": 1200}
    )["id"]
    link = call(
        instance, "POST", "/v1/payment_links", {"line_items": [{"price": once, "quantity": 2}]}
    )
    assert link["payment_method_collection"] == "if_required"
    assert "optional_items" not in link
    assert link["invoice_creation"]["enabled"] is False
    items = call(instance, "GET", f"/v1/payment_links/{link['id']}/line_items")["data"]
    assert items[0]["metadata"] is None
    recurring = call(
        instance,
        "POST",
        "/v1/payment_links",
        {"line_items": [{"price": monthly(instance), "quantity": 1}]},
    )
    assert recurring["payment_method_collection"] == "always"
    assert recurring["invoice_creation"]["enabled"] is False
    assert recurring["subscription_data"]["trial_settings"] == {
        "end_behavior": {"missing_payment_method": "create_invoice"}
    }


def test_out_of_band_payment_is_not_the_default(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    inv = draft_with_item(instance, cus, collection_method="send_invoice", days_until_due=30)
    call(instance, "POST", f"/v1/invoices/{inv}/finalize", {})
    paid = call(instance, "POST", f"/v1/invoices/{inv}/pay", {"paid_out_of_band": True})
    (payment,) = call(instance, "GET", "/v1/invoice_payments", {"invoice": inv})["data"]
    assert payment["payment"]["type"] == "payment_record"
    assert payment["is_default"] is False
    assert payment["created"] == paid["status_transitions"]["paid_at"]


def test_a_declined_first_invoice_schedules_no_retry(instance: seahaven.Instance) -> None:
    cus = customer(instance, card={"token": "tok_chargeCustomerFail"})
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": monthly(instance)}], "expand": ["latest_invoice"]},
    )
    assert sub["status"] == "incomplete"
    assert sub["latest_invoice"]["auto_advance"] is True
    assert sub["latest_invoice"]["next_payment_attempt"] is None
    assert call(instance, "GET", f"/v1/customers/{cus}")["delinquent"] is False


def test_recorded_refusals_of_the_d025_surfaces(instance: seahaven.Instance) -> None:
    cus = customer(instance, card={"token": "tok_visa"})
    price = monthly(instance)
    other = customer(instance)
    sub = call(
        instance, "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}
    )
    _, error = refused(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": other, "subscription": sub["id"], "amount": 500, "currency": "usd"},
    )
    assert (error["message"], error["code"], error["param"]) == (
        f"Customer {other} does not have a subscription with ID {sub['id']}",
        "resource_missing",
        "subscription",
    )
    _, error = refused(
        instance, "POST", "/v1/invoiceitems", {"customer": cus, "pricing": {"price": price}}
    )
    assert (error["message"], error["param"]) == (
        "The price specified is set to `type=recurring` but this field only accepts prices "
        "with `type=one_time`.",
        "price",
    )
    call(instance, "POST", "/v1/coupons", {"id": "D27OFF", "percent_off": 10, "duration": "once"})
    promo = call(
        instance,
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": "D27OFF"}},
    )
    call(instance, "POST", f"/v1/promotion_codes/{promo['id']}", {"active": False})
    _, error = refused(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "discounts": [{"promotion_code": promo["id"]}],
        },
    )
    assert (error["message"], error["param"]) == (
        "This promotion code is inactive.",
        "promotion_code",
    )


def test_recordings_named_here_are_committed() -> None:
    """The cassettes these rules come from are in the conformance suite."""
    for name in (
        "q16_tax_exempt_manual_rates",
        "q21_dispute_evidence_submit_false",
        "q69_open_invoice_updates",
        "d027_invoice_preview",
        "d027_payment_links",
        "probe_d027_test_clock",
    ):
        assert json.loads((CASSETTES / f"{name}.json").read_text())["scenario"] == name
