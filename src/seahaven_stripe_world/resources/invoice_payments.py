"""`GET /v1/invoice_payments` (stripe-bench decision D-025, QUIRKS Q-04f): an invoice's
payments, derived at read time from what the invoice already stores. No table, no write,
and no id drawn from any stream, so every fixture's bytes are what they were.

The real MCP catalogues the list alone; the retrieve (`GetInvoicePaymentsInvoicePayment`)
is absent there, so it is not routed (D-009).

What is derived (spec3 `invoice_payment`, `invoices_payments_invoice_payment_associated_payment`):

- an invoice paid by a collection attempt carries the charge it stored at payment
  (`invoices._charge`). Its payment is that charge's PaymentIntent when the charge has one
  (`payment.type: payment_intent`), and the charge itself otherwise (`payment.type:
  charge`; spec3: "charge is only surfaced if the charge object is not associated with a
  payment intent"). Nearly every invoice charge in this world has no PaymentIntent (QUIRKS
  Q-62), so most answer `charge`;
- an invoice paid out of band (`/pay` with `paid_out_of_band`: paid, never attempted, no
  charge) answers one `payment_record` payment — spec3's type for "payments that occur
  on- or off-Stripe", and what `attach_payment` calls an "Out of Band Payment". Its
  `payment_record` id is derived like the payment's own (`pr_…`), and resolves nowhere:
  the Payment Records API is absent on the real MCP. Unprobed and declared;
- each is the invoice's default payment (`is_default: true`), `status: paid`, created at
  finalization (the default payment "is created when the invoice is finalized", spec3
  `is_default`) and paid at the invoice's `paid_at`, for the invoice's `amount_paid`.

Not derived, declared: the `open` default payment a finalized, unpaid invoice carries on
real Stripe (this world mints no PaymentIntent for invoices, Q-62, so there is no payment to
name), the `canceled` one a voided invoice leaves, and partial payments (this world never
pays an invoice in parts). A `$0` or below-minimum invoice settles with no payment and lists
none, as on Stripe, where nothing is collected.

Ids: `inpay_` in Stripe's 24-character form, its random part a pure function of the
invoice id and the payment's ordinal (`_ids.derived_id`): the same in every fork and under
every seed (Sam's ruling, D-025). Order: newest first by `created`.
"""

from collections.abc import Mapping
from typing import Any

import seahaven

from seahaven_stripe_world import _ids, _json, _time
from seahaven_stripe_world.dispatch.params import Param, ParamSpec
from seahaven_stripe_world.dispatch.resource import page_embedded
from seahaven_stripe_world.dispatch.response import Request
from seahaven_stripe_world.resources import _lookup
from seahaven_stripe_world.serialize.fields import instance_livemode

__all__ = ["INVOICE_PAYMENT_LIST", "derive", "list_payments"]

INVOICE_PAYMENT_LIST = ParamSpec(
    op_id="GetInvoicePayments",
    paginated=True,
    body=(
        Param(name="created", kind="range"),
        Param(name="invoice", kind="id", id_prefixes=("in_",)),
        Param(
            name="payment",
            kind="object",
            shape=(
                Param(name="payment_intent", kind="string", max_length=5_000),
                Param(name="payment_record", kind="string", max_length=5_000),
                Param(
                    name="type",
                    kind="literal",
                    choices=("payment_intent", "payment_record"),
                    required=True,
                ),
            ),
        ),
        Param(name="status", kind="literal", choices=("canceled", "open", "paid")),
    ),
)

_SELECT = (
    "SELECT i.id, i.x_seq, i.created, i.currency, i.amount_paid, i.attempted,"
    " i.status_transitions, i._charge, c.payment_intent AS charge_payment_intent"
    " FROM invoices i LEFT JOIN charges c ON c.id = i._charge"
    " WHERE i.status = 'paid' AND i.amount_paid > 0"
)


def _payment_of(ctx: seahaven.Ctx, row: Mapping[str, Any], created: str) -> dict[str, Any] | None:
    if row["_charge"] is not None:
        if row["charge_payment_intent"] is not None:
            return {"payment_intent": row["charge_payment_intent"], "type": "payment_intent"}
        return {"charge": row["_charge"], "type": "charge"}
    if not row["attempted"]:
        record = _ids.derived_id(ctx, "pr_", timestamp=created, material=f"{row['id']}:0")
        return {"payment_record": record, "type": "payment_record"}
    return None


def derive(ctx: seahaven.Ctx, row: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One invoice row's payments (the `_SELECT` columns), as wire objects."""
    transitions: object = _json.loads(row["status_transitions"])
    stamps = transitions if isinstance(transitions, dict) else {}
    finalized_at = stamps.get("finalized_at")
    created_unix = int(finalized_at) if finalized_at is not None else _time.to_unix(row["created"])
    created = _time.from_unix(created_unix)
    payment = _payment_of(ctx, row, created)
    if payment is None:
        return []
    out_of_band = payment["type"] == "payment_record"
    # Recorded (D-027 cassette d027_invoice_fields): the out-of-band record is made when the
    # invoice is marked paid, and it is not the invoice's default payment (that is the
    # finalization's PaymentIntent, which live then cancels; not derived here, Q-62). The
    # derived id keeps its finalization stamp, so ids published before D-027 are unchanged.
    wire_created = (
        int(stamps["paid_at"])
        if out_of_band and stamps.get("paid_at") is not None
        else created_unix
    )
    return [
        {
            "id": _ids.derived_id(ctx, "inpay_", timestamp=created, material=f"{row['id']}:0"),
            "object": "invoice_payment",
            "amount_paid": row["amount_paid"],
            "amount_requested": row["amount_paid"],
            "created": wire_created,
            "currency": row["currency"],
            "invoice": row["id"],
            "is_default": not out_of_band,
            "livemode": instance_livemode(ctx),
            "payment": payment,
            "status": "paid",
            "status_transitions": {"canceled_at": None, "paid_at": stamps.get("paid_at")},
        }
    ]


def _matches(item: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
    if "status" in params and item["status"] != params["status"]:
        return False
    if "payment" in params:
        wanted = params["payment"]
        payment = item["payment"]
        if payment["type"] != wanted["type"]:
            return False
        key = wanted["type"]
        if key in wanted and payment.get(key) != wanted[key]:
            return False
    if "created" in params:
        created = item["created"]
        for op, bound in params["created"].items():
            limit = _time.to_unix(bound) if isinstance(bound, str) else int(bound)
            if not {
                "gt": created > limit,
                "gte": created >= limit,
                "lt": created < limit,
                "lte": created <= limit,
                "eq": created == limit,
            }[op]:
                return False
    return True


def list_payments(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`GET /v1/invoice_payments`: every derived payment, or one invoice's, newest first."""
    params = req.params
    sql = _SELECT
    binds: list[Any] = []
    if "invoice" in params:
        # A query-side id: an unknown invoice is the 400 `resource_missing` (unprobed for
        # this endpoint; the rule every request-parameter lookup here follows).
        _lookup.require_row(
            ctx, "invoices", "invoice", params["invoice"], param="invoice", status=400
        )
        sql += " AND i.id = ?"
        binds.append(params["invoice"])
    rows = ctx.db.rows(sql, *binds)
    items = [item for row in rows for item in derive(ctx, row) if _matches(item, params)]
    seq = {row["id"]: row["x_seq"] for row in rows}
    items.sort(key=lambda item: (item["created"], seq[item["invoice"]]), reverse=True)
    if req.page is None:
        raise seahaven.WorldBug("GetInvoicePayments bound without a page")
    return page_embedded(items, req.page, url="/v1/invoice_payments", object_name="invoice_payment")
