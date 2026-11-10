"""Fix batch 1 (the D-043 wave-boundary batch): Q-100, Q-104, Q-88 and the documented `{id}` path
parameter (Q-86). The cassettes `q100_default_list_excludes_canceled`,
`q104_draft_item_amount_edit` and `q88_balance_write_ledger` replay the recorded requests; these
tests pin each rule through the real tool chain, including what the recordings do not reach
(`status=ended`, an unchanged balance, a pending item, the tool-surface `id` spelling)."""

import pytest
import seahaven

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError
from seahaven_stripe_world.startup import ACCOUNT_ID

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def tool(instance: seahaven.Instance, name: str, op_id: str, parameters: dict):
    return instance.call(
        name,
        stripe_api_operation_id=op_id,
        parameters=parameters,
        stripe_context=ACCOUNT_ID,
        livemode=True,
    )


def carded_customer(instance: seahaven.Instance) -> str:
    cus = call(instance, "POST", "/v1/customers", {"email": "batch1@example.test"})["id"]
    pm = call(
        instance, "POST", "/v1/payment_methods", {"type": "card", "card": {"token": "tok_visa"}}
    )["id"]
    call(instance, "POST", f"/v1/payment_methods/{pm}/attach", {"customer": cus})
    call(
        instance,
        "POST",
        f"/v1/customers/{cus}",
        {"invoice_settings": {"default_payment_method": pm}},
    )
    return cus


def monthly(instance: seahaven.Instance) -> str:
    prod = call(instance, "POST", "/v1/products", {"name": "batch1"})["id"]
    return call(
        instance,
        "POST",
        "/v1/prices",
        {
            "product": prod,
            "currency": "usd",
            "unit_amount": 2000,
            "recurring": {"interval": "month"},
        },
    )["id"]


# --- Q-100 -------------------------------------------------------------------------


def test_q100_a_default_subscription_list_leaves_out_canceled(instance: seahaven.Instance) -> None:
    cus = carded_customer(instance)
    price = monthly(instance)
    gone = call(
        instance, "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}
    )
    call(instance, "DELETE", f"/v1/subscriptions/{gone['id']}")
    kept = call(
        instance, "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}
    )

    def ids(params: dict) -> list[str]:
        return [s["id"] for s in call(instance, "GET", "/v1/subscriptions", params)["data"]]

    assert ids({"customer": cus}) == [kept["id"]]
    assert ids({}) == [kept["id"]]
    assert ids({"price": price}) == [kept["id"]]
    assert set(ids({"customer": cus, "status": "all"})) == {kept["id"], gone["id"]}
    assert ids({"customer": cus, "status": "canceled"}) == [gone["id"]]
    assert ids({"customer": cus, "status": "ended"}) == [gone["id"]]
    assert ids({"customer": cus, "status": "active"}) == [kept["id"]]


# --- Q-104 -------------------------------------------------------------------------


def test_q104_editing_a_draft_attached_item_moves_the_invoice(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "q104@example.test"})["id"]
    inv = call(
        instance,
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "collection_method": "send_invoice",
            "days_until_due": 30,
            "auto_advance": False,
        },
    )["id"]
    item = call(
        instance,
        "POST",
        "/v1/invoiceitems",
        {"customer": cus, "invoice": inv, "amount": 1000, "currency": "usd"},
    )["id"]
    assert call(instance, "GET", f"/v1/invoices/{inv}")["total"] == 1000

    assert call(instance, "POST", f"/v1/invoiceitems/{item}", {"amount": 2500})["amount"] == 2500
    draft = call(instance, "GET", f"/v1/invoices/{inv}")
    assert (draft["subtotal"], draft["total"], draft["amount_due"]) == (2500, 2500, 2500)
    assert [line["amount"] for line in draft["lines"]["data"]] == [2500]

    final = call(instance, "POST", f"/v1/invoices/{inv}/finalize", {"auto_advance": False})
    assert (final["status"], final["total"], final["amount_due"]) == ("open", 2500, 2500)


def test_q104_a_pending_item_update_touches_no_invoice(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "q104p@example.test"})["id"]
    item = call(
        instance, "POST", "/v1/invoiceitems", {"customer": cus, "amount": 1000, "currency": "usd"}
    )["id"]
    updated = call(instance, "POST", f"/v1/invoiceitems/{item}", {"amount": 1500})
    assert (updated["amount"], updated["invoice"]) == (1500, None)


# --- Q-88 --------------------------------------------------------------------------


def balance_rows(instance: seahaven.Instance, cus: str) -> list[tuple]:
    rows = call(instance, "GET", f"/v1/customers/{cus}/balance_transactions")["data"]
    return [(r["type"], r["amount"], r["ending_balance"], r["currency"]) for r in rows]


def test_q88_a_balance_write_records_an_adjustment(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "q88@example.test"})["id"]
    assert call(instance, "GET", f"/v1/customers/{cus}")["currency"] is None

    after = call(instance, "POST", f"/v1/customers/{cus}", {"balance": -2500})
    assert (after["balance"], after["currency"]) == (-2500, "usd")
    assert balance_rows(instance, cus) == [("adjustment", -2500, -2500, "usd")]

    call(instance, "POST", f"/v1/customers/{cus}", {"balance": -1000})
    assert balance_rows(instance, cus) == [
        ("adjustment", 1500, -1000, "usd"),
        ("adjustment", -2500, -2500, "usd"),
    ]


def test_q88_no_row_without_a_balance_change(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "q88n@example.test"})["id"]
    call(instance, "POST", f"/v1/customers/{cus}", {"balance": 0})
    call(instance, "POST", f"/v1/customers/{cus}", {"name": "No balance here"})
    assert balance_rows(instance, cus) == []
    call(instance, "POST", f"/v1/customers/{cus}", {"balance": 700})
    call(instance, "POST", f"/v1/customers/{cus}", {"balance": 700})
    assert balance_rows(instance, cus) == [("adjustment", 700, 700, "usd")]


# --- `{id}` path parameters (Q-86) -------------------------------------------------


def test_the_documented_id_fills_a_single_placeholder(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "id@example.test"})["id"]
    by_id = tool(instance, "stripe_api_read", "GetCustomersCustomer", {"id": cus})
    by_name = tool(instance, "stripe_api_read", "GetCustomersCustomer", {"customer": cus})
    assert by_id["id"] == by_name["id"] == cus

    updated = tool(
        instance, "stripe_api_write", "PostCustomersCustomer", {"id": cus, "name": "Via id"}
    )
    assert (updated["id"], updated["name"]) == (cus, "Via id")


def test_equal_spec3_name_and_id_are_accepted(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "both@example.test"})["id"]
    got = tool(instance, "stripe_api_read", "GetCustomersCustomer", {"customer": cus, "id": cus})
    assert got["id"] == cus


def test_differing_spec3_name_and_id_are_refused(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "differ@example.test"})["id"]
    for tool_name, op, extra in (
        ("stripe_api_read", "GetCustomersCustomer", {}),
        ("stripe_api_write", "PostCustomersCustomer", {"name": "must not land"}),
    ):
        with pytest.raises(StripeToolError) as raised:
            tool(instance, tool_name, op, {"customer": cus, "id": "cus_other", **extra})
        err = raised.value.stripe_body["error"]
        assert err["type"] == "invalid_request_error" and err["param"] == "id"
        assert cus in err["message"] and "cus_other" in err["message"]
    assert (
        tool(instance, "stripe_api_read", "GetCustomersCustomer", {"customer": cus})["name"] is None
    )


def test_a_missing_id_still_names_the_customer(instance: seahaven.Instance) -> None:
    with pytest.raises(StripeToolError) as raised:
        tool(instance, "stripe_api_read", "GetCustomersCustomer", {"id": "cus_missing"})
    assert raised.value.stripe_body["error"]["message"] == "No such customer: 'cus_missing'"


def test_multi_placeholder_routes_take_only_spec3_names(instance: seahaven.Instance) -> None:
    cus = call(instance, "POST", "/v1/customers", {"email": "multi@example.test"})["id"]
    txn = call(
        instance,
        "POST",
        f"/v1/customers/{cus}/balance_transactions",
        {"amount": 100, "currency": "usd"},
    )["id"]
    op = "GetCustomersCustomerBalanceTransactionsTransaction"
    got = tool(instance, "stripe_api_read", op, {"customer": cus, "transaction": txn})
    assert got["id"] == txn
    with pytest.raises(StripeToolError):
        tool(instance, "stripe_api_read", op, {"customer": cus, "id": txn})
