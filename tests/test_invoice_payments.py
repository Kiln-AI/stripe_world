"""`GET /v1/invoice_payments` (QUIRKS Q-04f, stripe-bench D-025): an invoice's payments,
derived at read time from the invoice and the charge it stored, with `inpay_` ids that are a
function of the invoice id alone — the same in every fork and under every seed."""

from typing import Any

import pytest
import seahaven
from fixtures_src.accounts import OSTRANDER, WRENFIELD

from conftest import BLANK_NOW, api_read, api_write
from seahaven_stripe_world.errors import StripeToolError
from seahaven_stripe_world.world import world

pytestmark = pytest.mark.seahaven(fixture=None, now=BLANK_NOW, clock_mode="fixed")

LIST = "/v1/invoice_payments"
BIG: dict[str, Any] = {"stripe_context": OSTRANDER.id, "livemode": False}
SMALL: dict[str, Any] = {"stripe_context": WRENFIELD.id, "livemode": False}


def call(instance: seahaven.Instance, method: str, path: str, params: dict | None = None):
    if method == "GET":
        return api_read(instance, path, params)
    return api_write(instance, method, path, params)


def customer(instance: seahaven.Instance) -> str:
    cus = call(instance, "POST", "/v1/customers", {"email": "pay@example.test"})["id"]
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


def invoice(instance: seahaven.Instance, cus: str, amount: int, **extra: Any) -> dict[str, Any]:
    call(
        instance, "POST", "/v1/invoiceitems", {"customer": cus, "amount": amount, "currency": "usd"}
    )
    return call(
        instance,
        "POST",
        "/v1/invoices",
        {"customer": cus, "pending_invoice_items_behavior": "include", **extra},
    )


def test_a_card_paid_invoice_lists_its_charge(instance) -> None:
    cus = customer(instance)
    draft = invoice(instance, cus, 4200)
    assert call(instance, "GET", LIST, {"invoice": draft["id"]})["data"] == []
    paid = call(instance, "POST", f"/v1/invoices/{draft['id']}/pay")
    (charge,) = call(instance, "GET", "/v1/charges", {"customer": cus})["data"]
    body = call(instance, "GET", LIST, {"invoice": paid["id"]})
    assert body["object"] == "list"
    assert body["url"] == "/v1/invoice_payments"
    assert body["has_more"] is False
    (payment,) = body["data"]
    assert payment["id"].startswith("inpay_")
    assert len(payment["id"]) == len("inpay_") + 24
    assert payment["object"] == "invoice_payment"
    assert payment["invoice"] == paid["id"]
    assert payment["payment"] == {"charge": charge["id"], "type": "charge"}
    assert payment["amount_paid"] == payment["amount_requested"] == 4200
    assert payment["currency"] == "usd"
    assert payment["is_default"] is True
    assert payment["status"] == "paid"
    assert payment["created"] == paid["status_transitions"]["finalized_at"]
    assert payment["status_transitions"] == {
        "canceled_at": None,
        "paid_at": paid["status_transitions"]["paid_at"],
    }
    expanded = call(
        instance,
        "GET",
        LIST,
        {"invoice": paid["id"], "expand": ["data.payment.charge", "data.invoice"]},
    )["data"][0]
    assert expanded["payment"]["charge"]["id"] == charge["id"]
    assert expanded["payment"]["charge"]["amount"] == 4200
    assert expanded["invoice"]["id"] == paid["id"]


def test_an_out_of_band_payment_is_a_payment_record(instance) -> None:
    cus = customer(instance)
    sent = invoice(instance, cus, 900, collection_method="send_invoice", days_until_due=30)
    call(instance, "POST", f"/v1/invoices/{sent['id']}/finalize")
    call(instance, "POST", f"/v1/invoices/{sent['id']}/pay", {"paid_out_of_band": True})
    (payment,) = call(instance, "GET", LIST, {"invoice": sent["id"]})["data"]
    assert payment["payment"]["type"] == "payment_record"
    assert payment["payment"]["payment_record"].startswith("pr_")
    assert payment["amount_paid"] == 900
    only_records = call(instance, "GET", LIST, {"payment": {"type": "payment_record"}})["data"]
    assert [p["id"] for p in only_records] == [payment["id"]]


def test_unpaid_voided_and_zero_invoices_list_no_payment(instance) -> None:
    cus = customer(instance)
    opened = invoice(instance, cus, 700, collection_method="send_invoice", days_until_due=30)
    call(instance, "POST", f"/v1/invoices/{opened['id']}/finalize")
    voided = invoice(instance, cus, 800, collection_method="send_invoice", days_until_due=30)
    call(instance, "POST", f"/v1/invoices/{voided['id']}/finalize")
    call(instance, "POST", f"/v1/invoices/{voided['id']}/void")
    zero = call(instance, "POST", "/v1/invoices", {"customer": cus})
    call(instance, "POST", f"/v1/invoices/{zero['id']}/pay")
    assert call(instance, "GET", LIST)["data"] == []
    for status in ("open", "canceled", "paid"):
        assert call(instance, "GET", LIST, {"status": status})["data"] == []


def test_the_refusals(instance) -> None:
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "GET", LIST, {"invoice": "in_missing"})
    assert exc_info.value.status == 400
    assert exc_info.value.stripe_body["error"]["code"] == "resource_missing"
    assert exc_info.value.stripe_body["error"]["param"] == "invoice"
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "GET", LIST, {"starting_after": "inpay_missing"})
    assert exc_info.value.status == 400
    with pytest.raises(StripeToolError) as exc_info:
        call(instance, "GET", LIST, {"customer": "cus_x"})
    assert exc_info.value.stripe_body["error"]["code"] == "parameter_unknown"


# --- the company fixtures ---------------------------------------------------------------


def _all(inst: seahaven.Instance, ctx: dict[str, Any], **params: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cursor: dict[str, Any] = {}
    while True:
        page = api_read(inst, LIST, {"limit": 100, **params, **cursor}, **ctx)
        out.extend(page["data"])
        if not page["has_more"]:
            return out
        cursor = {"starting_after": page["data"][-1]["id"]}


@pytest.mark.seahaven(fixture="small_co")
def test_small_co_pages_through_every_paid_invoice_and_writes_nothing(instance) -> None:
    payments = _all(instance, SMALL)
    paid = instance.inspect().one(
        "SELECT count(*) AS n FROM invoices WHERE status = 'paid' AND amount_paid > 0"
    )
    assert len(payments) == paid["n"] == len({p["id"] for p in payments})
    created = [p["created"] for p in payments]
    assert created == sorted(created, reverse=True)
    assert instance.change_log() == []


def test_inpay_ids_are_the_same_in_every_fork_and_under_every_seed() -> None:
    def ids(seed: int, *, write_first: bool) -> list[str]:
        with world.instance("big_co", clock_mode="fixed", seed=seed) as inst:
            if write_first:
                # In-episode writes draw from the stream; derived ids must not move.
                api_write(inst, "POST", "/v1/customers", {"email": "x@example.test"}, **BIG)
            return [p["id"] for p in _all(inst, BIG)]

    first = ids(1, write_first=False)
    assert first == ids(2, write_first=True)
    assert len(first) == len(set(first))


@pytest.mark.seahaven(fixture="big_co")
def test_big_co_checks_are_out_of_band_payment_records(instance) -> None:
    oob = instance.inspect().one(
        "SELECT count(*) AS n FROM invoices WHERE status = 'paid' AND amount_paid > 0"
        " AND _charge IS NULL AND attempted = 0"
    )["n"]
    records = _all(instance, BIG, payment={"type": "payment_record"})
    assert oob > 0
    assert len(records) == oob
    one = records[0]
    (same,) = api_read(instance, LIST, {"invoice": one["invoice"]}, **BIG)["data"]
    assert same == one
    assert instance.change_log() == []
