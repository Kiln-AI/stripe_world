"""Discount objects, rebuilt for `expand[]` from the inline objects that own them.

A discount has no table (`components/data_model.md` §6) and no route: spec3's
`discount.id` at `2026-08-26.dahlia` reads "Discounts can't be fetched by ID.
Use `expand[]=discounts` in API calls to expand discount IDs in an array." The
world stores each discount whole -- `{id, object, source, start, end}` -- inside
the `discounts` column of the subscription it was applied to, and copies it
onto every invoice it discounted (`subscription_lifecycle._discount_object`).
Every discount this world mints comes from a subscription's `discounts[]`
(create or update), so a discount is always subscription-scoped:

- `subscription` is that subscription and `customer` its customer;
- `invoice` stays null even when read through an invoice, because spec3 sets it
  only for a coupon "applied directly to a particular invoice";
- `invoice_item` and `subscription_item` are null (no item-level discounts are
  accepted), `promotion_code` is null (no promotion code is ever redeemed into a
  discount here), and `checkout_session` and `customer_account` are null.

At dahlia the coupon sits under `source.coupon` (spec3 `discount_source`), not at
the top level, so `expand[]=discounts.source.coupon` is the path to the coupon
object and a bare `discounts` already shows the coupon's id.
"""

from collections.abc import Sequence
from typing import Any, Final

import seahaven

from seahaven_stripe_world import _json

__all__ = ["resolve"]

_CHUNK: Final = 500


def resolve(ctx: seahaven.Ctx, ids: Sequence[str]) -> dict[str, dict[str, object]]:
    """The Discount object for each of `ids`, batched: one statement per owner table.

    The stored object is read from a subscription first and, failing that, from
    an invoice -- a `once` discount consumed by its first paid invoice, or one
    that ended and was pruned, lives on only there. An id found nowhere is this
    world's bug: the serializer emitted it from a row it had just read.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    found: dict[str, dict[str, object]] = {}
    for start in range(0, len(wanted), _CHUNK):
        chunk = wanted[start : start + _CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        for row in ctx.db.rows(
            "SELECT s.id AS subscription, s.customer AS customer, d.value AS stored"
            " FROM subscriptions AS s, json_each(s.discounts) AS d"
            f" WHERE json_extract(d.value, '$.id') IN ({placeholders})",
            *chunk,
        ):
            _keep(found, row)
        rest = [value for value in chunk if value not in found]
        if not rest:
            continue
        placeholders = ", ".join("?" for _ in rest)
        for row in ctx.db.rows(
            "SELECT i.parent_subscription AS subscription, i.customer AS customer,"
            " d.value AS stored"
            " FROM invoices AS i, json_each(i.discounts) AS d"
            f" WHERE json_extract(d.value, '$.id') IN ({placeholders})"
            " ORDER BY i.x_seq",
            *rest,
        ):
            _keep(found, row)
    missing = [value for value in wanted if value not in found]
    if missing:
        raise seahaven.WorldBug(f"dangling reference into 'discount': {missing}")
    return found


def _keep(found: dict[str, dict[str, object]], row: Any) -> None:
    stored = _json.loads(row["stored"])
    if not isinstance(stored, dict) or stored.get("id") in found:
        return
    found[str(stored["id"])] = _discount(stored, row["customer"], row["subscription"])


def _discount(stored: dict[str, Any], customer: str, subscription: str | None) -> dict[str, object]:
    """The full spec3 `discount` shape around a stored inline object."""
    source = stored.get("source")
    return {
        "id": stored["id"],
        "object": "discount",
        "checkout_session": None,
        "customer": customer,
        "customer_account": None,
        "end": stored.get("end"),
        "invoice": stored.get("invoice"),
        "invoice_item": None,
        "promotion_code": stored.get("promotion_code"),
        "source": _public_source(source),
        "start": stored["start"],
        "subscription": subscription,
        "subscription_item": None,
    }


def _public_source(source: object) -> dict[str, object]:
    """The stored source, naming the coupon id it was minted from even when that coupon was
    deleted and its id reused (Q-47: the stored reference is the archived row's key)."""
    from seahaven_stripe_world.resources.coupons import public_coupon_id

    if not isinstance(source, dict):
        return {"type": "coupon", "coupon": None}
    public = dict(source)
    if isinstance(public.get("coupon"), str):
        public["coupon"] = public_coupon_id(public["coupon"])
    return public
