"""`POST /v1/invoices/create_preview`: the invoice a customer or subscription would be
billed next, computed by the real billing engine and then thrown away (QUIRKS Q-08,
stripe-bench decision D-025).

The method is a dry run. The handler opens a savepoint, drives the same lifecycle code a
real call would — `apply_update` for `subscription_details` on an existing subscription,
`create_subscription` (as `default_incomplete`) for a would-be one, `advance_cycle` for the
next renewal — and reads the first `invoice.created` snapshot that run emitted, which is the
draft exactly as the engine built it (pending items swept, prorations, discounts and tax rates
applied). It then rolls the savepoint back. Nothing the run wrote survives: no rows, no
events, no `counters` bump. Ids minted inside the run come from a private stream
(`_ids.private_stream`), so `ctx.ids` is where it was and the next real create mints the id it
would have minted anyway.

The reshaping is recorded (D-027 cassette d027_invoice_preview): id `upcoming_in_…`, line ids
`il_tmp_…`, status `draft`; `billing_reason: upcoming` for a renewal or an update preview and
`subscription_create` for a would-be subscription; `automatically_finalizes_at` and
`webhooks_delivered_at` null; `ending_balance` the settlement's; an update or creation preview
names `parent.subscription_details.subscription_proration_date`, and its proration lines keep
the `ii_` ids of the pending items the change would write (never listed afterwards). A renewal
preview is stamped at the boundary it bills at. A customer with neither `subscription` nor
`subscription_details.items` is the recorded 400. Unrecorded and declared: the
`invoice_upcoming_none` 404 (a subscription with nothing upcoming) and the references a
creation preview makes to the would-be subscription and items. Scope cuts: `schedule`,
`schedule_details`, `customer_details`, `invoice_items`, `automatic_tax`, `preview_mode`,
`issuer`, `on_behalf_of`, `currency` and the wider `subscription_details` family
(`billing_mode`, `billing_schedules`, `cancel_now`, `resume_at`, item `deleted`/`discounts`/
`price_data`) are not accepted, so they answer `parameter_unknown` rather than being
silently ignored.
"""

from collections.abc import Mapping
from typing import Any

import seahaven

from seahaven_stripe_world import _ids, _json, _time
from seahaven_stripe_world.billing import invoicing, subscription_lifecycle
from seahaven_stripe_world.dispatch.params import Param, ParamSpec
from seahaven_stripe_world.dispatch.response import Request
from seahaven_stripe_world.resources import _lookup
from seahaven_stripe_world.stripe_errors import (
    StripeApiError,
    invalid_request,
    missing_parameter,
)

__all__ = ["INVOICE_CREATE_PREVIEW", "PREVIEW_ID_PREFIX", "create_preview"]

#: spec3 `invoice.id`: a preview's id "will be prefixed with `upcoming_in`".
PREVIEW_ID_PREFIX = "upcoming_"
#: The temporary line-item prefix a preview's lines carry (unprobed; see the module doc).
PREVIEW_LINE_PREFIX = "il_tmp_"

_ITEMS_SHAPE = Param(
    name="",
    kind="object",
    shape=(
        Param(name="id", kind="string", max_length=5_000),
        Param(name="price", kind="id", id_prefixes=("price_",)),
        Param(name="quantity", kind="integer"),
        Param(
            name="tax_rates", kind="array", item=Param(name="", kind="id", id_prefixes=("txr_",))
        ),
    ),
)

_SUBSCRIPTION_DETAILS = Param(
    name="subscription_details",
    kind="object",
    shape=(
        Param(name="billing_cycle_anchor", kind="literal", choices=("now", "unchanged")),
        Param(name="cancel_at", kind="timestamp", unset_with_empty_string=True),
        Param(name="cancel_at_period_end", kind="boolean"),
        Param(
            name="default_tax_rates",
            kind="array",
            item=Param(name="", kind="id", id_prefixes=("txr_",)),
        ),
        Param(name="items", kind="array", item=_ITEMS_SHAPE),
        Param(
            name="proration_behavior",
            kind="literal",
            choices=("always_invoice", "create_prorations", "none"),
        ),
        Param(name="proration_date", kind="timestamp"),
        Param(name="trial_end", kind="int_literal", choices=("now",)),
    ),
)

INVOICE_CREATE_PREVIEW = ParamSpec(
    op_id="PostInvoicesCreatePreview",
    body=(
        Param(name="customer", kind="id", id_prefixes=("cus_",)),
        Param(
            name="discounts",
            kind="array",
            item=Param(
                name="",
                kind="object",
                shape=(Param(name="coupon", kind="string", max_length=5_000, required=True),),
            ),
        ),
        Param(name="subscription", kind="id", id_prefixes=("sub_",)),
        _SUBSCRIPTION_DETAILS,
    ),
)


class _Rollback(Exception):
    """Raised out of the preview's savepoint to roll back everything the dry run wrote,
    carrying the captured draft out with it."""

    def __init__(self, body: dict[str, Any], boundary: str | None, kind: str = "renewal") -> None:
        super().__init__("preview rollback")
        self.body = body
        self.boundary = boundary
        # "renewal" (the next cycle), "update" (a change that invoices at once) or
        # "create" (a would-be subscription's first invoice): the recorded reshaping differs.
        self.kind = kind


def _no_upcoming(customer_id: str) -> StripeApiError:
    # spec3 lists `invoice_upcoming_none` among the error codes; the wording is the
    # long-standing upcoming-invoice refusal, unprobed at the pinned version (declared).
    return invalid_request(
        f"No upcoming invoices for customer: {customer_id}",
        code="invoice_upcoming_none",
        status=404,
    )


def _max_seq(ctx: seahaven.Ctx, table: str) -> int:
    row = ctx.db.one(f"SELECT COALESCE(MAX(x_seq), 0) AS seq FROM {table}")
    return 0 if row is None else int(row["seq"])


def _first_invoice_snapshot(ctx: seahaven.Ctx, after_event_seq: int) -> dict[str, Any] | None:
    """The first `invoice.created` the dry run emitted: the draft as the engine built it,
    before any finalization or payment the same flow went on to do."""
    row = ctx.db.one(
        "SELECT data FROM events WHERE type = 'invoice.created' AND x_seq > ?"
        " ORDER BY x_seq ASC LIMIT 1",
        after_event_seq,
    )
    if row is None:
        return None
    loaded: object = _json.loads(row["data"])
    if not isinstance(loaded, dict):
        raise seahaven.WorldBug("invoice.created event without an object")
    obj = dict(loaded).get("object")
    return dict(obj) if isinstance(obj, dict) else None


def _update_params(
    details: Mapping[str, Any], discounts: list[dict[str, Any]] | None
) -> dict[str, Any]:
    params = {key: value for key, value in details.items() if key != "items" or value}
    if "items" in details:
        params["items"] = [dict(item) for item in details["items"]]
    if discounts is not None:
        params["discounts"] = discounts
    return params


def _cycle(ctx: seahaven.Ctx, sub_id: str, customer_id: str, after_event: int) -> _Rollback:
    """The renewal the subscription bills next: the boundary rolled exactly as the
    frozen-clock walker rolls it, stamped at that boundary."""
    row = _lookup.require_row(ctx, "subscriptions", "subscription", sub_id, param="subscription")
    boundary = subscription_lifecycle._period_end(ctx, sub_id)
    if row["status"] not in subscription_lifecycle.RENEWING_STATUSES or boundary is None:
        raise _no_upcoming(customer_id)
    subscription_lifecycle.advance_cycle(ctx, sub_id)
    body = _first_invoice_snapshot(ctx, after_event)
    if body is None:
        # A deferred cancel fires at the boundary instead of renewing.
        raise _no_upcoming(customer_id)
    return _Rollback(body, boundary)


def _dry_run(
    ctx: seahaven.Ctx,
    *,
    customer_id: str,
    sub_id: str | None,
    details: Mapping[str, Any] | None,
    discounts: list[dict[str, Any]] | None,
) -> _Rollback:
    after_event = _max_seq(ctx, "events")
    if sub_id is not None:
        if details or discounts is not None:
            subscription_lifecycle.apply_update(
                ctx, sub_id, _update_params(details or {}, discounts)
            )
            body = _first_invoice_snapshot(ctx, after_event)
            if body is not None:
                # The update itself invoices (`always_invoice`, `billing_cycle_anchor: now`,
                # a trial conversion): that invoice is the one the change would bill.
                return _Rollback(body, None, "update")
            after_event = _max_seq(ctx, "events")
        return _cycle(ctx, sub_id, customer_id, after_event)
    if details is not None and details.get("items"):
        return _create_preview_subscription(ctx, customer_id, details, discounts, after_event)
    # A customer alone names nothing to preview (recorded, D-027 cassette
    # d027_invoice_preview: 400, no code, no param). `schedule`, `schedule_details.phases`
    # and `invoice_items` are cut here, so they are named but never reach this point.
    raise invalid_request(
        "You must provide at least one of: `subscription`, `schedule`, "
        "`subscription_details.items`, `schedule_details.phases`, `invoice_items`."
    )


def _create_preview_subscription(
    ctx: seahaven.Ctx,
    customer_id: str,
    details: Mapping[str, Any],
    discounts: list[dict[str, Any]] | None,
    after_event: int,
) -> _Rollback:
    """A would-be subscription's first invoice. A preview does not need a payment method,
    so the create runs as `default_incomplete`, which needs none (Q-51)."""
    params: dict[str, Any] = {
        "customer": customer_id,
        "items": [dict(item) for item in details["items"]],
        "metadata": {},
        "payment_behavior": "default_incomplete",
    }
    for key in ("default_tax_rates", "trial_end", "cancel_at", "cancel_at_period_end"):
        if key in details:
            params[key] = details[key]
    if discounts is not None:
        params["discounts"] = discounts
    subscription_lifecycle.create_subscription(ctx, params)
    body = _first_invoice_snapshot(ctx, after_event)
    if body is None:
        raise seahaven.WorldBug("preview: the subscription create emitted no invoice.created")
    return _Rollback(body, None, "create")


def _present(ctx: seahaven.Ctx, done: _Rollback) -> dict[str, Any]:
    """The captured draft, reshaped into a preview (after the rollback)."""
    body = done.body
    preview_id = f"{PREVIEW_ID_PREFIX}{body['id']}"
    body["id"] = preview_id
    # Recorded (D-027 cassette d027_invoice_preview): a renewal and an update preview read
    # `billing_reason: upcoming`; a would-be subscription's keeps `subscription_create`.
    if done.kind != "create":
        body["billing_reason"] = "upcoming"
    if done.boundary is not None:
        # A renewal is created at the boundary it bills at; every instant the draft
        # derived from its creation moves with it.
        delta = _time.to_unix(done.boundary) - int(body["created"])
        for key in ("created", "next_payment_attempt", "due_date"):
            if isinstance(body.get(key), int):
                body[key] += delta
    # Recorded for all three kinds: a preview is never auto-finalized and never delivered,
    # and its ending balance is the settlement's (0 for a customer with no balance).
    body["automatically_finalizes_at"] = None
    body["webhooks_delivered_at"] = None
    body["ending_balance"] = invoicing.settle_customer_balance(
        int(body["total"]), int(body.get("starting_balance") or 0)
    )[1]
    if done.kind in ("update", "create"):
        # Recorded: an update or creation preview names the moment it prorates from.
        parent = body.get("parent")
        sub_details = parent.get("subscription_details") if isinstance(parent, dict) else None
        if isinstance(sub_details, dict):
            sub_details["subscription_proration_date"] = body["created"]
    lines = body.get("lines")
    if isinstance(lines, dict):
        lines["url"] = f"/v1/invoices/{preview_id}/lines"
        for line in lines.get("data", []):
            line["id"] = PREVIEW_LINE_PREFIX + str(line["id"]).removeprefix("il_")
            line["invoice"] = preview_id
    # A proration line keeps the `ii_` id of the pending item the change would write, though
    # the dry run discarded it (recorded: the preview names `ii_` ids that are never listed).
    return body


def create_preview(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`POST /v1/invoices/create_preview`: read-only on the store (see the module doc)."""
    params = req.params
    sub_id = params.get("subscription")
    details = params.get("subscription_details")
    discounts = params.get("discounts")
    customer_id = params.get("customer")
    if sub_id is not None:
        sub_row = _lookup.require_row(
            ctx, "subscriptions", "subscription", sub_id, param="subscription", status=400
        )
        if customer_id is not None:
            _lookup.require_live_row(ctx, "customers", "customer", customer_id, param="customer")
        customer_id = sub_row["customer"]
    elif customer_id is None:
        raise missing_parameter("customer")
    else:
        _lookup.require_live_row(ctx, "customers", "customer", customer_id, param="customer")
    seed = _json.dumps(
        {"at": ctx.clock.iso(), "params": dict(params), "op": "PostInvoicesCreatePreview"}
    )
    try:
        with _ids.private_stream(seed), ctx.db.transaction():
            done = _dry_run(
                ctx, customer_id=customer_id, sub_id=sub_id, details=details, discounts=discounts
            )
            # Raising out of the savepoint is what rolls the dry run back.
            raise done
    except _Rollback as rolled:
        return _present(ctx, rolled)
