"""D-025's cheap, id-stable fixes (kiln-bench QUIRKS rows), one section per row, through the
real tool chain. Each test fails on 82bc42a, where the world refused or mis-modelled the
behaviour; the real behaviour each pins is cited beside the fix in the world code."""

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def customer(instance: seahaven.Instance, *, card: dict | None = None) -> str:
    cus = call(instance, "POST", "/v1/customers", {"email": "d025@example.test"})["id"]
    pm = call(
        instance,
        "POST",
        "/v1/payment_methods",
        {"type": "card", "card": card or {"token": "tok_visa"}},
    )["id"]
    call(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    call(
        instance,
        "POST",
        f"/v1/customers/{cus}",
        {"invoice_settings": {"default_payment_method": pm}},
    )
    return cus


def product(instance: seahaven.Instance, name: str = "d025") -> str:
    return call(instance, "POST", "/v1/products", {"name": name})["id"]


def monthly_price(instance: seahaven.Instance, amount: int = 10_000) -> str:
    return call(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": product(instance),
            "unit_amount": amount,
            "currency": "usd",
            "recurring": {"interval": "month"},
        },
    )["id"]


def tax_rate(instance: seahaven.Instance, percentage: float = 10) -> str:
    return call(
        instance,
        "POST",
        "/v1/tax_rates",
        {"display_name": "Sales tax", "percentage": percentage, "inclusive": False},
    )["id"]


def pending_item(instance: seahaven.Instance, cus: str, amount: int = 10_000, **extra) -> dict:
    return call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "amount": amount, "currency": "usd", "description": "work", **extra},
    )


def coupon(instance: seahaven.Instance, id_: str, **params) -> str:
    return call(instance, "POST", "/v1/coupons", {"id": id_, "duration": "forever", **params})["id"]


def promo(instance: seahaven.Instance, coupon_id: str, code: str, **params) -> dict:
    return call(
        instance,
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": coupon_id}, "code": code, **params},
    )


def error_of(exc_info: pytest.ExceptionInfo[StripeToolError]) -> dict:
    return exc_info.value.stripe_body["error"]


# --- Q-71 / Q-17g: invoice `default_tax_rates`, and `tax_rates` refused -------------------


def test_q71_invoice_create_takes_default_tax_rates(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    pending_item(instance, cus, 10_000)
    txr = tax_rate(instance, 10)
    body = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "default_tax_rates": [txr], "pending_invoice_items_behavior": "include"},
    )
    assert [rate["id"] for rate in body["default_tax_rates"]] == [txr]
    assert body["subtotal"] == 10_000
    assert body["total"] == 11_000
    assert [t["amount"] for t in body["total_taxes"]] == [1_000]


def test_q71_invoice_update_retaxes_the_draft(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    pending_item(instance, cus, 10_000)
    draft = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include"},
    )
    assert draft["total"] == 10_000
    txr = tax_rate(instance, 5)
    body = call(instance, "POST", f"/v1/invoices/{draft['id']}", {"default_tax_rates": [txr]})
    assert body["total"] == 10_500
    body = call(instance, "POST", f"/v1/invoices/{draft['id']}", {"default_tax_rates": []})
    assert body["total"] == 10_000


@pytest.mark.parametrize("method_path", ["create", "update"])
def test_q71_invoice_tax_rates_is_an_unknown_parameter(
    instance: seahaven.Instance, method_path: str
) -> None:
    cus = customer(instance)
    txr = tax_rate(instance)
    if method_path == "create":
        path, params = "/v1/invoices", {"customer": cus, "tax_rates": [txr]}
    else:
        draft = call(instance, "POST", "/v1/invoices", {"customer": cus})
        path, params = f"/v1/invoices/{draft['id']}", {"tax_rates": [txr]}
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "POST", path, params)
    # With the suggestion recorded for exactly this case (D-027 cassette q71).
    assert error_of(exc_info)["message"] == (
        "Received unknown parameter: tax_rates. Did you mean tax_percent?"
    )


def test_q71_an_unknown_default_tax_rate_refuses(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "POST", "/v1/invoices", {"customer": cus, "default_tax_rates": ["txr_nope"]})
    assert error_of(exc_info)["message"] == "No such tax_rate: 'txr_nope'"


# --- Q-41: the immediate proration invoice is taxed --------------------------------------


def test_q41_the_always_invoice_proration_invoice_carries_the_subscription_tax(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    txr = tax_rate(instance, 10)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly_price(instance)}],
            "default_tax_rates": [txr],
        },
    )
    item = sub["items"]["data"][0]["id"]
    updated = call(
        instance,
        "POST",
        f"/v1/subscriptions/{sub['id']}",
        {"items": [{"id": item, "quantity": 2}], "proration_behavior": "always_invoice"},
    )
    invoice = call(instance, "GET", f"/v1/invoices/{updated['latest_invoice']}")
    assert invoice["billing_reason"] == "subscription_update"
    assert invoice["subtotal"] != 0
    assert [rate["id"] for rate in invoice["default_tax_rates"]] == [txr]
    assert sum(t["amount"] for t in invoice["total_taxes"]) == round(invoice["subtotal"] / 10)
    assert invoice["total"] == invoice["subtotal"] + round(invoice["subtotal"] / 10)


# --- Q-42: invoice create keeps metadata --------------------------------------------------


def test_q42_invoice_create_stores_metadata(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    body = call(instance, "POST", "/v1/invoices", {"customer": cus, "metadata": {"po": "PO-1"}})
    assert body["metadata"] == {"po": "PO-1"}
    assert call(instance, "GET", f"/v1/invoices/{body['id']}")["metadata"] == {"po": "PO-1"}


# --- Q-43: amount_paid_off_stripe ----------------------------------------------------------


def test_q43_an_out_of_band_payment_sets_amount_paid_off_stripe(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    pending_item(instance, cus, 4_400)
    draft = call(
        instance,
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "pending_invoice_items_behavior": "include",
            "collection_method": "send_invoice",
            "days_until_due": 30,
        },
    )
    call(instance, "POST", f"/v1/invoices/{draft['id']}/finalize")
    body = call(instance, "POST", f"/v1/invoices/{draft['id']}/pay", {"paid_out_of_band": True})
    assert body["status"] == "paid"
    assert body["amount_paid"] == 4_400
    assert body["amount_paid_off_stripe"] == 4_400


def test_q43_a_card_payment_leaves_amount_paid_off_stripe_zero(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    pending_item(instance, cus, 4_400)
    draft = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include"},
    )
    body = call(instance, "POST", f"/v1/invoices/{draft['id']}/pay")
    assert (body["status"], body["amount_paid_off_stripe"]) == ("paid", 0)


# --- Q-44: an expired card declines --------------------------------------------------------

EXPIRED = {"number": "4242424242424242", "exp_month": 8, "exp_year": 2026, "cvc": "123"}


def test_q44_a_payment_intent_on_an_expired_card_declines(instance: seahaven.Instance) -> None:
    cus = customer(instance, card=EXPIRED)
    pm = call(instance, "GET", f"/v1/customers/{cus}")["invoice_settings"]["default_payment_method"]
    with pytest.raises(StripeToolError) as exc_info:
        call(
            instance,
            "POST",
            "/v1/payment_intents",
            {
                "amount": 5_000,
                "currency": "usd",
                "customer": cus,
                "payment_method": pm,
                "confirm": True,
            },
        )
    error = error_of(exc_info)
    assert exc_info.value.status == 402
    assert (error["type"], error["code"]) == ("card_error", "expired_card")
    assert error["message"] == "Your card has expired."


def test_q44_an_invoice_charge_on_an_expired_card_declines(instance: seahaven.Instance) -> None:
    cus = customer(instance, card=EXPIRED)
    pending_item(instance, cus, 5_000)
    draft = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include"},
    )
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "POST", f"/v1/invoices/{draft['id']}/pay")
    assert error_of(exc_info)["code"] == "expired_card"
    invoice = call(instance, "GET", f"/v1/invoices/{draft['id']}")
    assert (invoice["status"], invoice["attempt_count"]) == ("open", 1)


def test_q44_a_card_expiring_this_month_still_charges(instance: seahaven.Instance) -> None:
    cus = customer(instance, card={**EXPIRED, "exp_month": 9})
    pending_item(instance, cus, 5_000)
    draft = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include"},
    )
    assert call(instance, "POST", f"/v1/invoices/{draft['id']}/pay")["status"] == "paid"


# --- Q-45: a whole-number unit_amount_decimal sets unit_amount ----------------------------


@pytest.mark.parametrize(
    ("decimal", "unit_amount"), [("1500", 1500), ("1500.00", 1500), ("123.45", None)]
)
def test_q45_unit_amount_follows_a_whole_decimal(
    instance: seahaven.Instance, decimal: str, unit_amount: int | None
) -> None:
    body = call(
        instance,
        "POST",
        "/v1/prices",
        {"product": product(instance), "unit_amount_decimal": decimal, "currency": "usd"},
    )
    assert body["unit_amount"] == unit_amount


# --- Q-46: promotion code uniqueness is case-insensitive ------------------------------------


def test_q46_a_code_differing_only_in_case_collides(instance: seahaven.Instance) -> None:
    coupon(instance, "GUILD", percent_off=20)
    promo(instance, "GUILD", "PIANOGUILD20")
    with pytest.raises(StripeToolError) as exc_info:
        promo(instance, "GUILD", "pianoguild20")
    assert error_of(exc_info)["message"] == (
        "An active promotion code with `code: pianoguild20` already exists."
    )


def test_q46_customer_restricted_codes_may_share_a_code(instance: seahaven.Instance) -> None:
    coupon(instance, "VIP", percent_off=20)
    first, second = customer(instance), customer(instance)
    promo(instance, "VIP", "VIPCODE", customer=first)
    promo(instance, "VIP", "vipcode", customer=second)
    with pytest.raises(StripeToolError, match="already exists"):
        promo(instance, "VIP", "VIPCODE")


# --- Q-19: deleting a coupon archives its promotion codes ----------------------------------


def test_q19_a_deleted_coupons_codes_go_inactive_and_free_their_text(
    instance: seahaven.Instance,
) -> None:
    coupon(instance, "LEAKY", percent_off=10)
    code = promo(instance, "LEAKY", "LEAKY")
    call(instance, "DELETE", "/v1/coupons/LEAKY")
    assert call(instance, "GET", f"/v1/promotion_codes/{code['id']}")["active"] is False
    events = call(instance, "GET", "/v1/events", {"type": "promotion_code.updated"})["data"]
    assert [e["data"]["object"]["id"] for e in events] == [code["id"]]
    assert events[0]["data"]["previous_attributes"] == {"active": True}
    coupon(instance, "LEAKY2", percent_off=10)
    assert promo(instance, "LEAKY2", "LEAKY")["active"] is True
    with pytest.raises(StripeToolError, match="can't be reactivated"):
        call(instance, "POST", f"/v1/promotion_codes/{code['id']}", {"active": True})


# --- Q-18: promotion codes on subscriptions --------------------------------------------------


def test_q18_a_subscription_redeems_a_promotion_code(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    coupon(instance, "SPRING", percent_off=25)
    code = promo(instance, "SPRING", "SPRING25", max_redemptions=1)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly_price(instance, 10_000)}],
            "discounts": [{"promotion_code": code["id"]}],
            "expand": ["discounts"],
        },
    )
    assert [d["promotion_code"] for d in sub["discounts"]] == [code["id"]]
    assert sub["discounts"][0]["source"]["coupon"] == "SPRING"
    invoice = call(instance, "GET", f"/v1/invoices/{sub['latest_invoice']}")
    assert invoice["total"] == 7_500
    redeemed = call(instance, "GET", f"/v1/promotion_codes/{code['id']}")
    # The code counted the redemption and, at its cap, went permanently inactive.
    assert (redeemed["times_redeemed"], redeemed["active"]) == (1, False)
    assert call(instance, "GET", "/v1/coupons/SPRING")["times_redeemed"] == 1
    # An update re-sending the code keeps the discount, uncounted.
    again = call(
        instance,
        "POST",
        f"/v1/subscriptions/{sub['id']}",
        {"discounts": [{"promotion_code": code["id"]}], "expand": ["discounts"]},
    )
    assert [d["id"] for d in again["discounts"]] == [sub["discounts"][0]["id"]]


def test_q18_the_codes_restrictions_refuse(instance: seahaven.Instance) -> None:
    cus, other = customer(instance), customer(instance)
    price = monthly_price(instance)
    coupon(instance, "R", percent_off=10)
    theirs = promo(instance, "R", "THEIRS", customer=other)
    inactive = promo(instance, "R", "OFF", active=False)
    for code, message, param in (
        (theirs, "cannot be redeemed by this customer", "discounts[0][promotion_code]"),
        # Recorded (D-027 cassette d027_d025_refusals); the other refusals are unrecorded.
        (inactive, "This promotion code is inactive", "promotion_code"),
    ):
        with pytest.raises(StripeToolError, match=message) as exc_info:
            call(
                instance,
                "POST",
                "/v1/subscriptions",
                {
                    "customer": cus,
                    "items": [{"price": price}],
                    "discounts": [{"promotion_code": code["id"]}],
                },
            )
        assert error_of(exc_info)["param"] == param
    with pytest.raises(StripeToolError, match="You may only specify one of these parameters"):
        call(
            instance,
            "POST",
            "/v1/subscriptions",
            {
                "customer": cus,
                "items": [{"price": price}],
                "discounts": [{"coupon": "R", "promotion_code": theirs["id"]}],
            },
        )


def test_q18_a_first_time_code_refuses_an_existing_customer(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    price = monthly_price(instance)
    call(instance, "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]})
    coupon(instance, "NEW", percent_off=10)
    code = promo(instance, "NEW", "NEWBIE", restrictions={"first_time_transaction": True})
    with pytest.raises(StripeToolError, match="first transaction"):
        call(
            instance,
            "POST",
            "/v1/subscriptions",
            {
                "customer": cus,
                "items": [{"price": monthly_price(instance)}],
                "discounts": [{"promotion_code": code["id"]}],
            },
        )


# --- Q-17a/b/c: automatic_tax, off_session, pending_invoice_item_interval -------------------


def test_q17a_automatic_tax_enabled_answers_the_tax_refusal(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    price = monthly_price(instance)
    with pytest.raises(StripeToolError) as exc_info:
        call(
            instance,
            "POST",
            "/v1/subscriptions",
            {"customer": cus, "items": [{"price": price}], "automatic_tax": {"enabled": True}},
        )
    error = error_of(exc_info)
    assert error["message"].startswith("Your account is not set up to use Tax.")
    assert error["param"] == "automatic_tax[enabled]"
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": price}],
            "automatic_tax": {"enabled": False},
            "off_session": True,
        },
    )
    assert sub["automatic_tax"]["enabled"] is False


def test_q17c_pending_invoice_item_interval_is_stored_and_cleared(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly_price(instance)}],
            "pending_invoice_item_interval": {"interval": "week"},
        },
    )
    assert sub["pending_invoice_item_interval"] == {"interval": "week", "interval_count": 1}
    body = call(
        instance,
        "POST",
        f"/v1/subscriptions/{sub['id']}",
        {"pending_invoice_item_interval": "", "off_session": False},
    )
    assert body["pending_invoice_item_interval"] is None


# --- Q-17h: invoice discounts ------------------------------------------------------------------


def test_q17h_an_invoice_takes_a_coupon_and_a_promotion_code(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    pending_item(instance, cus, 10_000)
    coupon(instance, "TENOFF", percent_off=10)
    coupon(instance, "FIVEOFF", amount_off=500, currency="usd")
    code = promo(instance, "FIVEOFF", "FIVE")
    body = call(
        instance,
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "pending_invoice_items_behavior": "include",
            "discounts": [{"coupon": "TENOFF"}, {"promotion_code": code["id"]}],
            "expand": ["discounts"],
        },
    )
    assert body["total"] == 10_000 - 1_000 - 500
    assert [d["invoice"] for d in body["discounts"]] == [body["id"], body["id"]]
    assert [d["promotion_code"] for d in body["discounts"]] == [None, code["id"]]
    cleared = call(instance, "POST", f"/v1/invoices/{body['id']}", {"discounts": []})
    assert (cleared["discounts"], cleared["total"]) == ([], 10_000)


def test_q17h_an_invoice_reuses_the_customers_discount(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    coupon(instance, "FOREVER", percent_off=50)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {
            "customer": cus,
            "items": [{"price": monthly_price(instance)}],
            "discounts": [{"coupon": "FOREVER"}],
        },
    )
    discount = sub["discounts"][0]
    pending_item(instance, cus, 2_000)
    body = call(
        instance,
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "pending_invoice_items_behavior": "include",
            "discounts": [{"discount": discount}],
        },
    )
    assert (body["discounts"], body["total"]) == ([discount], 1_000)
    with pytest.raises(StripeToolError, match="No such discount"):
        call(
            instance,
            "POST",
            "/v1/invoices",
            {"customer": cus, "discounts": [{"discount": "di_nope"}]},
        )


# --- Q-54 + Q-17j: subscription-scoped invoices and the invoice-item create surface ----------


def test_q54_an_invoice_for_a_subscription_takes_only_its_items(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": cus, "items": [{"price": monthly_price(instance)}]},
    )
    tagged = pending_item(instance, cus, 3_000, subscription=sub["id"])
    assert tagged["parent"]["subscription_details"]["subscription"] == sub["id"]
    loose = pending_item(instance, cus, 7_000)
    body = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "subscription": sub["id"], "pending_invoice_items_behavior": "include"},
    )
    assert body["parent"]["subscription_details"]["subscription"] == sub["id"]
    assert body["billing_reason"] == "manual"
    assert [line["amount"] for line in body["lines"]["data"]] == [3_000]
    assert call(instance, "GET", f"/v1/invoiceitems/{loose['id']}")["invoice"] is None


def test_q54_the_subscription_must_be_the_customers(instance: seahaven.Instance) -> None:
    cus, other = customer(instance), customer(instance)
    sub = call(
        instance,
        "POST",
        "/v1/subscriptions",
        {"customer": other, "items": [{"price": monthly_price(instance)}]},
    )
    with pytest.raises(StripeToolError, match="does not belong to customer"):
        call(instance, "POST", "/v1/invoices", {"customer": cus, "subscription": sub["id"]})
    # Recorded (D-027 cassette d027_d025_refusals).
    with pytest.raises(StripeToolError, match="does not have a subscription with ID"):
        pending_item(instance, cus, subscription=sub["id"])


def test_q17j_invoice_items_priced_by_decimal_price_or_price_data(
    instance: seahaven.Instance,
) -> None:
    cus = customer(instance)
    by_decimal = call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "unit_amount_decimal": "2500", "currency": "usd", "quantity": 2},
    )
    assert by_decimal["pricing"]["unit_amount_decimal"] == "2500"
    assert by_decimal["quantity"] == 2
    prod = product(instance, "Onboarding")
    one_time = call(
        instance, "POST", "/v1/prices", {"product": prod, "unit_amount": 9_900, "currency": "usd"}
    )["id"]
    by_price = call(
        instance, "POST", "/v1/invoiceitems", {"customer": cus, "pricing": {"price": one_time}}
    )
    assert by_price["pricing"]["price_details"] == {"price": one_time, "product": prod}
    assert (by_price["amount"], by_price["currency"], by_price["description"]) == (
        9_900,
        "usd",
        "Onboarding",
    )
    by_data = call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "price_data": {"currency": "usd", "product": prod, "unit_amount_decimal": "1200"},
        },
    )
    assert by_data["pricing"]["price_details"]["product"] == prod
    assert by_data["amount"] == 1_200
    invoice = call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include"},
    )
    assert invoice["subtotal"] == 2 * 2_500 + 9_900 + 1_200


def test_q17j_the_pricing_sources_are_exclusive(instance: seahaven.Instance) -> None:
    cus = customer(instance)
    with pytest.raises(StripeToolError, match="You may only specify one of these parameters"):
        call(
            instance,
            "POST",
            "/v1/invoiceitems",
            {"customer": cus, "amount": 100, "unit_amount_decimal": "100", "currency": "usd"},
        )
    with pytest.raises(StripeToolError, match=r"Missing required param: amount\."):
        call(instance, "POST", "/v1/invoiceitems", {"customer": cus, "currency": "usd"})
    recurring = monthly_price(instance)
    with pytest.raises(StripeToolError, match="only accepts prices with `type=one_time`"):
        call(
            instance, "POST", "/v1/invoiceitems", {"customer": cus, "pricing": {"price": recurring}}
        )


# --- Q-55: an empty optional address field clears it -------------------------------------------


def test_q55_an_empty_address_line_clears_it(instance: seahaven.Instance) -> None:
    cus = call(
        instance,
        "POST",
        "/v1/customers",
        {"name": "Addr", "address": {"line1": "1 Main St", "line2": "Suite 4", "city": "Denver"}},
    )["id"]
    # Recorded (D-027 cassette q55): the update replaces the whole address, and `""` reads
    # back as `""` (QUIRKS Q-55/Q-76).
    body = call(instance, "POST", f"/v1/customers/{cus}", {"address": {"line2": ""}})
    assert body["address"]["line2"] == ""
    assert body["address"]["line1"] is None
    assert body["address"]["city"] is None
