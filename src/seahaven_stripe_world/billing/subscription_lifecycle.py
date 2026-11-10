"""The eight-status machine: creation branches, trial end, pause/resume,
cancel, recovery, and the unrouted boundary walkers
(`components/billing_engine.md` §1, Phase 12's reachable surface).

Every refusal spelling here is a live probe at `2026-08-26.dahlia`
(2026-09-20/21) except where a comment says otherwise. Where a recording
corrected the design doc — send-invoice creation leaves the invoice
**draft**, resume *parks* a pending update behind a SetupIntent rather than
activating, `trial_end=now` without a payment method refuses rather than
going `past_due`, and a trial-end cancel stamps reason
`cancellation_requested` — the recording wins and the doc is corrected in
the same phase.

Proration side effects are Phase 14's, landed: item create/update/delete and
the `proration_behavior` family generate the recorded credit/debit pairs
(cassette 01), `billing_cycle_anchor: "now"` truncates and rolls, and
`DELETE` takes `prorate`/`invoice_now`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any

import seahaven

from seahaven_stripe_world import _ids, _json, _seq, _time
from seahaven_stripe_world.billing import invoicing, proration
from seahaven_stripe_world.billing._money import round_half_up
from seahaven_stripe_world.billing.invoicing import DiscountSpec, TaxRateSpec
from seahaven_stripe_world.resources import _lookup, coupons, customers, events, payment_intents
from seahaven_stripe_world.serialize.fields import instance_livemode
from seahaven_stripe_world.stripe_errors import (
    StripeApiError,
    invalid_request,
    missing_parameter,
    resource_missing,
)

__all__ = [
    "TERMINAL_STATUSES",
    "TRANSITIONS",
    "Guard",
    "Transition",
    "advance_cycle",
    "apply_pending_update_on_seti_success",
    "apply_update",
    "cancel_subscription",
    "clear_pending_cancel",
    "create_subscription",
    "discount_ended",
    "expire_incomplete",
    "mark_overdue",
    "on_invoice_paid",
    "resume_subscription",
    "transition",
    "trial_end_now",
]

TERMINAL_STATUSES = ("canceled", "incomplete_expired")

#: The guard column of `TRANSITIONS`: the §1 table's predicate, named —
#: evaluated at the call site, never here (the lookup is pure data).
Guard = str


@dataclass(frozen=True)
class Transition:
    """One row of the §1 state machine: the source status, the trigger, the
    guard's name, and the target. The side effects and events live in the
    transition functions themselves; this table is the map they answer to."""

    source: str
    trigger: str
    guard: Guard
    target: str


#: `billing_engine.md` §1 as data. The source `"(new)"` marks a creation
#: row (§1's creation table). The dunning-driven rows out of `past_due`
#: (`retry_failed`, `schedule_exhausted`) are declared ahead of their
#: walkers — Phase 14's dunning module drives them; §1 is the authority for
#: the whole table, not only the implemented slice.
TRANSITIONS: frozenset[Transition] = frozenset(
    {
        # creation (§1 "Creation")
        Transition("(new)", "create", "trial", "trialing"),
        Transition("(new)", "create", "first_invoice_total_le_0", "active"),
        Transition("(new)", "create", "send_invoice", "active"),
        Transition("(new)", "create", "charge_succeeds", "active"),
        Transition("(new)", "create", "allow_incomplete+charge_fails", "incomplete"),
        Transition(
            "(new)", "create", "default_incomplete+payment_required_unconfirmed", "incomplete"
        ),
        # out of incomplete
        Transition("incomplete", "invoice_paid", "latest_invoice_paid", "active"),
        Transition("incomplete", "incomplete_expiry", "23h_elapsed", "incomplete_expired"),
        # out of trialing
        Transition("trialing", "trial_end", "payment_method_present", "active"),
        # §1's "active (or past_due if the post-trial charge fails)"
        Transition("trialing", "trial_end", "payment_method_present+charge_fails", "past_due"),
        Transition("trialing", "trial_end", "missing_payment_method=pause", "paused"),
        Transition("trialing", "trial_end", "missing_payment_method=cancel", "canceled"),
        Transition("trialing", "trial_will_end", "fixture_only", "trialing"),
        # out of paused
        Transition("paused", "resume_confirmed", "parked_update", "active"),
        # out of active
        Transition("active", "cycle_boundary", "", "active"),
        Transition("active", "cycle_boundary", "cancel_at_period_end", "canceled"),
        # §1's status-preserving update rows
        Transition("active", "update", "proration_behavior=create_prorations", "active"),
        Transition("active", "update", "proration_behavior=always_invoice", "active"),
        Transition("active", "update", "proration_behavior=none", "active"),
        Transition("active", "update", "billing_cycle_anchor=now", "active"),
        Transition("active", "update", "cancel_at_period_end", "active"),
        # The conversion edge (probed, Phase 12 CR round 3/4's trail; §1's
        # correction below)
        Transition("active", "update", "trial_end_future", "trialing"),
        Transition("active", "cycle_invoice_failed", "charge_automatically", "past_due"),
        Transition("active", "due_date_passed", "send_invoice", "past_due"),
        Transition("active", "cancel", "immediate", "canceled"),
        # out of past_due (dunning's walkers: Phase 14)
        Transition("past_due", "invoice_paid", "latest_invoice_paid", "active"),
        Transition("past_due", "retry_failed", "attempt_count_lt_max", "past_due"),
        Transition("past_due", "schedule_exhausted", "end_behavior=cancel", "canceled"),
        Transition("past_due", "schedule_exhausted", "end_behavior=mark_unpaid", "unpaid"),
        Transition("past_due", "schedule_exhausted", "end_behavior=leave_past_due", "past_due"),
        # out of unpaid
        Transition("unpaid", "invoice_paid", "latest_invoice_paid", "active"),
        Transition("unpaid", "cycle_boundary", "", "unpaid"),
    }
)


def transition(state: str, trigger: str, guard: Guard) -> Transition | None:
    """The transition table as a pure lookup (`billing_engine.md` §1 is this
    function's data). None when no such row exists — including anything out
    of a terminal state, which the terminal-edge test asserts row by row."""
    for row in TRANSITIONS:
        if (row.source, row.trigger, row.guard) == (state, trigger, guard):
            return row
    return None


#: Recorded verbatim: the no-payment-method refusal that gates charge-automatically
#: creation and the default trial-end path. 400, `resource_missing`, no `param`. The
#: trailing docs link is the newest recording's (D-027 cassette
#: q51_default_incomplete_no_card, 2026-11-10); the Phase 12 recording (cassette 12) named
#: `stripe.com/docs/billing/subscriptions/payment-methods-setting#payment-method-priority`
#: for the same request, a declared difference scoped to that cassette.
_NO_PAYMENT_METHOD = (
    "This customer has no attached payment source or default payment method. "
    "Please consider adding a default payment method. For more information, visit "
    "https://docs.stripe.com/billing/invoices/subscription#collect-payment."
)

_CANCELED_FIELDS = "A canceled subscription can only update its cancellation_details and metadata."

_TRIAL_FROM_PLAN_CONFLICT = (
    "You cannot set `trial_end` or `trial_period_days` when `trial_from_plan=true`."
)

_DEFAULT_TRIAL_SETTINGS: dict[str, Any] = {
    "end_behavior": {"missing_payment_method": "create_invoice"}
}

_DEFAULT_INVOICE_SETTINGS: dict[str, Any] = {
    "account_tax_ids": None,
    "custom_fields": None,
    "description": None,
    "footer": None,
    "issuer": {"type": "self"},
}


def _load_dict(text: str | None) -> dict[str, Any]:
    loaded: object = _json.loads(text)
    return loaded if isinstance(loaded, dict) else {}


def _load_list(text: str | None) -> list[Any]:
    loaded: object = _json.loads(text)
    return loaded if isinstance(loaded, list) else []


_DEFAULT_PAYMENT_SETTINGS: dict[str, Any] = {
    "payment_method_options": None,
    "payment_method_types": None,
    "save_default_payment_method": "off",
}


def _re_read(ctx: seahaven.Ctx, id_: str) -> dict[str, Any]:
    return _lookup.require_row(ctx, "subscriptions", "subscription", id_, param="id")


def _serialize(ctx: seahaven.Ctx, row: Mapping[str, Any]) -> dict[str, Any]:
    # Function-level: resources.subscriptions imports this module for its
    # handlers, so the serializer can only be reached from inside a call.
    from seahaven_stripe_world.resources import subscriptions

    return subscriptions.serialize(ctx, row)


def _items_of(ctx: seahaven.Ctx, sub_id: str) -> list[dict[str, Any]]:
    return ctx.db.rows(
        "SELECT * FROM subscription_items WHERE subscription = ? ORDER BY x_seq ASC", sub_id
    )


def _period_start(ctx: seahaven.Ctx, sub_id: str) -> str | None:
    """The earliest item period start, or None on the spec-blessed itemless
    subscription (`spec3.json` on the item delete: "Removing a subscription
    item from a subscription will not cancel the subscription") — routed
    callers must answer a Stripe-shaped outcome, never an INTERNAL, so the
    None is theirs to handle gracefully."""
    row = ctx.db.one(
        "SELECT MIN(current_period_start) AS start FROM subscription_items WHERE subscription = ?",
        sub_id,
    )
    return None if row is None else row["start"]


def _period_end(ctx: seahaven.Ctx, sub_id: str) -> str | None:
    """The earliest item period end — None on an itemless subscription (see
    `_period_start`). The unrouted walkers refuse the None explicitly
    instead (an authoring fault, not stored state a caller can reach)."""
    row = ctx.db.one(
        "SELECT MIN(current_period_end) AS end FROM subscription_items WHERE subscription = ?",
        sub_id,
    )
    return None if row is None else row["end"]


def _price_of(ctx: seahaven.Ctx, price_id: str) -> dict[str, Any]:
    return _lookup.require_live_row(ctx, "prices", "price", price_id, param="price")


def _interval_of(price_row: Mapping[str, Any]) -> tuple[str, int]:
    recurring = _load_dict(price_row["recurring"])
    return str(recurring.get("interval", "month")), int(recurring.get("interval_count", 1))


def _resolve_pm(
    ctx: seahaven.Ctx, sub_row: Mapping[str, Any] | None, customer_id: str
) -> dict[str, Any] | None:
    pm_id = sub_row["default_payment_method"] if sub_row is not None else None
    if pm_id is None:
        customer = _lookup.require_row(ctx, "customers", "customer", customer_id, param="customer")
        settings = _load_dict(customer["invoice_settings"])
        pm_id = settings.get("default_payment_method")
    if pm_id is None:
        return None
    return _lookup.require_live_row(
        ctx, "payment_methods", "PaymentMethod", pm_id, param="payment_method"
    )


def _add_missing_discount_entries(totals: invoicing.Totals, entries: list[dict[str, Any]]) -> None:
    """Add the amount-0 entries for discounts `compute_totals` has not already named (it
    names every invoice-scope discount it applied, 0 included, since D-027)."""
    named = {entry["discount"] for entry in totals.total_discount_amounts}
    totals.total_discount_amounts.extend(e for e in entries if e["discount"] not in named)


def _refuse_no_payment_method() -> None:
    raise invalid_request(_NO_PAYMENT_METHOD, code="resource_missing", status=400)


# --- creation -----------------------------------------------------------------------


def _resolve_discounts(
    ctx: seahaven.Ctx,
    discounts_param: list[dict[str, str]],
    *,
    customer_id: str | None = None,
    park_once: bool = False,
) -> tuple[list[DiscountSpec], list[dict[str, Any]]]:
    """The `discounts[]` parameter -> (invoice-scope specs, persisted
    subscription-level discount objects).

    A `duration=once` coupon applies to the first PAID invoice: on a
    no-trial create that is the create invoice itself, so nothing persists
    and `subscription.discounts` reads `[]` (recorded, Phase 12); on a
    trialing create the $0 trial invoice pays nothing, so the once-coupon
    parks on the row and is consumed at the trial-end invoice
    (probed, Phase 12 CR round 4's trail) — unless the create sweeps a
    pending item, whose invoice consumes it as a no-trial create's does
    (`park_once=False`, `create_subscription`'s `trial_bills_items`; probed
    via the Stripe MCP, 2026-10-16). `forever`/`repeating` persist either
    way. The stored object is the full inline discount (`_discount_object`).

    Every entry mints a new discount (`_mint_discount`); an update re-sending
    a coupon the subscription already carries does not (`_updated_discounts`)."""
    now = ctx.clock.iso()
    specs: list[DiscountSpec] = []
    persisted: list[dict[str, Any]] = []
    for index, entry in enumerate(discounts_param):
        if entry.get("discount") is not None:
            # A create carries no discount yet: a redeemed discount must already be attached
            # to the subscription being changed (docs, "Stackable coupons": "Redeemed
            # discounts must already be attached to the customer or subscription").
            raise resource_missing(
                "discount", entry["discount"], param=f"discounts[{index}][discount]", status=400
            )
        coupon, promo = _entry_source(ctx, entry, index, customer_id=customer_id, updating=False)
        spec = _mint_discount(ctx, coupon, now, promotion_code=promo)
        specs.append(spec)
        if coupon["duration"] != "once" or park_once:
            persisted.append(_discount_object(spec))
    return specs, persisted


def _updated_discounts(
    ctx: seahaven.Ctx, row: Mapping[str, Any], discounts_param: list[dict[str, str]]
) -> list[dict[str, Any]]:
    """An update's `discounts[]` -> the subscription's new stored discount
    objects, the list replaced in the parameter's order (an omitted coupon's
    discount is dropped).

    An entry for a coupon the subscription already carries a live discount
    from keeps that stored object unchanged — same `di_`, `start` and `end` —
    counts no redemption and is not refused, even when the coupon is now used
    up (probed via the Stripe MCP, 2026-10-16) or past its `redeem_by`
    (unprobed); a deleted coupon still answers "No such coupon" (unprobed).
    Only a coupon the subscription does not carry mints a new discount
    (`_mint_discount`). Each entry keeps at most one carried discount, so a
    coupon listed twice keeps its discount and mints a second, as a create
    mints one per entry (unprobed). Every minted discount parks on the row,
    once-coupons included (probed, Phase 12 CR round 5): the next invoice
    that pays consumes the once ones."""
    now = ctx.clock.iso()
    unclaimed = [
        discount for discount in _load_list(row["discounts"]) if not discount_ended(discount, now)
    ]
    updated: list[dict[str, Any]] = []
    for index, entry in enumerate(discounts_param):
        if entry.get("discount") is not None:
            # Q-18's sibling: keep a discount the subscription carries by its id.
            kept = _claim_carried(unclaimed, lambda d, want=entry["discount"]: d.get("id") == want)
            if kept is None:
                raise resource_missing(
                    "discount", entry["discount"], param=f"discounts[{index}][discount]", status=400
                )
            updated.append(kept)
            continue
        if entry.get("promotion_code") is not None and entry.get("coupon") is None:
            # A code the subscription already redeemed keeps its discount uncounted and
            # unchecked, even once the code is used up (as a re-sent coupon does).
            kept = _claim_carried(
                unclaimed, lambda d, want=entry["promotion_code"]: d.get("promotion_code") == want
            )
            if kept is not None:
                updated.append(kept)
                continue
        coupon, promo = _entry_source(ctx, entry, index, customer_id=row["customer"], updating=True)
        if promo is not None:
            kept = None
        else:
            kept = _claim_carried(
                unclaimed,
                lambda d, want=coupon["id"]: _coupon_of(d) == want and not d.get("promotion_code"),
            )
        updated.append(
            kept
            if kept is not None
            else _discount_object(_mint_discount(ctx, coupon, now, promotion_code=promo))
        )
    return updated


def _claim_carried(unclaimed: list[Any], matches: Any) -> dict[str, Any] | None:
    """Take the first of `unclaimed` that `matches` off the list."""
    for position, discount in enumerate(unclaimed):
        if isinstance(discount, dict) and matches(discount):
            return unclaimed.pop(position)
    return None


def _entry_coupon(ctx: seahaven.Ctx, entry: Mapping[str, str], index: int) -> dict[str, Any]:
    """The live coupon the `discounts[index]` entry names."""
    return _lookup.require_live_row(
        ctx, "coupons", "coupon", entry["coupon"], param=f"discounts[{index}][coupon]"
    )


def _entry_source(
    ctx: seahaven.Ctx,
    entry: Mapping[str, str],
    index: int,
    *,
    customer_id: str | None,
    updating: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The coupon a `discounts[index]` entry redeems, and the promotion code it came through.

    An entry names exactly one of `coupon` or `promotion_code` (a `discount` entry is the
    caller's to handle). A promotion code redeems its coupon after the code's own checks
    (`refuse_unredeemable_promotion_code`)."""
    named = [key for key in ("coupon", "promotion_code") if entry.get(key) is not None]
    if len(named) > 1:
        # Stripe's mutually-exclusive wording (the coupon create's probed spelling).
        raise invalid_request(
            "You may only specify one of these parameters: coupon, promotion_code.",
            param=f"discounts[{index}]",
        )
    if not named:
        raise missing_parameter(f"discounts[{index}][coupon]")
    if named[0] == "coupon":
        return _entry_coupon(ctx, entry, index), None
    param = f"discounts[{index}][promotion_code]"
    promo = _lookup.require_row(
        ctx, "promotion_codes", "promotion code", entry["promotion_code"], param=param, status=400
    )
    refuse_unredeemable_promotion_code(
        ctx, promo, customer_id=customer_id, updating=updating, param=param
    )
    coupon = _lookup.require_live_row(ctx, "coupons", "coupon", promo["coupon"], param=param)
    return coupon, promo


def refuse_unredeemable_promotion_code(
    ctx: seahaven.Ctx,
    promo: Mapping[str, Any],
    *,
    customer_id: str | None,
    updating: bool,
    param: str,
) -> None:
    """Q-18: the documented redemption checks of a promotion code
    (https://docs.stripe.com/billing/subscriptions/coupons#promotion-codes): it must be active
    and not past `expires_at` or its `max_redemptions`; a customer-restricted code redeems
    only for that customer; a `first_time_transaction` code only for a customer with no
    PaymentIntent, charge or subscription yet; and a code with an amount restriction never on a
    subscription update. `minimum_amount` itself is not checked on a create (the docs check it
    against the initial payment, which is not computed yet here). Every message is UNVERIFIED
    (no recording), worded on the coupon refusals' probed pattern."""
    code = promo["code"]
    now = ctx.clock.iso()
    if not promo["active"]:
        # Recorded (D-027 cassette d027_d025_refusals): no code, `param: promotion_code`.
        raise invalid_request("This promotion code is inactive.", param="promotion_code")
    if promo["expires_at"] is not None and promo["expires_at"] <= now:
        raise invalid_request(
            f"Promotion code {code} is expired and cannot be applied.", param=param
        )
    if promo["max_redemptions"] is not None and promo["times_redeemed"] >= promo["max_redemptions"]:
        raise invalid_request(
            f"Promotion code {code} is used up and cannot be applied.", param=param
        )
    if promo["customer"] is not None and promo["customer"] != customer_id:
        raise invalid_request(
            f"Promotion code {code} cannot be redeemed by this customer.", param=param
        )
    restrictions = _load_dict(promo["restrictions"])
    if restrictions.get("first_time_transaction") and any(
        ctx.db.one(f"SELECT 1 FROM {table} WHERE customer = ? LIMIT 1", customer_id)
        for table in ("payment_intents", "charges", "subscriptions")
    ):
        raise invalid_request(
            f"Promotion code {code} is only valid for a customer's first transaction.",
            param=param,
        )
    if updating and (
        restrictions.get("minimum_amount") is not None or restrictions.get("currency_options")
    ):
        raise invalid_request(
            f"Promotion code {code} has an amount restriction and cannot be applied "
            "when updating a subscription.",
            param=param,
        )


def _coupon_of(discount: object) -> str | None:
    """The coupon a stored discount object was minted from."""
    if not isinstance(discount, dict):
        return None
    source = discount.get("source")
    source = source if isinstance(source, dict) else _load_dict(source)
    coupon_id = source.get("coupon")
    return None if coupon_id is None else str(coupon_id)


def _mint_discount(
    ctx: seahaven.Ctx,
    coupon: Mapping[str, Any],
    now: str,
    *,
    promotion_code: Mapping[str, Any] | None = None,
) -> DiscountSpec:
    """A new discount from `coupon` starting `now`, which is one redemption
    of it (`coupons.redeem`), refused first when the coupon is no longer
    valid. A `repeating` discount ends `duration_in_months` calendar months
    after it starts (probed via the Stripe MCP, 2026-10-16), the day clamped
    as a billing month's is (unprobed;
    https://github.com/Kiln-AI/stripe_world/issues/13)."""
    _refuse_unredeemable(coupon, now)
    coupons.redeem(ctx, coupon["id"])
    if promotion_code is not None:
        # The code counts the redemption too; at its cap it goes permanently inactive (docs,
        # "if a promotion code reaches its `max_redemptions` ... it becomes permanently
        # inactive").
        ctx.db.execute(
            "UPDATE promotion_codes SET times_redeemed = times_redeemed + 1,"
            " active = CASE WHEN max_redemptions IS NOT NULL"
            " AND times_redeemed + 1 >= max_redemptions THEN 0 ELSE active END WHERE id = ?",
            promotion_code["id"],
        )
    end = (
        invoicing.add_interval(now, interval="month", interval_count=coupon["duration_in_months"])
        if coupon["duration"] == "repeating"
        else None
    )
    return DiscountSpec(
        discount_id=_ids.stripe_id(ctx, "di_", timestamp=now),
        coupon_id=coupon["id"],
        amount_off=coupon["amount_off"],
        percent_off=Fraction(coupon["percent_off"]) if coupon["percent_off"] else None,
        start=now,
        end=end,
        promotion_code=None if promotion_code is None else promotion_code["id"],
    )


def _refuse_unredeemable(coupon: Mapping[str, Any], now: str) -> None:
    """The refusals of a coupon past its `redeem_by` or redeemed
    `max_redemptions` times (a deleted one is already missing). Both message
    spellings are probed via the Stripe MCP (2026-10-16), which answers the
    message alone, so the error's type, HTTP status, `param` and its
    `coupon_expired` code (from the billing engine's error table) are
    unprobed."""
    if coupon["redeem_by"] is not None and coupon["redeem_by"] <= now:
        raise invalid_request(
            f"Coupon {coupon['id']} is expired and cannot be applied.", code="coupon_expired"
        )
    if (
        coupon["max_redemptions"] is not None
        and coupon["times_redeemed"] >= coupon["max_redemptions"]
    ):
        raise invalid_request(
            f"Coupon {coupon['id']} is used up and cannot be applied.", code="coupon_expired"
        )


def _discount_object(spec: DiscountSpec) -> dict[str, Any]:
    """The inline discount a subscription or invoice stores (`data_model.md`
    §6 — no discounts table; emitted as its `di_` id), its window in Unix
    seconds as JSON holds instants (§10): `end` null for `once`/`forever`."""
    stored: dict[str, Any] = {
        "id": spec.discount_id,
        "object": "discount",
        "source": {"type": "coupon", "coupon": spec.coupon_id},
        "start": _time.to_unix(spec.start),
        "end": None if spec.end is None else _time.to_unix(spec.end),
    }
    if spec.promotion_code is not None:
        # Only a code-redeemed discount carries the key, so stored coupon discounts keep
        # their bytes (Q-18).
        stored["promotion_code"] = spec.promotion_code
    return stored


def _tax_specs(ctx: seahaven.Ctx, tax_rate_ids: Sequence[str]) -> list[TaxRateSpec]:
    specs = []
    for index, tax_rate_id in enumerate(tax_rate_ids):
        row = _lookup.require_live_row(
            ctx, "tax_rates", "tax_rate", tax_rate_id, param=f"default_tax_rates[{index}]"
        )
        specs.append(
            TaxRateSpec(
                tax_rate_id=row["id"],
                percentage=Fraction(row["percentage"]),
                inclusive=bool(row["inclusive"]),
            )
        )
    return specs


def create_subscription(ctx: seahaven.Ctx, params: dict[str, Any]) -> dict[str, Any]:
    """`POST /v1/subscriptions`: the probed creation branches. Raises leave
    no rows (Seahaven's per-call transaction rolls the whole attempt back),
    which is exactly the recorded `error_if_incomplete` behavior."""
    now = ctx.clock.iso()
    # Recorded (Phase 12): an unknown customer is the 404 a path id earns,
    # not the 400 a request parameter usually gets.
    customer = _lookup.require_live_row(
        ctx, "customers", "customer", params["customer"], param="customer", status=404
    )
    payment_behavior = params.get("payment_behavior", "allow_incomplete")
    if payment_behavior == "pending_if_incomplete":
        # Recorded verbatim: update-only value, refused at create.
        raise invalid_request(
            "Setting `payment_behavior` to `pending_if_incomplete` has no effect "
            "when creating a subscription.",
            param="payment_behavior",
        )

    items_param = params["items"]
    price_rows: list[dict[str, Any]] = []
    for index, item in enumerate(items_param):
        price_rows.append(
            _lookup.require_live_row(
                ctx, "prices", "price", item["price"], param=f"items[{index}][price]"
            )
        )
    seen: list[str] = []
    for price_row in price_rows:
        if price_row["id"] in seen:
            # Recorded verbatim, including the legacy `param: "plan"`.
            raise invalid_request(
                "Cannot create a Subscription with multiple Subscription Items with "
                f"the same Price: {price_row['id']}",
                param="plan",
            )
        seen.append(price_row["id"])
        for other_index, other in enumerate(price_rows):
            if other["currency"] != price_row["currency"]:
                # Probed verbatim (fresh customer, mixed items): the
                # message names the OTHER item's currency and the refusal
                # points at that item's `items[N][price]`.
                raise invalid_request(
                    _CREATE_MIXED_CURRENCY.format(
                        price_currency=other["currency"],
                        subscription_currency=price_row["currency"],
                    ),
                    param=f"items[{other_index}][price]",
                )

    collection_method = params.get("collection_method", "charge_automatically")
    days_until_due = params.get("days_until_due")
    if days_until_due is not None and collection_method != "send_invoice":
        raise invalid_request(
            "You can only specify 'days_until_due' if invoice collection method is 'send_invoice'."
        )
    if collection_method == "send_invoice" and days_until_due is None:
        raise invalid_request(
            # Probed verbatim (Phase 12, uncommitted probe trail).
            "If invoice collection method is 'send_invoice', you must specify 'days_until_due'."
        )

    trial_end = _resolve_trial_end(ctx, params, price_rows, now)
    currency = price_rows[0]["currency"]

    # The payment-method gate: charge_automatically with no trial demands a
    # resolvable method before anything is written (recorded 400). Only an
    # explicit `default_payment_method` parameter is ever STORED on the row
    # (recorded: the customer's own default resolves the charge but the
    # subscription's field stays null).
    default_pm = params.get("default_payment_method")
    if default_pm is not None:
        _lookup.require_customer_payment_method(
            ctx, default_pm, customer["id"], param="default_payment_method"
        )
    # Q-51: `default_incomplete` creates the subscription `incomplete` with an open,
    # unattempted first invoice even with no card (recorded, D-027 cassette
    # q51_default_incomplete_no_card); the default and `error_if_incomplete` still refuse.
    needs_pm = (
        collection_method == "charge_automatically"
        and payment_behavior != "default_incomplete"
        and trial_end is None
        and default_pm is None
        and _resolve_pm(ctx, None, customer["id"]) is None
    )
    if needs_pm:
        _refuse_no_payment_method()

    # A trial create that sweeps a pending item bills it on a paid first
    # invoice, so its coupons apply there exactly as on a paid create's
    # first invoice, a once-coupon consumed with it rather than parked for
    # the trial end (probed via the Stripe MCP, 2026-10-16;
    # https://github.com/Kiln-AI/stripe_world/issues/14).
    trial_bills_items = trial_end is not None and bool(
        invoicing.subscription_pending_items(
            ctx, customer_id=customer["id"], subscription_id=None, currency=currency
        )
    )
    discount_specs, persisted_discounts = _resolve_discounts(
        ctx,
        params.get("discounts", []),
        customer_id=customer["id"],
        park_once=trial_end is not None and not trial_bills_items,
    )
    tax_specs = _tax_specs(ctx, params.get("default_tax_rates", []))

    cancel_requested = bool(_cancel_requested(params))
    # The row, with a provisional status the invoice outcome settles.
    sub_id = _ids.stripe_id(ctx, "sub_", timestamp=now)
    cols: dict[str, Any] = {
        "id": sub_id,
        "x_seq": _seq.next_seq(ctx, "subscriptions"),
        "created": now,
        "billing_cycle_anchor": trial_end or now,
        "billing_schedules": "[]",
        "cancel_at": params.get("cancel_at"),
        "cancel_at_period_end": int(params.get("cancel_at_period_end", False)),
        # A cancel scheduled at creation carries the update's shape: the
        # request's instant and reason (probed via the Stripe MCP,
        # 2026-10-17, for `cancel_at_period_end: true`; a `cancel_at`
        # instant at create is unprobed).
        "canceled_at": now if cancel_requested else None,
        "cancellation_details": _json.dumps(
            {
                "comment": None,
                "feedback": None,
                "feedback_option": None,
                "reason": "cancellation_requested" if cancel_requested else None,
            }
        ),
        "collection_method": collection_method,
        "currency": currency,
        "customer": customer["id"],
        "days_until_due": days_until_due,
        "default_payment_method": default_pm,
        "default_tax_rates": _json.dumps(list(params.get("default_tax_rates", []))),
        "description": params.get("description"),
        "discounts": _json.dumps(persisted_discounts),
        "billing_thresholds": (
            None
            if params.get("billing_thresholds") is None
            else _json.dumps(dict(params["billing_thresholds"]))
        ),
        "invoice_settings": _json.dumps(_DEFAULT_INVOICE_SETTINGS),
        "metadata": _json.dumps(dict(params.get("metadata") or {})),
        "payment_settings": _json.dumps(
            {**_DEFAULT_PAYMENT_SETTINGS, **dict(params.get("payment_settings") or {})}
        ),
        "start_date": now,
        "status": "active",
        "trial_settings": _json.dumps(_canonical_trial_settings(params.get("trial_settings"))),
        "pending_invoice_item_interval": (
            None
            if params.get("pending_invoice_item_interval") is None
            else _json.dumps(params["pending_invoice_item_interval"])
        ),
        "trial_end": trial_end,
        # both-or-neither, per the DDL's CHECK: a trial's start is now
        "trial_start": now if trial_end is not None else None,
    }
    _insert_row(ctx, "subscriptions", cols)

    for index, item in enumerate(items_param):
        price_row = price_rows[index]
        interval, interval_count = _interval_of(price_row)
        period_start = now
        period_end = (
            trial_end
            if trial_end is not None
            else invoicing.add_interval(now, interval=interval, interval_count=interval_count)
        )
        _insert_row(
            ctx,
            "subscription_items",
            {
                "id": _ids.stripe_id(ctx, "si_", timestamp=now),
                "x_seq": _seq.next_seq(ctx, "subscription_items"),
                "created": now,
                "current_period_start": period_start,
                "current_period_end": period_end,
                "price": price_row["id"],
                "quantity": _default_quantity(item.get("quantity"), price_row),
                "subscription": sub_id,
                "tax_rates": _json.dumps(list(item.get("tax_rates", []))),
            },
        )
    if params.get("cancel_at_period_end") and "cancel_at" not in params:
        # The flag's instant is the first period's end, as on update (probed
        # via the Stripe MCP, 2026-10-17; where an explicit `cancel_at` wins
        # too); the period exists only once the items do.
        ctx.db.execute(
            "UPDATE subscriptions SET cancel_at = ? WHERE id = ?", _period_end(ctx, sub_id), sub_id
        )

    sub_row = _re_read(ctx, sub_id)
    if trial_end is not None:
        if trial_bills_items:
            # The swept items bill on the trial's first invoice beside its
            # $0 trial lines, discounted as a paid create's first invoice is
            # (probed via the Stripe MCP, 2026-10-16; see `trial_bills_items`
            # above).
            invoice = _cycle_invoice(
                ctx,
                sub_row,
                billing_reason="subscription_create",
                auto_advance=False,
                finalize=True,
                trial=True,
                discount_specs=discount_specs,
                tax_specs=tax_specs,
            )
        else:
            # Recorded (Phase 12 probe): the trialing subscription's first
            # invoice exists — a paid $0 `subscription_create` invoice whose
            # line is `Free trial for 1 x <product>` over `[start,
            # trial_end)`. The $0 trial invoice bills nothing to discount: a
            # parked once-coupon waits for the first PAID invoice (probed,
            # round 4's trail), and every coupon nets 0 on the $0 lines. The
            # invoice still carries the discount (probed, round 5's trail
            # invoice): the `discounts` column lists it and
            # `total_discount_amounts` marks it at 0, and so does every
            # line's `discount_amounts` and `pretax_credit_amounts` (probed
            # via the Stripe MCP, 2026-10-16, on the trial line of a create
            # that sweeps an item).
            invoice = _cycle_invoice(
                ctx,
                sub_row,
                billing_reason="subscription_create",
                auto_advance=False,
                finalize=True,
                trial=True,
                discount_specs=discount_specs,
                zero_total_discounts=[
                    {"amount": 0, "discount": spec.discount_id} for spec in discount_specs
                ],
            )
        # The invoice is collected like a paid create's first invoice —
        # charged automatically, or left open for a send_invoice customer to
        # pay — while the trial stands either way (probed via the Stripe MCP,
        # 2026-10-16, charged; the send_invoice case is unprobed). Unlike a
        # paid create, a failed charge (unprobed) never answers per
        # `payment_behavior`: the trial is the subscription's state, not the
        # charge (declared in `allowed_differences.py`). The $0 invoice pays
        # at once, as recorded.
        if collection_method != "send_invoice" or invoice["amount_due"] == 0:
            invoicing.pay_invoice(ctx, invoice["id"], sub_row=sub_row)
        _set_latest_invoice(ctx, sub_id, invoice["id"])
        _set_status(ctx, sub_id, "trialing")
        if _resolve_pm(ctx, sub_row, customer["id"]) is None:
            # Recorded (Phase 12): a trial the customer has no method to pay
            # mints the add-a-payment-method SetupIntent immediately — the
            # pause and resume bodies expose this same id.
            seti_id = _mint_resume_setup_intent(ctx, sub_row)
            ctx.db.execute(
                "UPDATE subscriptions SET pending_setup_intent = ? WHERE id = ?",
                seti_id,
                sub_id,
            )
    elif collection_method == "send_invoice":
        # Recorded: the first send_invoice invoice stays DRAFT with the
        # auto-advance window ahead of it — activation does not wait on it.
        invoice = _cycle_invoice(
            ctx,
            sub_row,
            billing_reason="subscription_create",
            auto_advance=True,
            finalize=False,
            discount_specs=discount_specs,
            tax_specs=tax_specs,
        )
        _set_latest_invoice(ctx, sub_id, invoice["id"])
        _set_status(ctx, sub_id, "active")
    else:
        _charge_first_invoice(
            ctx,
            sub_row,
            payment_behavior=payment_behavior,
            discount_specs=discount_specs,
            tax_specs=tax_specs,
        )

    body = _serialize(ctx, _re_read(ctx, sub_id))
    # Created last, after every row the change wrote (the emission rule) —
    # the snapshot carries `latest_invoice` set.
    events.emit_event(ctx, type="customer.subscription.created", obj=body)
    return body


def _resolve_trial_end(
    ctx: seahaven.Ctx,
    params: Mapping[str, Any],
    price_rows: list[dict[str, Any]],
    now: str,
) -> str | None:
    """`trial_end` / `trial_period_days` / `trial_from_plan` -> the trial's
    end instant, with the two recorded refusals (the past timestamp; the
    from-plan conflict)."""
    trial_from_plan = params.get("trial_from_plan") is True
    if ("trial_end" in params or "trial_period_days" in params) and trial_from_plan:
        # Recorded verbatim (Phase 12): the message alone, no `param`.
        raise invalid_request(_TRIAL_FROM_PLAN_CONFLICT)
    if "trial_end" in params:
        value = params["trial_end"]
        if value == "now":
            # A zero-length trial collapses to no trial (probed, Phase 12
            # CR round 3: 200, `status: active`, null trial stamps, anchor
            # = created, item period `[now, +1 interval)`). Returning `now`
            # instead would build a zero-length item period the schema's
            # CHECK forbids — an Internal on a legal parameter.
            return None
        end = _time.from_unix(int(value))
        if end <= now:
            raise invalid_request(
                "The parameter `trial_end` expects a unix timestamp representing a "
                f"date and time in the future. You specified the value `{value}` which "
                "is in the past.",
                param="trial_end",
            )
        return end
    days: int | None = None
    if trial_from_plan:
        for price_row in price_rows:
            recurring = _load_dict(price_row["recurring"])
            if recurring.get("trial_period_days"):
                days = int(recurring["trial_period_days"])
                break
    elif "trial_period_days" in params:
        days = int(params["trial_period_days"])
    if not days:
        return None
    return _time.from_unix(_time.to_unix(now) + days * 86_400)


def _canonical_trial_settings(value: Mapping[str, Any] | None) -> dict[str, Any]:
    if not value:
        return _DEFAULT_TRIAL_SETTINGS
    end_behavior = dict(value.get("end_behavior") or {})
    return {
        "end_behavior": {
            "missing_payment_method": end_behavior.get("missing_payment_method", "create_invoice")
        }
    }


#: Probed verbatim (Phase 12 CR probes, 2026-09-21 — an uncommitted probe
#: trail; the next cassette re-record binds these steps properly): the refusal an item
#: addition earns when the subscription already bills that price — the same
#: message on /v1/subscription_items and on a sub-update `items[]` entry,
#: `param: "plan"`, both ids interpolated.
_ITEM_DUPLICATE_PRICE = (
    "A new item with Price {price} can't be added to this Subscription because an "
    "existing Subscription Item {item} is already using that Price. If you want to "
    "update the existing item (e.g., to adjust the quantity), pass the existing "
    "Subscription Item's `id` in your update request: "
    "https://stripe.com/docs/api/subscriptions/update#update_subscription-items-id"
)

#: Probed verbatim (fresh customer, items of two currencies): the create-time
#: currency guard names the offending items[N][price].
_CREATE_MIXED_CURRENCY = (
    "This `price` has `currency={price_currency}`, but other items use "
    "`currency={subscription_currency}`. All items must have pricing in the same "
    "currency. When using multi-currency prices, you can specify `currency` at the "
    "top level, to be used by all items."
)

#: Probed verbatim (/v1/subscription_items against a subscription's own
#: currency). The sub-update `items[]` path reuses the sentence under the
#: bracketed param it spelled — an unrecorded adaptation, declared here.
_ITEM_MIXED_CURRENCY = (
    "The price specified only supports `{price_currency}`. This doesn't match the "
    "expected currency: `{subscription_currency}`."
)


def _guard_item_addition(
    ctx: seahaven.Ctx,
    sub_id: str,
    price_row: Mapping[str, Any],
    *,
    price_param: str,
) -> None:
    """The two guards every item addition passes: no duplicate price (the
    recorded add refusal) and the price's currency matches the
    subscription's (the recorded currency refusal)."""
    existing = ctx.db.one(
        "SELECT id FROM subscription_items WHERE subscription = ? AND price = ?",
        sub_id,
        price_row["id"],
    )
    if existing is not None:
        raise invalid_request(
            _ITEM_DUPLICATE_PRICE.format(price=price_row["id"], item=existing["id"]),
            param="plan",
        )
    sub = _re_read(ctx, sub_id)
    if price_row["currency"] != sub["currency"]:
        raise invalid_request(
            _ITEM_MIXED_CURRENCY.format(
                price_currency=price_row["currency"], subscription_currency=sub["currency"]
            ),
            param=price_param,
        )


def _default_quantity(quantity: int | None, price_row: Mapping[str, Any]) -> int | None:
    """Recorded (Phase 12): an omitted quantity answers 1 on a licensed
    price; a metered price keeps null (usage is counted, not declared)."""
    if quantity is not None:
        return quantity
    recurring = _load_dict(price_row["recurring"])
    return None if recurring.get("usage_type") == "metered" else 1


def _insert_row(ctx: seahaven.Ctx, table: str, cols: dict[str, Any]) -> None:
    columns = ", ".join(cols)
    placeholders = ", ".join("?" for _ in cols)
    ctx.db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", *cols.values())


def _set_status(ctx: seahaven.Ctx, sub_id: str, status: str) -> None:
    ctx.db.execute("UPDATE subscriptions SET status = ? WHERE id = ?", status, sub_id)


def _set_latest_invoice(ctx: seahaven.Ctx, sub_id: str, invoice_id: str) -> None:
    ctx.db.execute("UPDATE subscriptions SET latest_invoice = ? WHERE id = ?", invoice_id, sub_id)


def _charge_first_invoice(
    ctx: seahaven.Ctx,
    sub_row: Mapping[str, Any],
    *,
    payment_behavior: str,
    discount_specs: list[DiscountSpec],
    tax_specs: list[TaxRateSpec],
) -> None:
    """The charge_automatically creation path: create → finalize → attempt.
    `error_if_incomplete` raises (and the whole call's rows roll back); the
    incomplete behaviors keep the open invoice and set `incomplete`."""
    invoice = _cycle_invoice(
        ctx,
        sub_row,
        billing_reason="subscription_create",
        auto_advance=False,
        finalize=True,
        discount_specs=discount_specs,
        tax_specs=tax_specs,
    )
    _set_latest_invoice(ctx, sub_row["id"], invoice["id"])
    outcome = invoicing.pay_invoice(ctx, invoice["id"], sub_row=sub_row)
    if outcome["outcome"] == "paid":
        return
    if payment_behavior == "error_if_incomplete":
        if outcome["outcome"] == "requires_action":
            # Recorded verbatim (the 402 `card_error` the 3DS card earns).
            raise StripeApiError(
                402,
                "card_error",
                "Payment for this subscription requires additional user action, but "
                "the requested payment behavior doesn't save the invoice or "
                "PaymentIntent. Retry the request with "
                "`payment_behavior=allow_incomplete` or "
                "`payment_behavior=default_incomplete`, then complete the "
                "PaymentIntent on the subscription's latest invoice. Additional "
                "information is available here: "
                "https://stripe.com/docs/billing/subscriptions/overview"
                "#requires-action",
                code="subscription_payment_intent_requires_action",
            )
        # The decline flavor is unrecordable at the pinned version (no
        # attachable decline token exists; Phase 12's structural
        # declaration): the spec's 402 `card_declined` outcome, raised so
        # nothing survives.
        error = outcome["error"]["error"]
        raise StripeApiError(
            402,
            "card_error",
            str(error["message"]),
            code=error.get("code"),
            decline_code=error.get("decline_code"),
            charge=error.get("charge"),
        )
    if outcome["outcome"] == "failed":
        # Recorded (D-027 cassette d027_failed_invoice_charge): after the first charge
        # declines, the incomplete subscription's open invoice reads `auto_advance: true` and
        # schedules no retry (`next_payment_attempt: null`); the customer completes it or the
        # subscription expires.
        ctx.db.execute(
            "UPDATE invoices SET auto_advance = 1, next_payment_attempt = NULL WHERE id = ?",
            invoice["id"],
        )
    _set_latest_invoice(ctx, sub_row["id"], invoice["id"])
    _set_status(ctx, sub_row["id"], "incomplete")


def _persisted_discount_specs(ctx: seahaven.Ctx, sub_row: Mapping[str, Any]) -> list[DiscountSpec]:
    """Every stored discount object of `sub_row` (a subscription's, or an
    invoice's through `invoicing._invoice_discount_specs`) as a spec: the
    amounts from its coupon row, the window (`start`, `end`) from the stored
    object, fixed when the discount was minted. Nothing is judged against a
    window here; `_billable_discount_specs` does that for a new invoice.

    The coupon lookup is deliberately tolerant of a soft-deleted row:
    Stripe documents that deleting a coupon does not affect discounts
    already applied, so stored state must keep billing — a tombstoned
    coupon never 400s a call whose caller never passed `discounts`
    (`_consume_once_discounts` reads it the same tolerant way)."""
    specs: list[DiscountSpec] = []
    for discount in _load_list(sub_row["discounts"]):
        coupon_id = _coupon_of(discount)
        if coupon_id is None:
            continue
        coupon = _lookup.require_row(ctx, "coupons", "coupon", coupon_id, param="discounts")
        end = discount.get("end")
        specs.append(
            DiscountSpec(
                discount_id=str(discount["id"]),
                coupon_id=coupon["id"],
                amount_off=coupon["amount_off"],
                percent_off=Fraction(coupon["percent_off"]) if coupon["percent_off"] else None,
                start=_time.from_unix(int(discount["start"])),
                end=None if end is None else _time.from_unix(int(end)),
                promotion_code=discount.get("promotion_code"),
            )
        )
    return specs


def discount_ended(discount: object, moment: str) -> bool:
    """Whether a stored discount object's window has closed by `moment`: an
    `end` (Unix seconds; null for `once`/`forever`) at or before it —
    `DiscountSpec.applies_at`'s exclusive end, on the stored form.

    Stripe removes a subscription's discount at its `end`, announcing it with
    `customer.discount.deleted` (unprobed; this world emits no discount
    events). A frozen clock cannot write at an instant nobody calls at, so an
    ended discount is hidden where it is read (`resources.subscriptions`),
    pruned from the row by the next invoice (`_billable_discount_specs`),
    and pruned at a company fixture's `NOW` (`fixtures_src/replay/finish.py`)
    (https://github.com/Kiln-AI/stripe_world/issues/13)."""
    if not isinstance(discount, dict) or discount.get("end") is None:
        return False
    return int(discount["end"]) <= _time.to_unix(moment)


def _billable_discount_specs(
    ctx: seahaven.Ctx, sub_row: Mapping[str, Any], *, at: str
) -> list[DiscountSpec]:
    """The persisted discounts a new invoice of `sub_row` applies when it
    bills at `at`: those whose window is open then (`DiscountSpec.applies_at`),
    so a 3-month coupon on a monthly plan discounts the create invoice and
    two renewals. `at` is the invoice's billing instant — the boundary a
    walker bills, the request's `now` otherwise — never the frozen clock
    while a boundary is walked.

    A discount whose window has closed by `at` leaves `subscription.discounts`
    here, before the invoice is minted (`discount_ended`), and stays on the
    invoices it discounted."""
    stored = _re_read(ctx, sub_row["id"])
    discounts = _load_list(stored["discounts"])
    kept = [discount for discount in discounts if not discount_ended(discount, at)]
    if len(kept) != len(discounts):
        ctx.db.execute(
            "UPDATE subscriptions SET discounts = ? WHERE id = ?", _json.dumps(kept), stored["id"]
        )
    return [spec for spec in _persisted_discount_specs(ctx, sub_row) if spec.applies_at(at)]


def _consume_once_discounts(ctx: seahaven.Ctx, sub_id: str) -> None:
    """Drop the row's `duration=once` discounts — the invoice that just
    paid consumed them (probed, Phase 12 CR round 4's trail: a once-coupon
    parked on a trialing row applies to the first paid invoice at trial
    end and the row reads `[]` after). `forever`/`repeating` discounts
    stay; the coupon rows are the duration authority."""
    kept = []
    for discount in _load_list(_re_read(ctx, sub_id)["discounts"]):
        if not isinstance(discount, dict):
            continue
        coupon_id = _coupon_of(discount)
        coupon = (
            _lookup.require_row(ctx, "coupons", "coupon", coupon_id, param="discounts")
            if coupon_id is not None
            else None
        )
        if coupon is not None and coupon["duration"] == "once":
            continue
        kept.append(discount)
    ctx.db.execute("UPDATE subscriptions SET discounts = ? WHERE id = ?", _json.dumps(kept), sub_id)


def _persisted_tax_specs(ctx: seahaven.Ctx, sub_row: Mapping[str, Any]) -> list[TaxRateSpec]:
    specs = []
    for id_ in _load_list(sub_row["default_tax_rates"]):
        tax_row = _lookup.require_row(
            ctx, "tax_rates", "tax rate", str(id_), param="default_tax_rates"
        )
        specs.append(
            TaxRateSpec(
                tax_rate_id=tax_row["id"],
                percentage=Fraction(tax_row["percentage"]),
                inclusive=bool(tax_row["inclusive"]),
            )
        )
    return specs


def _cycle_invoice(
    ctx: seahaven.Ctx,
    sub_row: Mapping[str, Any],
    *,
    billing_reason: str,
    auto_advance: bool,
    finalize: bool,
    discount_specs: list[DiscountSpec] | None = None,
    tax_specs: list[TaxRateSpec] | None = None,
    days_until_due: int | None = None,
    trial: bool = False,
    period_start: str | None = None,
    period_end: str | None = None,
    zero_total_discounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create (and optionally finalize) one invoice over the subscription's
    current item periods plus the pending items it sweeps (`_pending_sweep`),
    with the coupon and tax arithmetic applied. The invoice's own `period_*`
    columns default to the creation instant (the recorded
    `subscription_create` shape); a renewal or a natural trial end passes the
    window it looks back over, which closes where its lines' period opens,
    and an update-driven trial end passes its instant as both ends.

    Callers that resolve discounts themselves (creation, which applies its
    once-coupons alongside the persisted ones) pass `discount_specs`; every
    other flow passes none and the row's persisted state is applied — each
    discount still inside its window (`_billable_discount_specs`) and the
    `default_tax_rates` ids bill on every invoice this mints, so no renewal
    ever claims tax rates its totals never applied. The window is judged at
    the invoice's billing instant, which is where its period closes: the
    `period_end` a renewal or trial end passes, the creation instant
    otherwise."""
    now = ctx.clock.iso()
    billed_at = period_end if period_end is not None else now
    applied_discounts = discount_specs
    if applied_discounts is None:
        applied_discounts = _billable_discount_specs(ctx, sub_row, at=billed_at)
    applied_tax = tax_specs
    if applied_tax is None:
        applied_tax = _persisted_tax_specs(ctx, sub_row)
    items = _items_of(ctx, sub_row["id"])
    swept, swept_ids = _pending_sweep(ctx, sub_row)
    line_inputs = invoicing.build_item_lines(ctx, items, currency=sub_row["currency"], trial=trial)
    totals = invoicing.compute_totals(
        [*swept, *line_inputs],
        currency=sub_row["currency"],
        invoice_discounts=applied_discounts,
        tax_rates=applied_tax,
        livemode=instance_livemode(ctx),
        tax_exempt=invoicing.customer_tax_exempt(ctx, sub_row["customer"]),
    )
    if zero_total_discounts is not None:
        _add_missing_discount_entries(totals, zero_total_discounts)
    invoice = invoicing.create_invoice(
        ctx,
        customer_id=sub_row["customer"],
        currency=sub_row["currency"],
        collection_method=sub_row["collection_method"],
        billing_reason=billing_reason,
        totals=totals,
        subscription_id=sub_row["id"],
        auto_advance=auto_advance,
        days_until_due=days_until_due if days_until_due is not None else sub_row["days_until_due"],
        period_start=period_start if period_start is not None else now,
        period_end=billed_at,
        # The invoice's own `discounts` column carries the discount objects
        # its totals applied — persisted and once-coupons alike.
        discounts=[_discount_object(spec) for spec in applied_discounts],
        tax_rate_ids=_load_list(sub_row["default_tax_rates"]),
        attach=swept_ids,
    )
    if finalize:
        return invoicing.finalize_invoice(ctx, invoice["id"])
    return invoice


def _pending_sweep(
    ctx: seahaven.Ctx, sub_row: Mapping[str, Any]
) -> tuple[list[invoicing.ItemLine], list[str]]:
    """The pending items this subscription's next invoice sweeps
    (`invoicing.subscription_pending_items`: untagged or tagged to it, in its
    currency) as their own lines, with their ids for `create_invoice`'s
    `attach`. Every subscription invoice but the cancel's final one sweeps
    (https://github.com/Kiln-AI/stripe_world/issues/14). The lines go
    newest-first AHEAD of the plan lines — the order the manual `include`
    sweep answers (recorded, cassette 13), probed via the Stripe MCP
    (2026-10-16) on a paid create and, for a single swept item, a trial create,
    and unprobed on the other subscription invoices. The plan lines stay as
    each path builds them (a trial's $0 lines, a resume's parked-anchor
    periods), which is why no path sweeps through `rebuild_invoice_lines`;
    the invoice's discounts reach a swept line only when it is
    `discountable` (`compute_totals`)."""
    rows = invoicing.subscription_pending_items(
        ctx,
        customer_id=sub_row["customer"],
        subscription_id=sub_row["id"],
        currency=sub_row["currency"],
    )
    return [invoicing.invoice_item_line(ctx, row) for row in rows], [row["id"] for row in rows]


def _conversion_invoice(
    ctx: seahaven.Ctx,
    row: Mapping[str, Any],
    *,
    now: str,
    trial_end: str,
    abandoned_ends: Mapping[str, str],
) -> None:
    """The invoice an active subscription's conversion to a trial mints
    (probed, Phase 12 CR rounds 3-5, uncommitted probe trail): one `Unused
    time on <product> after <date>` credit line over the abandoned period's
    remainder — full price under this world's frozen clock, where `now` is
    the period's start — plus the $0 `Free trial` line over
    `[now, trial_end)`, `billing_reason: subscription_update`, paid with no
    charge and no counted attempt.

    The credit is proration-shaped — never discountable, `proration: true`
    under its parent, no `unit_amount_decimal` — but the row's coupon and
    tax state still reaches it (probed, round 5, forever 10% + 5% GST): a
    percent coupon is NETTED INTO the credit's amount with a `(with
    10.0% off)` description suffix, the discount appears as amount-0
    entries rather than apportioned shares, and the tax computes on the
    netted negative base (-1800 -> -90 -> total -1890). An `amount_off`
    coupon nets analogously (declared; only the percent shape is probed).

    The live credit also carries two back-links this world defers: an
    `invoice_item` (`ii_…`) naming the proration item behind it, and
    `proration_details.credited_items = {invoice, invoice_line_items}`
    pointing at the original debit. Both need the Phase 13/14
    `invoiceitems` machinery; declared here rather than half-built.

    The pending items the subscription's invoices sweep (`_pending_sweep`)
    ride ahead of these lines. The coupon reaches only the netted credit:
    this invoice applies no invoice-level discount arithmetic, so a swept
    item bills its full amount (unprobed; declared in
    `allowed_differences.py`)."""
    from datetime import datetime

    items = _items_of(ctx, row["id"])
    if not items:
        # An itemless subscription (spec-blessed) converts with nothing to
        # credit and nothing to bill: no invoice, the trial-end branches'
        # ruling applied.
        return
    discount_specs = _billable_discount_specs(ctx, row, at=now)
    lines: list[invoicing.ItemLine] = []
    after = datetime.strptime(now, "%Y-%m-%dT%H:%M:%S.%fZ").strftime("%d %b %Y")
    for item in items:
        price_row = _price_of(ctx, item["price"])
        product = _lookup.require_row(
            ctx, "products", "product", price_row["product"], param="product"
        )
        quantity = item["quantity"] if item["quantity"] is not None else 1
        unit = price_row["unit_amount"] or 0
        gross = -unit
        with_off = ""
        for discount in discount_specs:
            # Net into the credit (probed, round 5): a percent coupon
            # scales it, an amount-off coupon subtracts — clamped to the
            # magnitude.
            if discount.percent_off is not None:
                # The credit is negative; the coupon reduces its magnitude
                gross += round_half_up(Fraction(unit * discount.percent_off, 100))
                with_off += f" (with {float(discount.percent_off):.1f}% off)"
            elif discount.amount_off is not None:
                gross += min(discount.amount_off, unit)
        lines.append(
            invoicing.ItemLine(
                subscription_item_id=item["id"],
                subscription_id=row["id"],
                price_id=price_row["id"],
                product_id=price_row["product"],
                unit_amount=gross,
                quantity=quantity,
                period_start=now,
                period_end=abandoned_ends[item["id"]],
                description=f"Unused time on {product['name']}{with_off} after {after}",
                proration=True,
                tax_rates=invoicing.item_tax_specs(ctx, item["tax_rates"]),
            )
        )
    for item in items:
        price_row = _price_of(ctx, item["price"])
        product = _lookup.require_row(
            ctx, "products", "product", price_row["product"], param="product"
        )
        quantity = item["quantity"] if item["quantity"] is not None else 1
        lines.append(
            invoicing.ItemLine(
                subscription_item_id=item["id"],
                subscription_id=row["id"],
                price_id=price_row["id"],
                product_id=price_row["product"],
                unit_amount=0,
                quantity=quantity,
                period_start=now,
                period_end=trial_end,
                description=f"Free trial for {quantity} \u00d7 {product['name']}",
                tax_rates=invoicing.item_tax_specs(ctx, item["tax_rates"]),
            )
        )
    swept, swept_ids = _pending_sweep(ctx, row)
    totals = invoicing.compute_totals(
        [*swept, *lines],
        currency=row["currency"],
        tax_rates=_persisted_tax_specs(ctx, row),
        livemode=instance_livemode(ctx),
        tax_exempt=invoicing.customer_tax_exempt(ctx, row["customer"]),
    )
    # The netted coupon shows as amount-0 entries (probed, round 5): the
    # credit's amount already carries it, so the per-line and invoice-level
    # discount records mark the discount without subtracting again.
    zero_entries = [{"amount": 0, "discount": spec.discount_id} for spec in discount_specs]
    _add_missing_discount_entries(totals, zero_entries)
    for line in totals.lines[len(swept) :]:
        if (line["description"] or "").startswith("Unused time on"):
            line["discount_amounts"].extend(zero_entries)
            line["discounts"] = sorted(spec.discount_id for spec in discount_specs)
    invoice = invoicing.create_invoice(
        ctx,
        customer_id=row["customer"],
        currency=row["currency"],
        collection_method=row["collection_method"],
        billing_reason="subscription_update",
        totals=totals,
        subscription_id=row["id"],
        auto_advance=False,
        days_until_due=row["days_until_due"],
        period_start=now,
        period_end=now,
        discounts=[_discount_object(spec) for spec in discount_specs],
        tax_rate_ids=_load_list(row["default_tax_rates"]),
        attach=swept_ids,
    )
    if row["collection_method"] == "send_invoice":
        # A send_invoice conversion is never charged (the create's own
        # draft ruling applied to the credit; unprobed, declared): the
        # invoice stays draft with its auto-advance window.
        _set_latest_invoice(ctx, row["id"], invoice["id"])
        return
    invoicing.finalize_invoice(ctx, invoice["id"])
    # Latest before pay: the once-coupon netted into the credit is consumed
    # by the paid hook, which keys on the subscription's latest invoice.
    _set_latest_invoice(ctx, row["id"], invoice["id"])
    invoicing.pay_invoice(ctx, invoice["id"], sub_row=row, automatic=True)


# --- the trial-end path ---------------------------------------------------------------


def _activate_from_trial(
    ctx: seahaven.Ctx, sub_id: str, now: str, *, update_driven: bool
) -> str | None:
    """End the trial into its first paid period at `now`: the status turns
    `active` and the items roll to `[now, now + interval)` — roll first,
    invoice after (probed) — and an update-driven end moves
    `billing_cycle_anchor` to `now` (recorded, cassette 12 seq 29, charged;
    probed via the Stripe MCP, 2026-10-16, charged; the natural end's anchor
    already is its boundary). Answers the trial period's start, None on an
    itemless subscription."""
    trial_start = _period_start(ctx, sub_id)
    _set_status(ctx, sub_id, "active")
    _roll_periods_to(ctx, sub_id, now)
    if update_driven:
        _set_anchor(ctx, sub_id, now)
    return trial_start


def _set_anchor(ctx: seahaven.Ctx, sub_id: str, anchor: str) -> None:
    ctx.db.execute("UPDATE subscriptions SET billing_cycle_anchor = ? WHERE id = ?", anchor, sub_id)


def trial_end_now(
    ctx: seahaven.Ctx,
    row: Mapping[str, Any],
    *,
    old_body: Mapping[str, Any] | None = None,
    boundary: str | None = None,
) -> None:
    """`trial_end = "now"`: the recorded outcomes.

    `old_body` is the caller's pre-change wire body when it holds one
    (apply_update captures it before its own writes); without it the row's
    serialization stands in, which loses co-supplied fields' deltas — the
    row an update path passes has often already absorbed the `sets` UPDATE.

    `boundary` is the natural trial end `advance_cycle`'s walker reaches,
    which a frozen clock cannot reach on its own; None is the update-driven
    end at the request's instant. The first paid invoice follows the
    trigger: the update-driven end bills `subscription_update` (probed in
    both billing modes, Phase 12 CR round 4's sandbox trail) with its own
    period stamped `[now, now]`, as a create's is (probed via the Stripe MCP,
    2026-10-16); the natural end bills `subscription_cycle` with its period
    looking back over the trial, `[trial start, trial end]` (probed via the
    Stripe MCP, 2026-10-16;
    https://github.com/Kiln-AI/stripe_world/issues/12). Either way the
    line bills the new period."""
    now = boundary if boundary is not None else ctx.clock.iso()
    billing_reason = "subscription_update" if boundary is None else "subscription_cycle"
    captured = _serialize(ctx, row) if old_body is None else old_body
    if row["collection_method"] == "send_invoice":
        # Probed (Phase 12 CR round 5): a send_invoice trial end answers
        # 200 `active` with the invoice left DRAFT (`auto_advance: true`,
        # `attempted: false`, `attempt_count: 0`, `due_date` = now +
        # days_until_due) and no charge — with or without a payment method,
        # because activation never waits on payment for send_invoice. Roll
        # first, invoice after, exactly as the PM branch: the line bills the
        # NEW period, never the trial span the $0 invoice already covered.
        # The update-driven end moves the anchor as the charged one does
        # (unprobed for send_invoice).
        trial_start = _activate_from_trial(ctx, row["id"], now, update_driven=boundary is None)
        if trial_start is not None:
            invoice = _cycle_invoice(
                ctx,
                row,
                billing_reason=billing_reason,
                auto_advance=True,
                finalize=False,
                # the PM branch's invoice period below (unprobed for send_invoice)
                period_start=now if boundary is None else trial_start,
                period_end=now,
            )
            _set_latest_invoice(ctx, row["id"], invoice["id"])
        # an itemless trial end bills nothing (the PM branch's ruling)
        fresh_body = _serialize(ctx, _re_read(ctx, row["id"]))
        events.emit_event(
            ctx,
            type="customer.subscription.updated",
            obj=fresh_body,
            previous=_previous(captured, fresh_body),
        )
        return
    settings = _load_dict(row["trial_settings"]) or _DEFAULT_TRIAL_SETTINGS
    behavior = settings.get("end_behavior", {}).get("missing_payment_method", "create_invoice")
    pm_row = _resolve_pm(ctx, row, row["customer"])
    if pm_row is not None:
        # Roll first, invoice after (probed): the first paid invoice's line
        # spans the NEW period `[now, now + interval)`, and the row's
        # persisted discounts — including a once-coupon the trial parked —
        # apply to it and are consumed here.
        trial_start = _activate_from_trial(ctx, row["id"], now, update_driven=boundary is None)
        if trial_start is None:
            # An itemless subscription (spec-blessed) has nothing to bill
            # and nothing to roll: the status moves and no invoice is
            # minted — the declared unrecorded ruling.
            fresh_body = _serialize(ctx, _re_read(ctx, row["id"]))
            events.emit_event(
                ctx,
                type="customer.subscription.updated",
                obj=fresh_body,
                previous=_previous(captured, fresh_body),
            )
            return
        invoice = _cycle_invoice(
            ctx,
            row,
            billing_reason=billing_reason,
            auto_advance=False,
            finalize=True,
            # The invoice's own period, never the new period its line bills:
            # `[now, now]` on the update-driven end, the trial it closes on
            # the natural one (both probed via the Stripe MCP, 2026-10-16).
            period_start=now if boundary is None else trial_start,
            period_end=now,
        )
        # Latest before pay: `on_invoice_paid` keys on the subscription's
        # latest invoice, and the once-coupon consumption rides on it.
        _set_latest_invoice(ctx, row["id"], invoice["id"])
        outcome = invoicing.pay_invoice(ctx, invoice["id"], sub_row=row, automatic=True)
        if outcome["outcome"] != "paid":
            # The post-trial charge that fails lands the subscription in
            # `past_due` (billing_engine §1's trialing row); the parked
            # once-coupons wait for the invoice's payment
            # (`on_invoice_paid` consumes them).
            _set_status(ctx, row["id"], "past_due")
        fresh_body = _serialize(ctx, _re_read(ctx, row["id"]))
        events.emit_event(
            ctx,
            type="customer.subscription.updated",
            obj=fresh_body,
            previous=_previous(captured, fresh_body),
        )
        return
    if behavior == "pause":
        # Live collapses each item's period to the pause instant (probed:
        # `[trial_start, pause_moment)`); under a frozen clock that instant
        # equals the trial start, and the schema's
        # `current_period_start < current_period_end` CHECK forbids a
        # zero-length period — the items' existing `[start, trial_end)`
        # periods already say everything a frozen clock can say, so they
        # stand. Declared divergence, not an oversight. The update-driven
        # pause still moves the anchor to its instant (recorded, cassette 12
        # seq 39), which a later `billing_cycle_anchor: unchanged` resume
        # parks.
        _set_status(ctx, row["id"], "paused")
        if boundary is None:
            _set_anchor(ctx, row["id"], now)
        events.emit_event(
            ctx, type="customer.subscription.paused", obj=_serialize(ctx, _re_read(ctx, row["id"]))
        )
        return
    if behavior == "cancel":
        # The anchor stays at the trial end (unprobed: no recording covers
        # an update-driven cancel end, while the charged and pause ends move
        # it to their instant, cassette 12 seq 29 and seq 39).
        stamp = {
            "comment": None,
            "feedback": None,
            "feedback_option": None,
            "reason": "cancellation_requested",
        }
        ctx.db.execute(
            "UPDATE subscriptions SET status = 'canceled', canceled_at = ?, ended_at = ?,"
            " cancellation_details = ? WHERE id = ?",
            now,
            now,
            _json.dumps(stamp),
            row["id"],
        )
        events.emit_event(
            ctx, type="customer.subscription.deleted", obj=_serialize(ctx, _re_read(ctx, row["id"]))
        )
        return
    # The default (`create_invoice`) with no method: the recorded refusal —
    # the invoice the behavior names cannot be collected.
    _refuse_no_payment_method()


def _roll_periods_to(ctx: seahaven.Ctx, sub_id: str, start: str) -> None:
    """Restart every item's period at `start`, one interval forward."""
    for item in _items_of(ctx, sub_id):
        price_row = _price_of(ctx, item["price"])
        interval, interval_count = _interval_of(price_row)
        end = invoicing.add_interval(start, interval=interval, interval_count=interval_count)
        if end <= start:
            raise seahaven.WorldBug(f"non-forward period for item {item['id']!r}")
        ctx.db.execute(
            "UPDATE subscription_items SET current_period_start = ?, current_period_end = ?"
            " WHERE id = ?",
            start,
            end,
            item["id"],
        )


# --- update / cancel / resume ----------------------------------------------------------


_CANCELED_OK = frozenset(("cancellation_details", "metadata"))


def _cancel_requested(params: Mapping[str, Any]) -> bool | None:
    """True when the request schedules a cancellation (`cancel_at_period_end:
    true` or a `cancel_at` instant), False when it clears one
    (`cancel_at_period_end: false` or `cancel_at: ""`), None when it names
    neither cancel field."""
    if params.get("cancel_at_period_end") or params.get("cancel_at") is not None:
        return True
    if "cancel_at_period_end" in params or "cancel_at" in params:
        return False
    return None


def apply_update(ctx: seahaven.Ctx, sub_id: str, params: dict[str, Any]) -> dict[str, Any]:
    row = _re_read(ctx, sub_id)
    # The pre-change wire body, serialized before this call's writes (the
    # `items` derivation hazard `_previous` documents).
    old_body = _serialize(ctx, row)
    if row["status"] == "canceled" or row["status"] == "incomplete_expired":
        # Recorded for `canceled` (`invalid_canceled_subscription_fields`);
        # the `incomplete_expired` spelling is the same refusal applied by
        # symmetry — unrecorded, declared.
        offending = [key for key in params if key not in _CANCELED_OK]
        if offending:
            raise invalid_request(_CANCELED_FIELDS, code="invalid_canceled_subscription_fields")
    if row["status"] == "incomplete" and (
        offending := [
            key
            for key in params
            if key not in ("description", "default_source", "default_payment_method", "metadata")
        ]
    ):
        # Recorded: `metadata` and `description` both succeed on incomplete
        # (correcting §1's metadata/default-source-only row), and
        # `default_payment_method` accepts both a set and the empty-string
        # clear (probed live on an incomplete 3DS subscription, Phase 12 CR
        # round 2 — the rescue move that points the subscription at a
        # working card); any wider change refuses with the spec's
        # `status_transition_invalid` — the message spelling is unprobed,
        # declared.
        raise invalid_request(
            f"Cannot update {offending[0]} on an incomplete subscription. Only "
            "metadata, description, default_source and default_payment_method can be "
            "updated.",
            code="status_transition_invalid",
            param=offending[0],
        )

    now = ctx.clock.iso()
    sets: dict[str, Any] = {}
    if "metadata" in params:
        sets["metadata"] = _json.dumps(dict(params["metadata"] or {}))
    if "description" in params:
        sets["description"] = params["description"]
    if "pending_invoice_item_interval" in params:
        interval = params["pending_invoice_item_interval"]
        sets["pending_invoice_item_interval"] = None if interval is None else _json.dumps(interval)
    if "default_payment_method" in params:
        if params["default_payment_method"] is None:
            # Recorded (Phase 12 CR probe): the empty string clears the
            # field (200, `default_payment_method: null`); the binder maps
            # `""` to None for this parameter.
            sets["default_payment_method"] = None
        else:
            _lookup.require_customer_payment_method(
                ctx,
                params["default_payment_method"],
                row["customer"],
                param="default_payment_method",
            )
            sets["default_payment_method"] = params["default_payment_method"]
    if "cancel_at_period_end" in params:
        sets["cancel_at_period_end"] = int(params["cancel_at_period_end"])
        # An itemless subscription (spec-blessed) carries no period, so the
        # flag stands with a null scheduled instant — an honestly-declared
        # unrecorded shape (live's itemless update is unprobed; the MCP
        # surface does not reach the item DELETE).
        sets["cancel_at"] = _period_end(ctx, sub_id) if params["cancel_at_period_end"] else None
    if "cancel_at" in params:
        sets["cancel_at"] = params["cancel_at"]
    cancel_requested = _cancel_requested(params)
    if cancel_requested is not None:
        # Recorded (cassette 12 steps 12/13): scheduling the cancel stamps
        # `canceled_at` with the request's instant; un-scheduling nulls it.
        # Only a request naming the cancel fields stamps — a metadata or
        # items update while the cancel is pending leaves the stamp as it
        # was (probed via the Stripe MCP, 2026-10-17, for a metadata-only
        # update: the docs' "most recent update request" is the most recent
        # cancel request).
        sets["canceled_at"] = now if cancel_requested else None
        if not cancel_requested:
            # `cancel_at: ""` alone clears the flag too, so a cleared
            # cancel can never still fire at the boundary (probed via the
            # Stripe MCP, 2026-10-17: `cancel_at`, the flag, `canceled_at`
            # and the reason all clear; the schedule release clears both the
            # same way).
            sets["cancel_at_period_end"] = 0
    if "collection_method" in params:
        sets["collection_method"] = params["collection_method"]
        if params["collection_method"] == "charge_automatically":
            # Payment terms belong to send_invoice only (spec3 `subscription.days_until_due`,
            # "Number of days a customer has to pay invoices generated by this subscription.
            # This value will be `null` for subscriptions where
            # `collection_method=charge_automatically`"), so the switch clears them; before
            # this it hit the row's CHECK and answered INTERNAL. Only the subscription
            # changes: its invoices already issued keep their own collection settings
            # (spec3 `invoice.collection_method` is the invoice's own field).
            sets["days_until_due"] = None
        elif params.get("days_until_due") is None and row["days_until_due"] is None:
            # The reverse switch needs terms too: the create's recorded refusal (Phase 12),
            # applied to an update that would leave a send_invoice subscription without
            # `days_until_due` (UNVERIFIED on update; without it the next invoice has no due date).
            raise invalid_request(
                "If invoice collection method is 'send_invoice', you must specify 'days_until_due'."
            )
    if "days_until_due" in params:
        if (
            params["days_until_due"] is not None
            and params.get("collection_method", row["collection_method"]) != "send_invoice"
        ):
            raise invalid_request(
                "You can only specify 'days_until_due' if invoice collection method "
                "is 'send_invoice'."
            )
        sets["days_until_due"] = params["days_until_due"]
    if "default_tax_rates" in params:
        _tax_specs(ctx, params["default_tax_rates"])
        sets["default_tax_rates"] = _json.dumps(list(params["default_tax_rates"]))
    if "discounts" in params:
        # Probed (Phase 12 CR round 5): an update parks the discount on the
        # row — once-coupons included, on both active and trialing rows; the
        # once ones are consumed by the next invoice that pays. The list is
        # replaced; a re-sent coupon keeps its discount uncounted, a new one
        # mints and counts (`_updated_discounts`), and an update that omits
        # `discounts` keeps the row's own, uncounted.
        sets["discounts"] = _json.dumps(_updated_discounts(ctx, row, params["discounts"]))
    if "pause_collection" in params:
        pause = params["pause_collection"]
        sets["pause_collection"] = (
            None
            if pause is None
            else _json.dumps(
                {
                    "behavior": pause.get("behavior"),
                    # The binder hands the timestamp over as canonical ISO;
                    # values inside a JSON blob are Unix seconds
                    # (`data_model.md` §3.10), so the storage converts.
                    "resumes_at": (
                        _time.to_unix(pause["resumes_at"])
                        if pause.get("resumes_at") is not None
                        else None
                    ),
                }
            )
        )
    if "payment_settings" in params:
        payment_settings = dict(params["payment_settings"] or {})
        merged = {**_DEFAULT_PAYMENT_SETTINGS, **payment_settings}
        sets["payment_settings"] = _json.dumps(merged)
    if "billing_thresholds" in params:
        sets["billing_thresholds"] = (
            None
            if params["billing_thresholds"] is None
            else _json.dumps(params["billing_thresholds"])
        )
    if "trial_settings" in params:
        sets["trial_settings"] = _json.dumps(_canonical_trial_settings(params["trial_settings"]))
    if "cancellation_details" in params or cancel_requested is not None:
        # Recorded (Phase 12): scheduling the cancel stamps the reason and
        # un-scheduling clears the stamp; a simultaneously supplied
        # `cancellation_details` merges over the stamp (its own `reason`
        # key, if any, wins). A `cancel_at` timestamp schedules the same
        # cancel by another spelling, so it stamps the same instant and
        # reason, the flag left false (probed via the Stripe MCP, 2026-10-16).
        current = _load_dict(row["cancellation_details"])
        details = dict(params.get("cancellation_details") or {})
        if cancel_requested is not None and "reason" not in details:
            details["reason"] = "cancellation_requested" if cancel_requested else None
        sets["cancellation_details"] = _json.dumps({**current, **details})
    if sets:
        assignments = ", ".join(f"{column} = ?" for column in sets)
        ctx.db.execute(
            f"UPDATE subscriptions SET {assignments} WHERE id = ?", *sets.values(), sub_id
        )

    if "items" in params and params.get("trial_end") != "now":
        # The proration side effects (Phase 14): the diff between the items
        # before and after the change drives the credit/debit pairs, per
        # `proration_behavior`. A simultaneous `trial_end: "now"` skips them
        # — the trial-end flow mints its own invoice and owns the moment
        # (declared edge; the recorded conversion probe billed exactly that
        # one credit).
        old_items = _items_of(ctx, sub_id)
        _apply_items_update(ctx, row, params["items"])
        emit_proration_side_effects(
            ctx,
            sub_id,
            old_items,
            _items_of(ctx, sub_id),
            proration_behavior=params.get("proration_behavior", "create_prorations"),
            proration_date=params.get("proration_date"),
        )
    elif "items" in params:
        _apply_items_update(ctx, row, params["items"])
    if params.get("billing_cycle_anchor") == "now" and params.get("trial_end") != "now":
        # The machine table's classic ruling, UNCONDITIONAL on the update
        # (the recording account is flexible-mode and answers a different
        # shape — probe_proration_invoices.json carries it; declared):
        # truncate at now, prorate per `proration_behavior` (the items
        # branch above already emitted any changed pairs over the old
        # window; with no `items`, the configurations are identical and the
        # truncation itself contributes nothing), then reset the anchor and
        # restart the periods.
        if "items" not in params:
            items = _items_of(ctx, sub_id)
            emit_proration_side_effects(
                ctx,
                sub_id,
                items,
                items,
                proration_behavior=params.get("proration_behavior", "create_prorations"),
                proration_date=params.get("proration_date"),
            )
        _roll_periods_to(ctx, sub_id, now)
        _set_anchor(ctx, sub_id, now)
    if "trial_end" in params and params["trial_end"] == "now":
        fresh = _re_read(ctx, sub_id)
        if fresh["status"] == "trialing":
            ctx.db.execute("UPDATE subscriptions SET trial_end = ? WHERE id = ?", now, sub_id)
            # The pre-change body is apply_update's own capture: `fresh`
            # was read after this call's `sets` UPDATE, so serializing it
            # here would lose co-supplied fields' deltas from the diff.
            trial_end_now(ctx, fresh, old_body=old_body)
        else:
            # Recorded past-timestamp refusal guard: only "now" reaches here.
            raise invalid_request(
                "The parameter `trial_end` expects a unix timestamp representing a "
                "date and time in the future.",
                param="trial_end",
            )
    elif "trial_end" in params:
        end = _time.from_unix(int(params["trial_end"]))
        if end <= now:
            raise invalid_request(
                "The parameter `trial_end` expects a unix timestamp representing a "
                f"date and time in the future. You specified the value "
                f"`{params['trial_end']}` which is in the past.",
                param="trial_end",
            )
        if row["status"] == "paused":
            # Probed (Phase 12 CR round 5): the paused refusal carries no
            # `code` and no `param`, message verbatim.
            raise invalid_request(
                "You cannot set `trial_end` while a subscription is `paused`. Resume the "
                "subscription first before setting `trial_end`."
            )
        if row["status"] not in ("active", "trialing"):
            # Probed on `active` only (round 3/4's trail); the remaining
            # conversions are unprobed and refuse rather than silently
            # producing a shape live never showed. The message is a
            # declared unprobed spelling.
            raise invalid_request(
                f"Cannot update trial_end on a subscription with status `{row['status']}`."
                " Only active or trialing subscriptions can be updated with trial_end.",
                code="status_transition_invalid",
                param="trial_end",
            )
        # Probed (Phase 12 CR round 3, uncommitted probe trail): a future
        # `trial_end` on a subscription not already trialing converts it —
        # status flips to `trialing`, `trial_start = now`, the item period
        # rebuilds to `[now, trial_end)`, the anchor moves to the trial end,
        # and one `subscription_update` invoice is minted: a full-price
        # `Unused time on <product> after <date>` credit line over the
        # remainder of the abandoned period plus the $0 trial line, paid
        # with `attempt_count: 0`. A subscription already trialing moves
        # its end the same way, minus the credit (nothing was abandoned).
        abandoned = {item["id"]: item["current_period_end"] for item in _items_of(ctx, sub_id)}
        ctx.db.execute(
            "UPDATE subscriptions SET trial_end = ?, trial_start = ?,"
            " billing_cycle_anchor = ?, status = 'trialing' WHERE id = ?",
            end,
            row["trial_start"] if row["status"] == "trialing" else now,
            end,
            sub_id,
        )
        # the trial period is `[now, trial_end)` — not an interval past a
        # boundary, so this is its own roll rather than `_roll_periods_to`
        ctx.db.execute(
            "UPDATE subscription_items SET current_period_start = ?, current_period_end = ?"
            " WHERE subscription = ?",
            now,
            end,
            sub_id,
        )
        if row["status"] != "trialing":
            _conversion_invoice(ctx, row, now=now, trial_end=end, abandoned_ends=abandoned)

    fresh = _re_read(ctx, sub_id)
    body = _serialize(ctx, fresh)
    if not (row["status"] == "trialing" and params.get("trial_end") == "now"):
        # Only the `trial_end="now"` path skips this emission — it fired its
        # own inside `trial_end_now`, against the same serialized pair. Every
        # other combination (including a trialing subscription moving its
        # future trial end) emits here.
        events.emit_event(
            ctx,
            type="customer.subscription.updated",
            obj=body,
            previous=_previous(old_body, body),
        )
    return body


def _previous(old_body: Mapping[str, Any], new_body: Mapping[str, Any]) -> dict[str, Any] | None:
    """The changed keys' prior values, as the engine's update path computes
    them: two SERIALIZED bodies, never a raw row against a body (a raw diff
    would put ISO text, JSON text and the internal `x_seq` on the wire).

    `old_body` must have been serialized BEFORE the change's writes: the
    subscription's `items` envelope is derived from the live table, so
    serializing a pre-change row after the writes would read the new items
    into the old body and the diff would come back empty."""
    from seahaven_stripe_world.dispatch import resource

    previous = resource._previous_attributes(dict(old_body), dict(new_body))
    return previous or None


def _apply_items_update(
    ctx: seahaven.Ctx, row: Mapping[str, Any], items_param: list[dict[str, Any]]
) -> None:
    """`items[]` on update: an `id` updates that item (price/quantity/
    tax_rates); an entry without one adds an item spanning `[now, the
    subscription's period end)` — the recorded new-item period. An
    itemless subscription (spec-blessed) has no period to align to, so the
    new item spans its own `[now, now + interval)` — the create shape, and
    an honestly-declared unrecorded ruling. The proration side effects are
    the caller's (`emit_proration_side_effects`, Phase 14)."""
    now = ctx.clock.iso()
    sub_period_end = _period_end(ctx, row["id"])
    for index, item in enumerate(items_param):
        if "id" in item:
            sets: dict[str, Any] = {}
            if "price" in item:
                _price_of(ctx, item["price"])
                sets["price"] = item["price"]
            if "quantity" in item:
                sets["quantity"] = item["quantity"]
            if "tax_rates" in item:
                sets["tax_rates"] = _json.dumps(list(item["tax_rates"]))
            if sets:
                assignments = ", ".join(f"{column} = ?" for column in sets)
                ctx.db.execute(
                    f"UPDATE subscription_items SET {assignments} WHERE id = ?",
                    *sets.values(),
                    item["id"],
                )
            continue
        price_row = _price_of(ctx, item["price"])
        _guard_item_addition(ctx, row["id"], price_row, price_param=f"items[{index}][price]")
        period_end = sub_period_end
        if period_end is None:
            interval, interval_count = _interval_of(price_row)
            period_end = invoicing.add_interval(
                now, interval=interval, interval_count=interval_count
            )
        _insert_row(
            ctx,
            "subscription_items",
            {
                "id": _ids.stripe_id(ctx, "si_", timestamp=now),
                "x_seq": _seq.next_seq(ctx, "subscription_items"),
                "created": now,
                "current_period_start": now,
                "current_period_end": period_end,
                "price": price_row["id"],
                "quantity": _default_quantity(item.get("quantity"), price_row),
                "subscription": row["id"],
                "tax_rates": _json.dumps(list(item.get("tax_rates", []))),
            },
        )


# --- proration (Phase 14) ---------------------------------------------------------------


def _item_config(ctx: seahaven.Ctx, item: Mapping[str, Any]) -> proration.ItemConfig:
    price = _price_of(ctx, item["price"])
    product = _lookup.require_row(ctx, "products", "product", price["product"], param="product")
    return proration.ItemConfig(
        subscription_item_id=item["id"],
        price_id=price["id"],
        product_id=price["product"],
        product_name=product["name"],
        unit_amount=price["unit_amount"] or 0,
        # A metered item's null quantity bills nothing yet; the proration
        # multiplier is 1 (the same default `build_item_lines` applies).
        quantity=item["quantity"] if item["quantity"] is not None else 1,
    )


def _credited_for_items(
    ctx: seahaven.Ctx, sub_id: str, old_items: Sequence[Mapping[str, Any]]
) -> dict[str, tuple[str, tuple[str, ...], dict[str, Any]]]:
    """The invoice lines that billed each item's current period, as the
    credits' back-links and the BILLED configuration (RECORDED, cassette
    01: the credit points at the CREATE invoice's subscription line for the
    same period — `{invoice, invoice_line_items}` — and the cancel credit
    prices itself at the line's price, not the item's current one: a
    `none`-switched item still credits what was actually paid). An item
    whose period no invoice billed yet carries nothing."""
    invoices = ctx.db.rows(
        "SELECT id, lines FROM invoices WHERE parent_subscription = ? ORDER BY x_seq DESC",
        sub_id,
    )
    credited: dict[str, tuple[str, tuple[str, ...], dict[str, Any]]] = {}
    for item in old_items:
        want_start = _time.to_unix(item["current_period_start"])
        for invoice in invoices:
            for line in _load_list(invoice["lines"]):
                if not isinstance(line, dict):
                    continue
                parent = line.get("parent") or {}
                details = parent.get("subscription_item_details")
                period = line.get("period") or {}
                if (
                    isinstance(details, dict)
                    and details.get("subscription_item") == item["id"]
                    and details.get("proration") in (None, False, 0)
                    and period.get("start") == want_start
                ):
                    credited[item["id"]] = (invoice["id"], (str(line["id"]),), line)
                    break
            if item["id"] in credited:
                break
    return credited


def _billed_config(
    ctx: seahaven.Ctx,
    item: Mapping[str, Any],
    credited_entry: tuple[str, tuple[str, ...], dict] | None,
) -> proration.ItemConfig:
    """The configuration to credit on cancel: the BILLED line's price and
    quantity when one exists (recorded, cassette 01 — a `none`-switched
    item still credits the old price that was paid), the item's own
    configuration otherwise."""
    if credited_entry is not None:
        line = credited_entry[2]
        pricing = line.get("pricing") or {}
        details = pricing.get("price_details") or {}
        price_id = details.get("price")
        if isinstance(price_id, str):
            price = _price_of(ctx, price_id)
            product = _lookup.require_row(
                ctx, "products", "product", price["product"], param="product"
            )
            return proration.ItemConfig(
                subscription_item_id=item["id"],
                price_id=price["id"],
                product_id=price["product"],
                product_name=product["name"],
                unit_amount=price["unit_amount"] or 0,
                quantity=int(line.get("quantity") or 1),
            )
    return _item_config(ctx, item)


def _proration_lines_for(
    ctx: seahaven.Ctx,
    sub_row: Mapping[str, Any],
    old_items: Sequence[Mapping[str, Any]],
    new_items: Sequence[Mapping[str, Any]],
    *,
    proration_date: str,
) -> list[proration.ProrationLine]:
    """The changed pairs' lines, each computed over its own item window (the
    recorded window is the item's period; a brand-new item rides the
    subscription's own cycle)."""
    credited = _credited_for_items(ctx, sub_row["id"], old_items)
    credited_ids = {item_id: line_ids for item_id, (_invoice, line_ids, _line) in credited.items()}
    old_configs = [_item_config(ctx, item) for item in old_items]
    new_configs = [_item_config(ctx, item) for item in new_items]
    old_by_id = {item["id"]: item for item in old_items}
    new_by_id = {config.subscription_item_id: config for config in new_configs}
    lines: list[proration.ProrationLine] = []
    for old in old_configs:
        # one window per surviving item: the OLD period the change lands in
        window = old_by_id[old.subscription_item_id or ""]
        successor = new_by_id.get(old.subscription_item_id)
        lines.extend(
            proration.proration_lines(
                [old],
                [successor] if successor is not None else [],
                period_start=_time.to_unix(window["current_period_start"]),
                period_end=_time.to_unix(window["current_period_end"]),
                proration_date=_time.to_unix(proration_date),
                credited_line_ids_by_item=credited_ids,
            )
        )
    surviving = {item["id"] for item in old_items}
    if not old_items:
        # An itemless subscription (spec-blessed) has no cycle window: a new
        # item's debit spans its own fresh period at full fraction.
        for config in new_configs:
            fresh = next(
                (item for item in new_items if item["id"] == config.subscription_item_id),
                None,
            )
            if fresh is None:
                continue
            lines.extend(
                proration.proration_lines(
                    [],
                    [config],
                    period_start=_time.to_unix(fresh["current_period_start"]),
                    period_end=_time.to_unix(fresh["current_period_end"]),
                    proration_date=_time.to_unix(proration_date),
                )
            )
        return lines
    sub_start = min(item["current_period_start"] for item in old_items)
    sub_end = min(item["current_period_end"] for item in old_items)
    for config in new_configs:
        if config.subscription_item_id in surviving:
            continue
        # An ADDED item rides the subscription's cycle window (its own row
        # period starts now; the recorded add-period is [now, sub period end))
        lines.extend(
            proration.proration_lines(
                [],
                [config],
                period_start=_time.to_unix(sub_start),
                period_end=_time.to_unix(sub_end),
                proration_date=_time.to_unix(proration_date),
            )
        )
    return lines


def _write_proration_items(
    ctx: seahaven.Ctx,
    sub_row: Mapping[str, Any],
    lines: Sequence[proration.ProrationLine],
    *,
    credited: Mapping[str, tuple[str, tuple[str, ...], dict[str, Any]]],
    plain: bool = False,
) -> list[dict[str, Any]]:
    from seahaven_stripe_world.resources import invoiceitems

    # Debits first (recorded, cassette 01: the pending list and the invoice
    # lines — both newest-first — show the CREDIT first, so the credit is
    # the newer row). `plain` is the cancel credit's recorded shape: a null
    # wire parent, no back-links (`invoiceitems.insert_proration_item`).
    ordered = [line for line in lines if line.amount > 0] + [
        line for line in lines if line.amount < 0
    ]
    written: list[dict[str, Any]] = []
    for line in ordered:
        line_ids = line.credited_line_ids
        invoice_id: str | None = None
        if not plain and line.amount < 0 and line.subscription_item_id is not None:
            entry = credited.get(line.subscription_item_id)
            if entry is not None:
                invoice_id = entry[0]
                line_ids = line_ids or entry[1]
        written.append(
            invoiceitems.insert_proration_item(
                ctx,
                customer_id=sub_row["customer"],
                subscription_id=sub_row["id"],
                subscription_item_id=line.subscription_item_id,
                amount=line.amount,
                currency=sub_row["currency"],
                description=line.description,
                price_id=line.price_id,
                product_id=line.product_id,
                period_start=_time.from_unix(line.period_start),
                period_end=_time.from_unix(line.period_end),
                quantity=line.quantity,
                credited_invoice=invoice_id,
                credited_line_ids=() if plain else line_ids,
                plain=plain,
            )
        )
    return written


def emit_proration_side_effects(
    ctx: seahaven.Ctx,
    sub_id: str,
    old_items: Sequence[Mapping[str, Any]],
    new_items: Sequence[Mapping[str, Any]],
    *,
    proration_behavior: str = "create_prorations",
    proration_date: str | None = None,
) -> None:
    """The `proration_behavior` dispatch every item change drives (sub
    update, item create/update/delete): compute the changed pairs' lines,
    write them as pending invoiceitems, and — for `always_invoice` — mint,
    finalize and settle the `subscription_update` invoice in the same call
    (RECORDED, cassette 01: paid through the card at attempt 1 when the net
    is collectable, rolled to the customer balance under the minimum
    chargeable, credited whole on a net-negative total). `none` writes
    nothing at all."""
    if proration_behavior == "none":
        return
    sub_row = _re_read(ctx, sub_id)
    moment = proration_date if proration_date is not None else ctx.clock.iso()
    lines = _proration_lines_for(ctx, sub_row, old_items, new_items, proration_date=moment)
    if not lines:
        return
    credited = _credited_for_items(ctx, sub_id, old_items)
    _write_proration_items(ctx, sub_row, lines, credited=credited)
    if proration_behavior != "always_invoice":
        return
    # The proration invoice carries only swept items (recorded, cassette
    # 01) — the subscription's own sweep, so another subscription's pending
    # prorations stay pending (https://github.com/Kiln-AI/stripe_world/issues/14).
    swept, swept_ids = _pending_sweep(ctx, sub_row)
    invoice = invoicing.create_invoice(
        ctx,
        customer_id=sub_row["customer"],
        currency=sub_row["currency"],
        collection_method=sub_row["collection_method"],
        billing_reason="subscription_update",
        # No subscription coupon applies here, to swept items either (as
        # before the sweep was tag-aware; declared in allowed_differences.py).
        # The subscription's `default_tax_rates` do apply, as on every other
        # invoice it mints (Q-41: https://docs.stripe.com/billing/taxes/tax-rates
        # — a subscription's default rates tax its invoices; unrecorded for
        # the proration invoice, whose cassette-01 customer is untaxed).
        totals=invoicing.compute_totals(
            swept,
            currency=sub_row["currency"],
            tax_rates=_persisted_tax_specs(ctx, sub_row),
            livemode=instance_livemode(ctx),
            tax_exempt=invoicing.customer_tax_exempt(ctx, sub_row["customer"]),
        ),
        subscription_id=sub_id,
        auto_advance=sub_row["collection_method"] == "send_invoice",
        days_until_due=sub_row["days_until_due"],
        # RECORDED: the proration invoice's period spans the subscription's
        # own period start to the update moment.
        period_start=_period_start(ctx, sub_id) or moment,
        period_end=moment,
        tax_rate_ids=_load_list(sub_row["default_tax_rates"]),
        attach=swept_ids,
    )
    _set_latest_invoice(ctx, sub_id, invoice["id"])
    if sub_row["collection_method"] == "send_invoice":
        # The conversion flow's ruling applied (unprobed here, declared): a
        # send_invoice proration invoice is never charged — it stays draft
        # with its auto-advance window.
        return
    invoicing.finalize_invoice(ctx, invoice["id"])
    outcome = invoicing.pay_invoice(ctx, invoice["id"], sub_row=sub_row, automatic=True)
    if outcome["outcome"] != "paid":
        # The failed collection lands the subscription in `past_due`
        # (billing_engine §1's charge-fails row); the open invoice is the
        # customer's to pay — the recovery hook's business.
        _set_status(ctx, sub_id, "past_due")


def clear_pending_cancel(ctx: seahaven.Ctx, sub_id: str) -> None:
    """Drop a scheduled cancellation outside the update path (the schedule
    release): `cancel_at` and the flag clear, and a cancel still pending
    loses its `canceled_at` and reason the way reactivation does (cassette
    12 step 13). An ended subscription keeps its stamps — they record the
    cancel that happened, not one that is scheduled."""
    row = _re_read(ctx, sub_id)
    sets: dict[str, Any] = {"cancel_at": None, "cancel_at_period_end": 0}
    pending = row["cancel_at"] is not None or row["cancel_at_period_end"]
    if pending and row["status"] not in TERMINAL_STATUSES:
        sets["canceled_at"] = None
        details = _load_dict(row["cancellation_details"])
        sets["cancellation_details"] = _json.dumps({**details, "reason": None})
    assignments = ", ".join(f"{column} = ?" for column in sets)
    ctx.db.execute(f"UPDATE subscriptions SET {assignments} WHERE id = ?", *sets.values(), sub_id)


def cancel_subscription(
    ctx: seahaven.Ctx,
    sub_id: str,
    *,
    prorate: bool = False,
    invoice_now: bool = False,
    cancellation_details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """`DELETE /v1/subscriptions/{id}`: immediate. A second cancel of the
    same id is the recorded 404 (the canceled row is gone for this path).

    `prorate=true` mints the credit-only pending item for the unused
    remainder (RECORDED, cassette 01's probe trail: "Unused time on …",
    period `[cancel moment, period end)`, back-links to the line that
    billed the period). `invoice_now=true` additionally mints the final
    invoice — `billing_reason: subscription_cycle`, and a credit-only
    (negative) total is never finalized or applied: live answers a draft
    that is automatically marked uncollectible seconds later (both probe
    rounds); a frozen clock cannot wait out that async mark, so the
    uncollectible state lands inside the call — the dispute-settle
    precedent, one hop ahead, declared in `allowed_differences.py`.
    `invoice_now=true` with NOTHING to bill (no `prorate`, or a zero
    remainder) mints no invoice at all — see `_final_invoice_on_cancel`."""
    row = _re_read(ctx, sub_id)
    if row["status"] in ("canceled", "incomplete_expired"):
        raise resource_missing("subscription", sub_id, param="id")
    now = ctx.clock.iso()
    details = {
        "comment": None,
        "feedback": None,
        "feedback_option": None,
        "reason": "cancellation_requested",
        **dict(cancellation_details or {}),
    }
    ctx.db.execute(
        "UPDATE subscriptions SET status = 'canceled', canceled_at = ?, ended_at = ?,"
        " cancellation_details = ? WHERE id = ?",
        now,
        now,
        _json.dumps(details),
        sub_id,
    )
    if prorate:
        items = _items_of(ctx, sub_id)
        # The canceled row still reads `active` to the arithmetic below —
        # only the items' periods and the BILLED configurations matter.
        credited = _credited_for_items(ctx, sub_id, items)
        written: list[dict[str, Any]] = []
        for item in items:
            config = _billed_config(ctx, item, credited.get(item["id"]))
            plain_lines = proration.proration_lines(
                [config],
                [],
                period_start=_time.to_unix(item["current_period_start"]),
                period_end=_time.to_unix(item["current_period_end"]),
                proration_date=_time.to_unix(now),
            )
            written.extend(
                _write_proration_items(ctx, row, plain_lines, credited=credited, plain=True)
            )
        if invoice_now:
            _final_invoice_on_cancel(ctx, sub_id, row, attached=written)
    body = _serialize(ctx, _re_read(ctx, sub_id))
    events.emit_event(ctx, type="customer.subscription.deleted", obj=body)
    return body


def _final_invoice_on_cancel(
    ctx: seahaven.Ctx,
    sub_id: str,
    row: Mapping[str, Any],
    *,
    attached: list[dict[str, Any]],
) -> None:
    """The `invoice_now` final invoice, ONLY when this same call minted
    something to bill, and carrying only that: it sweeps nothing (recorded,
    cassette 01 — the customer's older pending items stay pending there,
    which every subscription invoice's tag-aware sweep would also leave,
    since they are tagged to another subscription; the subscription's OWN
    older prorations riding this invoice is unmodelled).
    `invoice_now=true` with `prorate=false`, or with a zero remainder, bills
    nothing: NO invoice is minted at all — Stripe's final invoice
    outstanding-amount semantics read that way, and an empty invoice marked
    uncollectible would be a stretch of the credit-only recording, not an
    application of it (declared in `allowed_differences.py`).

    With the credit attached, the total is negative by construction (only
    credits ride — an invariant, not a probed fact), so the outcome is
    always the uncollectible collapse: un-numbered, never finalized, the
    credit never reaching the customer balance (recorded, both probe
    rounds)."""
    if not attached:
        return
    empty = invoicing.compute_totals([], currency=row["currency"])
    invoice = invoicing.create_invoice(
        ctx,
        customer_id=row["customer"],
        currency=row["currency"],
        collection_method=row["collection_method"],
        # RECORDED (both probe rounds): the final invoice's billing_reason,
        # and its draft carries `auto_advance: true` with the window fields.
        billing_reason="subscription_cycle",
        totals=empty,
        subscription_id=sub_id,
        auto_advance=True,
        days_until_due=row["days_until_due"],
        period_start=_period_start(ctx, sub_id) or ctx.clock.iso(),
        period_end=ctx.clock.iso(),
    )
    placeholders = ", ".join("?" for _ in attached)
    ctx.db.execute(
        f"UPDATE invoiceitems SET invoice = ? WHERE id IN ({placeholders})",
        invoice["id"],
        *[item["id"] for item in attached],
    )
    invoicing.rebuild_invoice_lines(ctx, invoice["id"])
    invoice = _lookup.require_row(ctx, "invoices", "invoice", invoice["id"], param="invoice")
    _set_latest_invoice(ctx, sub_id, invoice["id"])
    invoicing.mark_uncollectible_invoice_draft(ctx, invoice["id"])


def resume_subscription(
    ctx: seahaven.Ctx, sub_id: str, *, billing_cycle_anchor: str = "now"
) -> dict[str, Any]:
    """`POST /v1/subscriptions/{id}/resume` — the recorded park: the status
    STAYS `paused` (with or without a payment method; both probed), a
    SetupIntent is minted, the resume is parked as `pending_update`
    (`expires_at` 23h out), the anchor target is recorded, and the cycle
    invoice is created open and unattempted. Activation happens when the
    SetupIntent confirms (`apply_pending_update_on_seti_success`)."""
    row = _re_read(ctx, sub_id)
    if row["status"] in TERMINAL_STATUSES:
        # Recorded (Phase 12): a canceled subscription is missing for this
        # path, exactly as it is for a second DELETE.
        raise resource_missing("subscription", sub_id, param="id")
    if row["status"] != "paused":
        # Probed verbatim (Phase 12; cassette 12 records only this path's
        # canceled-subscription 404 sibling).
        raise invalid_request("You can only resume a subscription if it is `paused`.")
    old_body = _serialize(ctx, row)
    now = ctx.clock.iso()
    # The anchor the resumed periods restart at: the resume instant for
    # `now` (the default), the stored anchor for `unchanged`.
    anchor_target = now if billing_cycle_anchor == "now" else row["billing_cycle_anchor"]
    # A seti the pause already minted is reused (recorded: the pause body's
    # id is the resume body's id); its row stays usable until confirmed.
    existing = ctx.db.one(
        "SELECT id FROM setup_intents WHERE id = ? AND status IN"
        " ('requires_payment_method', 'requires_confirmation', 'requires_action')",
        row["pending_setup_intent"],
    )
    seti_id = existing["id"] if existing is not None else _mint_resume_setup_intent(ctx, row)
    # The parked update carries the anchor the confirm applies. The
    # cassette's own resume body parks null — the recorded shape varies
    # between recordings (the ad-hoc probe showed a timestamp), and parking
    # what this world will apply is the honest spelling; allow-listed.
    pending_update = {
        "billing_cycle_anchor": _time.to_unix(anchor_target),
        "discount": None,
        "discounts": None,
        "expires_at": _time.to_unix(invoicing.iso_plus_hours(now, hours=23)),
        "metadata": None,
        "subscription_items": None,
        "trial_end": None,
        "trial_from_plan": None,
    }
    ctx.db.execute(
        "UPDATE subscriptions SET pending_setup_intent = ?, pending_update = ? WHERE id = ?",
        seti_id,
        _json.dumps(pending_update),
        sub_id,
    )
    # The resume cycle invoice bills the PARKED-ANCHOR period —
    # `[anchor_target, anchor_target + interval)` per item — not the paused
    # trial span the item rows still carry (they roll only when the
    # confirming SetupIntent applies the parked update). Unprobed on live
    # (the recorded resume body names the invoice but not its lines);
    # aligned with the roll-then-invoice rule every trial-end path follows,
    # and declared here.
    line_inputs = invoicing.build_item_lines(ctx, _items_of(ctx, sub_id), currency=row["currency"])
    rolled: list[invoicing.ItemLine] = []
    for line in line_inputs:
        assert line.price_id is not None  # subscription-item lines always carry one
        price_row = _price_of(ctx, line.price_id)
        interval, interval_count = _interval_of(price_row)
        rolled.append(
            replace(
                line,
                period_start=anchor_target,
                period_end=invoicing.add_interval(
                    anchor_target, interval=interval, interval_count=interval_count
                ),
            )
        )
    if not rolled:
        # An itemless subscription (spec-blessed) resumes with nothing to
        # bill: the park stands, no invoice is minted — the trial-end
        # branches' ruling applied.
        body = _serialize(ctx, _re_read(ctx, sub_id))
        events.emit_event(
            ctx, type="customer.subscription.updated", obj=body, previous=_previous(old_body, body)
        )
        return body
    swept, swept_ids = _pending_sweep(ctx, row)
    totals = invoicing.compute_totals(
        [*swept, *rolled],
        currency=row["currency"],
        invoice_discounts=_billable_discount_specs(ctx, row, at=now),
        tax_rates=_persisted_tax_specs(ctx, row),
        livemode=instance_livemode(ctx),
        tax_exempt=invoicing.customer_tax_exempt(ctx, row["customer"]),
    )
    invoice = invoicing.create_invoice(
        ctx,
        customer_id=row["customer"],
        currency=row["currency"],
        collection_method=row["collection_method"],
        billing_reason="subscription_cycle",
        totals=totals,
        subscription_id=sub_id,
        auto_advance=False,
        days_until_due=row["days_until_due"],
        # The invoice's own period is the resume's instant, `[now, now]`,
        # never the parked period its lines bill, which the next renewal
        # would then share (unprobed, by analogy with the probed
        # `trial_end: "now"`, another call that restarts the cycle;
        # https://github.com/Kiln-AI/stripe_world/issues/12).
        period_start=now,
        period_end=now,
        attach=swept_ids,
    )
    if row["collection_method"] != "send_invoice":
        invoicing.finalize_invoice(ctx, invoice["id"])
    _set_latest_invoice(ctx, sub_id, invoice["id"])
    body = _serialize(ctx, _re_read(ctx, sub_id))
    events.emit_event(
        ctx, type="customer.subscription.updated", obj=body, previous=_previous(old_body, body)
    )
    return body


def _mint_resume_setup_intent(ctx: seahaven.Ctx, row: Mapping[str, Any]) -> str:
    """The resume flow's SetupIntent row: off-session, the customer's own,
    awaiting a method (its `payment_method_types` are this world's
    `["card"]` — the recording's `["card", "klarna", "link"]` is the
    account's dashboard configuration, allow-listed)."""
    seti_created = ctx.clock.iso()
    seti_id = _ids.stripe_id(ctx, "seti_", timestamp=seti_created)
    _insert_row(
        ctx,
        "setup_intents",
        {
            "id": seti_id,
            "x_seq": _seq.next_seq(ctx, "setup_intents"),
            "created": seti_created,
            "client_secret": payment_intents._mint_client_secret(ctx, seti_id),
            "customer": row["customer"],
            "status": "requires_payment_method",
            "usage": "off_session",
            "payment_method_types": _json.dumps(["card"]),
            "payment_method_options": _json.dumps(
                {
                    "card": {
                        "mandate_options": None,
                        "network": None,
                        "request_three_d_secure": "automatic",
                    }
                }
            ),
        },
    )
    return seti_id


def apply_pending_update_on_seti_success(ctx: seahaven.Ctx, seti_id: str) -> None:
    """The confirm hook: a succeeded resume SetupIntent applies its parked
    update — pay the open cycle invoice, activate, restart the periods at
    the parked anchor. Live's minted seti reads `canceled` within moments
    (an async artifact this world declares instead of reproducing); the
    documented mechanism — the update applies when the customer completes
    setup — is what this hook implements."""
    row = ctx.db.one("SELECT * FROM subscriptions WHERE pending_setup_intent = ?", seti_id)
    if row is None:
        return
    pending = _load_dict(row["pending_update"])
    anchor = (
        _time.from_unix(pending["billing_cycle_anchor"])
        if pending.get("billing_cycle_anchor") is not None
        else ctx.clock.iso()
    )
    seti = ctx.db.one("SELECT * FROM setup_intents WHERE id = ?", seti_id)
    pm_row = None
    if seti is not None and seti["payment_method"] is not None:
        pm_row = _lookup.require_live_row(
            ctx,
            "payment_methods",
            "PaymentMethod",
            seti["payment_method"],
            param="payment_method",
        )
    invoice_id = row["latest_invoice"]
    invoice = (
        ctx.db.one("SELECT * FROM invoices WHERE id = ?", invoice_id)
        if invoice_id is not None
        else None
    )
    if invoice is not None and invoice["status"] == "open":
        # The method that just confirmed the SetupIntent is the method the
        # customer chose for the resume — it pays the open cycle invoice.
        outcome = invoicing.pay_invoice(ctx, invoice_id, sub_row=row, pm_row=pm_row)
        if outcome["outcome"] != "paid":
            # The parked update waits (it cannot expire under a frozen
            # clock); the open invoice is the customer's to pay.
            return
    # A latest invoice that is not open (an itemless resume leaves the
    # paid $0 trial invoice as latest — nothing was minted to pay) or is
    # absent satisfies the payment step: the parked update simply applies
    # (activate, clear pendings, roll — a no-op with no items).
    ctx.db.execute(
        "UPDATE subscriptions SET status = 'active', billing_cycle_anchor = ?,"
        " pending_setup_intent = NULL, pending_update = NULL WHERE id = ?",
        anchor,
        row["id"],
    )
    _roll_periods_to(ctx, row["id"], anchor)
    fresh = _re_read(ctx, row["id"])
    events.emit_event(ctx, type="customer.subscription.resumed", obj=_serialize(ctx, fresh))
    events.emit_event(
        ctx, type="customer.subscription.pending_update_applied", obj=_serialize(ctx, fresh)
    )


# --- the recovery hook and the unrouted walkers ------------------------------------------


def on_invoice_paid(ctx: seahaven.Ctx, invoice_id: str) -> dict[str, Any] | None:
    """The single recovery hook: a subscription in `incomplete`, `past_due`
    or `unpaid` whose LATEST invoice reached `paid` becomes `active` — no
    `subscriptions.update` required (billing_engine §1, resolved 2026-09-18)."""
    invoice = ctx.db.one("SELECT * FROM invoices WHERE id = ?", invoice_id)
    if invoice is None or invoice["parent_subscription"] is None:
        return None
    row = _re_read(ctx, invoice["parent_subscription"])
    if row["latest_invoice"] != invoice_id:
        return None
    # Any paid invoice consumes the row's parked once-coupons — the
    # trial-end invoice (probed, round 4's trail) and, symmetrically, a
    # renewal or a recovered invoice (round 5's update-path finding).
    _consume_once_discounts(ctx, row["id"])
    if row["status"] not in ("incomplete", "past_due", "unpaid"):
        return None
    old_body = _serialize(ctx, row)
    _set_status(ctx, row["id"], "active")
    fresh = _re_read(ctx, row["id"])
    body = _serialize(ctx, fresh)
    events.emit_event(
        ctx, type="customer.subscription.updated", obj=body, previous=_previous(old_body, body)
    )
    return body


def mark_overdue(ctx: seahaven.Ctx, invoice_id: str) -> dict[str, Any] | None:
    """An open invoice's `due_date` has passed (billing_engine §1's
    `due_date_passed` row): the customer turns `delinquent` ("passing the
    `invoice.due_date` will set this field to `true`", spec3
    `customer.delinquent`, 2026-08-26.dahlia), `invoice.overdue` is emitted,
    and when the invoice is the latest of an `active` `send_invoice`
    subscription that subscription becomes `past_due` with
    `customer.subscription.updated` (spec3 `subscription.status`: "If
    subscription `collection_method=send_invoice` it becomes `past_due` when
    its invoice is not paid by the due date"). `on_invoice_paid` already brings
    it back to `active` when the invoice is paid. Answers the subscription's
    new body, or None when no subscription moved.

    Time-driven, so never self-firing under this world's frozen clock
    (billing_engine §7): a caller who advances time calls it at the due date
    -- a company fixture's finishing pass
    (`fixtures_src/replay/finish.py` `mark_overdue_invoices`), or a test. The
    account's further deadline after which Stripe cancels the subscription or
    marks it `unpaid` is not modelled: an overdue `send_invoice` subscription
    stays `past_due` (declared in `tests/conformance/allowed_differences.py`).
    """
    invoice = _lookup.require_row(ctx, "invoices", "invoice", invoice_id, param="invoice")
    if invoice["status"] != "open" or invoice["due_date"] is None:
        raise seahaven.WorldBug(f"mark_overdue on an invoice with no open due date: {invoice_id}")
    if invoice["due_date"] > ctx.clock.iso():
        raise seahaven.WorldBug(f"mark_overdue before {invoice_id}'s due date")
    customers.set_delinquent(ctx, invoice["customer"], True)
    moved: dict[str, Any] | None = None
    sub_id = invoice["parent_subscription"]
    row = _re_read(ctx, sub_id) if sub_id is not None else None
    if (
        row is not None
        and row["latest_invoice"] == invoice_id
        and row["collection_method"] == "send_invoice"
        and row["status"] == "active"
    ):
        old_body = _serialize(ctx, row)
        _set_status(ctx, row["id"], "past_due")
        moved = _serialize(ctx, _re_read(ctx, row["id"]))
        events.emit_event(
            ctx,
            type="customer.subscription.updated",
            obj=moved,
            previous=_previous(old_body, moved),
        )
    invoicing.emit_invoice_event(ctx, "invoice.overdue", invoicing._re_read(ctx, invoice_id))
    return moved


#: The statuses a boundary can roll from: `trialing` ends its trial,
#: `active`/`past_due` renew, `unpaid` renews into drafts. Terminal rows
#: renew nothing ever; `paused` generates no invoices at all (§1's
#: distinction); `incomplete` bills nothing further until paid.
RENEWING_STATUSES = ("active", "past_due", "unpaid", "trialing")


def advance_cycle(ctx: seahaven.Ctx, sub_id: str) -> dict[str, Any]:
    """Roll one billing period at its boundary — fixture-generator and test
    only, never routed: nothing in a frozen-clock instance can reach a
    boundary on its own (billing_engine §7)."""
    row = _re_read(ctx, sub_id)
    if row["status"] not in RENEWING_STATUSES:
        raise seahaven.WorldBug(
            f"advance_cycle on a {row['status']!r} subscription: {sub_id!r} — "
            "terminal, paused and incomplete rows generate no renewal"
        )
    boundary = _period_end(ctx, sub_id)
    if boundary is None or _period_start(ctx, sub_id) is None:
        # the walker's own guard: an itemless subscription has no boundary
        # to roll (routed surfaces answer graceful shapes instead)
        raise seahaven.WorldBug(f"advance_cycle on an itemless subscription: {sub_id!r}")
    if row["status"] == "trialing":
        # Capture before the trial_end stamp: the emitted update's
        # previous_attributes must show the old trial end, which the
        # re-read row below would already have overwritten.
        ctx.db.execute("UPDATE subscriptions SET trial_end = ? WHERE id = ?", boundary, sub_id)
        trial_end_now(
            ctx,
            _re_read(ctx, sub_id),
            old_body=_serialize(ctx, row),
            # The natural boundary bills the cycle, looking back over the
            # trial (probed via the Stripe MCP, 2026-10-16), and the
            # boundary, not the frozen `now`, is the instant.
            boundary=boundary,
        )
        return _re_read(ctx, sub_id)
    if row["cancel_at_period_end"]:
        # The deferred cancel fires: no renewal invoice is generated. The
        # stored `canceled_at` is the request's instant and stands (spec3:
        # it reflects "the time of the most recent update request, not the
        # end of the subscription period"); only `ended_at` is the boundary
        # (probed via the Stripe MCP, 2026-10-16, on a `cancel_at` cancel
        # firing: `canceled_at` stays and `ended_at` is the `cancel_at`).
        # Only the flag's cancel fires here: a `cancel_at` instant without
        # the flag is not walked.
        ctx.db.execute(
            "UPDATE subscriptions SET status = 'canceled', ended_at = ? WHERE id = ?",
            boundary,
            sub_id,
        )
        events.emit_event(
            ctx,
            type="customer.subscription.deleted",
            obj=_serialize(ctx, _re_read(ctx, sub_id)),
        )
        return _re_read(ctx, sub_id)
    pause_loaded: object = _json.loads(row["pause_collection"])
    pause = pause_loaded if isinstance(pause_loaded, dict) else None
    unpaid = row["status"] == "unpaid"
    # billing_engine §1: a keep_as_draft pause leaves the cycle invoice in
    # `draft` (kept) — never finalized, never attempted, the behavioral
    # overlap with `unpaid`.
    #
    # UNPAID WINS over the pause behavior (billing_engine §1's unpaid row:
    # cycle invoices "stay draft — never finalized, never attempted"): a
    # void/mark_uncollectible pause has nothing to act on, because those
    # behaviors apply to finalized invoices, and an unpaid renewal never
    # becomes one. The draft stands untouched — the keep_as_draft cell
    # exactly — and no `marked_uncollectible_at` stamp exists to write:
    # §2's stamp marks the open -> uncollectible transition, which this
    # cell never performs.
    keep_draft = unpaid or (pause is not None and pause.get("behavior") == "keep_as_draft")
    previous_start = _period_start(ctx, sub_id)
    # Roll first, invoice after (https://github.com/Kiln-AI/stripe_world/issues/12): a licensed
    # price bills in advance, so the renewal's lines carry the period that STARTS at the
    # boundary (unprobed — no renewal body is recorded; the trial-end paths' probed ordering
    # applied). The item periods must already say so, because a draft renewal's rebuild, a
    # later proration's credited back-link and the paid hook's update event all read them.
    _roll_periods_to(ctx, sub_id, boundary)
    invoice = _cycle_invoice(
        ctx,
        row,
        billing_reason="subscription_cycle",
        # The unpaid and kept-draft cases never auto-advance.
        auto_advance=not keep_draft,
        finalize=not keep_draft,
        # The invoice's own period looks back over the interval that just
        # closed (the recorded rule: current window start to the invoice
        # moment; Stripe's docs: a subscription invoice's period "looks back
        # one period"), not the instant it was generated at — the degenerate
        # period of an invoice a call mints (a create, an update-driven
        # trial end, a resume) is not a boundary's.
        period_start=previous_start,
        period_end=boundary,
    )
    _set_latest_invoice(ctx, sub_id, invoice["id"])
    if keep_draft:
        pass  # the draft stands: unpaid and keep_as_draft never touch it
    elif pause is not None and pause.get("behavior") == "void":
        invoicing.void_invoice(ctx, invoice["id"])
    elif pause is not None and pause.get("behavior") == "mark_uncollectible":
        invoicing.mark_uncollectible_invoice(ctx, invoice["id"])
    elif row["collection_method"] == "charge_automatically":
        outcome = invoicing.pay_invoice(ctx, invoice["id"], sub_row=row, automatic=True)
        if outcome["outcome"] != "paid":
            _set_status(ctx, sub_id, "past_due")
    return _re_read(ctx, sub_id)


def expire_incomplete(ctx: seahaven.Ctx, sub_id: str) -> dict[str, Any]:
    """incomplete -> incomplete_expired at the 23-hour mark — fixture and
    test only (the timer cannot self-fire; billing_engine §7). The open
    invoice is voided and no further invoice is ever generated."""
    row = _re_read(ctx, sub_id)
    if row["status"] != "incomplete":
        raise seahaven.WorldBug(f"expire_incomplete on a {row['status']!r} subscription")
    old_body = _serialize(ctx, row)
    now = ctx.clock.iso()
    if row["latest_invoice"] is not None:
        invoice = _lookup.require_row(
            ctx, "invoices", "invoice", row["latest_invoice"], param="invoice"
        )
        if invoice["status"] == "open":
            invoicing.void_invoice(ctx, invoice["id"])
    ctx.db.execute(
        "UPDATE subscriptions SET status = 'incomplete_expired', ended_at = ? WHERE id = ?",
        now,
        sub_id,
    )
    fresh = _re_read(ctx, sub_id)
    body = _serialize(ctx, fresh)
    events.emit_event(
        ctx, type="customer.subscription.updated", obj=body, previous=_previous(old_body, body)
    )
    return fresh
