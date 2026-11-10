"""The coupons slice: the one unprefixed, caller-suppliable id in the world.

Refusals, defaults and the minted id shape are pinned by live probe at
`2026-08-26.dahlia` (Phase 7, 2026-09-20): the percent/amount XOR with its
two bespoke messages, `amount_off`'s currency requirement, `repeating`'s
duration_in_months requirement (which names `param: duration`), the
redeem_by-in-the-past refusal, the 0.01 floor on `percent_off`, and the
`resource_already_exists` refusal for a taken custom id. `applies_to` and
`currency_options` are accepted and stored but never serialized — no recorded
response body carries either. The soft delete zeroes `valid` (the
`coupon.deleted` snapshot shows `valid: false`) and a later retrieve is a
404, both probed.

`valid` is answered by `is_valid` at read time, against the reading call's
clock (the schema comment on `coupons` says why the column alone cannot be
the answer). Each discount minted from a coupon is one redemption (`redeem`):
`times_redeemed` counts it and the stored `valid` is recomputed with it
(https://github.com/Kiln-AI/stripe_world/issues/13).
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import seahaven

from seahaven_stripe_world import _ids, _json, _seq, _time
from seahaven_stripe_world.dispatch.params import Param, ParamSpec
from seahaven_stripe_world.dispatch.resource import (
    DeleteSpec,
    ListFilter,
    ResourceSpec,
    register,
)
from seahaven_stripe_world.resources import _lookup, events
from seahaven_stripe_world.serialize.fields import FieldMap, presence_sets, serializer_for
from seahaven_stripe_world.stripe_errors import invalid_request

if TYPE_CHECKING:
    from seahaven_stripe_world.dispatch.response import Request

__all__ = ["FIELDS", "SPEC", "is_valid", "redeem"]

_DURATIONS = ("forever", "once", "repeating")

COUPON_CREATE = ParamSpec(
    op_id="PostCoupons",
    body=(
        Param(name="amount_off", kind="integer", minimum=1),
        Param(
            name="applies_to",
            kind="object",
            shape=(
                Param(
                    name="products",
                    kind="array",
                    item=Param(name="", kind="id", id_prefixes=("prod_",)),
                    required=True,
                ),
            ),
        ),
        Param(name="currency", kind="string", max_length=5_000),
        Param(
            name="currency_options",
            kind="map",
            item=Param(name="", kind="object", shape=(Param(name="amount_off", kind="integer"),)),
        ),
        Param(name="duration", kind="literal", choices=_DURATIONS),
        Param(name="duration_in_months", kind="integer", minimum=1),
        Param(name="id", kind="string", max_length=5_000),
        Param(name="max_redemptions", kind="integer", minimum=1),
        Param(name="name", kind="string", max_length=5_000, unset_with_empty_string=True),
        Param(name="percent_off", kind="number"),
        Param(name="redeem_by", kind="timestamp"),
    ),
    metadata=True,
)

COUPON_UPDATE = ParamSpec(
    op_id="PostCouponsCoupon",
    path=("coupon",),
    body=(
        Param(
            name="currency_options",
            kind="map",
            item=Param(name="", kind="object", shape=(Param(name="amount_off", kind="integer"),)),
        ),
        Param(name="name", kind="string", max_length=5_000, unset_with_empty_string=True),
    ),
    metadata=True,
)

COUPON_LIST = ParamSpec(op_id="GetCoupons", paginated=True)

COUPON_RETRIEVE = ParamSpec(op_id="GetCouponsCoupon", path=("coupon",))

COUPON_DELETE = ParamSpec(op_id="DeleteCouponsCoupon", path=("coupon",), expand=False)

always_present, omit_when_none = presence_sets("coupon")


def is_valid(row: Mapping[str, Any], now: str) -> bool:
    """Stripe's `valid` at `now` (spec3: "Taking account of the above
    properties, whether this coupon can still be applied to a customer"):
    not deleted, `redeem_by` not yet reached, and `times_redeemed` under
    `max_redemptions`. The TEXT timestamps compare in canonical form."""
    return (
        not row["deleted"]
        and (row["redeem_by"] is None or now < row["redeem_by"])
        and (row["max_redemptions"] is None or row["times_redeemed"] < row["max_redemptions"])
    )


def redeem(ctx: seahaven.Ctx, coupon_id: str) -> None:
    """Count one redemption of `coupon_id`, and store `valid` as it now
    stands, so the column agrees with the API as of this write."""
    ctx.db.execute("UPDATE coupons SET times_redeemed = times_redeemed + 1 WHERE id = ?", coupon_id)
    row = _lookup.require_row(ctx, "coupons", "coupon", coupon_id, param="coupon")
    ctx.db.execute(
        "UPDATE coupons SET valid = ? WHERE id = ?", int(is_valid(row, ctx.clock.iso())), coupon_id
    )


FIELDS = FieldMap(
    object="coupon",
    table="coupons",
    columns={
        "id": "id",
        "created": "created",
        "amount_off": "amount_off",
        "currency": "currency",
        "duration": "duration",
        "duration_in_months": "duration_in_months",
        "max_redemptions": "max_redemptions",
        "metadata": "metadata",
        "name": "name",
        "percent_off": "percent_off",
        "redeem_by": "redeem_by",
        "times_redeemed": "times_redeemed",
    },
    timestamps=frozenset({"created", "redeem_by"}),
    json_columns=frozenset({"metadata"}),
    decimals=frozenset({"percent_off"}),
    constants={
        "applies_to": None,
        "currency_options": None,
    },
    derived={"valid": lambda ctx, row: is_valid(row, ctx.clock.iso())},
    always_present=always_present,
    omit_when_none=omit_when_none,
)

_serialize_row = serializer_for(FIELDS)


def _serialize(ctx: seahaven.Ctx, row: Mapping[str, Any]) -> dict[str, Any]:
    """An archived coupon (Q-47) answers with the id it was created under."""
    body = _serialize_row(ctx, row)
    if isinstance(body.get("id"), str):
        body["id"] = public_coupon_id(body["id"])
    return body


def _mint(ctx: seahaven.Ctx, supplied: str | None) -> str:
    return _ids.coupon_id(ctx, supplied)


def _before_create(ctx: seahaven.Ctx, req: Request, cols: dict[str, Any]) -> dict[str, Any]:
    params = req.params
    has_amount = params.get("amount_off") is not None
    has_percent = params.get("percent_off") is not None
    if not has_amount and not has_percent:
        # Probed verbatim: `code: parameter_missing`, no `param`.
        raise invalid_request(
            "Must provide percent_off or amount_off.",
            code="parameter_missing",
            pre_execution=True,
        )
    if has_amount and has_percent:
        # Probed verbatim: no code, no param.
        raise invalid_request(
            "Received both percent_off and amount_off parameters. Please pass in only one.",
            pre_execution=True,
        )
    if has_amount and params.get("currency") is None:
        # Probed verbatim: param names the currency, message has no period.
        raise invalid_request(
            "You must pass currency when passing amount_off",
            param="currency",
            pre_execution=True,
        )
    duration = params.get("duration") or "once"
    cols["duration"] = duration
    if duration == "repeating" and params.get("duration_in_months") is None:
        # Probed verbatim: the param named is `duration`, not
        # `duration_in_months` — Stripe's own inconsistency, kept as recorded.
        raise invalid_request(
            "The duration_in_months param must be set when creating a coupon "
            "with a repeating duration",
            param="duration",
            pre_execution=True,
        )
    if has_percent:
        percent = params["percent_off"]
        if percent < 0.01:
            # Probed verbatim for 0: the value prints as a Ruby float and the
            # bound is quoted — `'0.0'`.
            raise invalid_request(
                f"This value must be greater than or equal to 0.01 "
                f"(it currently is '{float(percent)}').",
                param="percent_off",
                pre_execution=True,
            )
        cols["percent_off"] = _json.decimal_text(percent)
        if params.get("currency_options") is not None:
            # Probed verbatim: a percent coupon carries no per-currency
            # amounts, and the refusal outranks the map's own validation.
            raise invalid_request(
                "You may only specify one of these parameters: currency_options, percent_off.",
                param="currency_options",
                pre_execution=True,
            )
    supplied = params.get("id")
    holder = (
        ctx.db.one("SELECT id, deleted FROM coupons WHERE id = ?", supplied)
        if supplied is not None
        else None
    )
    if holder is not None and not holder["deleted"]:
        # Probed verbatim: `resource_already_exists`, no param.
        raise invalid_request(
            "Coupon already exists.",
            code="resource_already_exists",
            pre_execution=True,
        )
    if params.get("redeem_by") is not None and params["redeem_by"] <= ctx.clock.iso():
        # Probed verbatim, value embedded: the comparison is on the canonical
        # TEXT timestamp, which sorts correctly.
        unix = _time.to_unix(params["redeem_by"])
        raise invalid_request(
            f"The parameter `redeem_by` expects a unix timestamp representing a "
            f"date and time in the future. You specified the value `{unix}` which is "
            f"in the past.",
            param="redeem_by",
            pre_execution=True,
        )
    cols.setdefault("valid", 1)
    for key in ("applies_to", "currency_options"):
        if params.get(key) is not None:
            cols[key] = _json.dumps(params[key])
    if holder is not None:
        # Every refusal above has run: only now may the deleted holder move aside.
        _archive_deleted(ctx, holder["id"])
    return cols


def _before_update(ctx: seahaven.Ctx, req: Request, sets: dict[str, Any]) -> dict[str, Any]:
    if "currency_options" in sets:
        sets["currency_options"] = _lookup.merge_json_map(
            ctx,
            "coupons",
            req.path_params["coupon"],
            "currency_options",
            req.params.get("currency_options") or {},
        )
    return sets


#: Marks an archived coupon row's internal key: `<id><mark><n>`. The mark is outside the
#: coupon id alphabet, so no request can name an archived row.
_ARCHIVE_MARK = "\x1fdeleted:"


def public_coupon_id(stored: str) -> str:
    """The id a stored coupon reference answers with: an archived row's key names the
    coupon id it was created under (Q-47)."""
    return stored.split(_ARCHIVE_MARK, 1)[0]


def _archive_deleted(ctx: seahaven.Ctx, coupon_id: str) -> None:
    """Q-47: a deleted coupon's id is reusable (recorded, D-027 cassette
    q47_coupon_id_reuse_after_delete: create, delete, create the same id → 200, a fresh
    coupon). The tombstone moves to an internal key, and the promotion codes made for it
    follow it, so they stay inactive and unreactivatable (Q-19) and keep naming the old id
    (`promotion_codes._promotion_wrapper`). Discounts that recorded the id in JSON keep the bare
    id, which now resolves to the new coupon (unrecorded). Foreign keys are immediate, so
    the copy is written before the codes move and the original is removed last."""
    count = ctx.db.one(
        "SELECT COUNT(*) AS n FROM coupons WHERE id LIKE ? ESCAPE '!'",
        coupon_id.replace("!", "!!").replace("%", "!%").replace("_", "!_") + _ARCHIVE_MARK + "%",
    )
    archive_id = f"{coupon_id}{_ARCHIVE_MARK}{(count['n'] if count else 0) + 1}"
    held = ctx.db.one("SELECT * FROM coupons WHERE id = ?", coupon_id)
    if held is None:
        raise seahaven.WorldBug(f"coupon {coupon_id!r} vanished while being archived")
    row = dict(held)
    row["id"] = archive_id
    row["x_seq"] = _seq.next_seq(ctx, "coupons")
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    ctx.db.execute(f"INSERT INTO coupons ({columns}) VALUES ({marks})", *row.values())
    ctx.db.execute("UPDATE promotion_codes SET coupon = ? WHERE coupon = ?", archive_id, coupon_id)
    # Discounts minted from the deleted coupon keep its terms (Stripe: deleting a coupon does
    # not affect discounts already applied), so their stored source follows the archive.
    for table, column in _DISCOUNT_COLUMNS:
        for held in ctx.db.rows(
            f"SELECT id, {column} AS stored FROM {table} WHERE {column} LIKE ?",
            f"%{_json.dumps(coupon_id)}%",
        ):
            loaded = _json.loads(held["stored"])
            moved = _repoint(loaded, coupon_id, archive_id)
            if moved != loaded:
                ctx.db.execute(
                    f"UPDATE {table} SET {column} = ? WHERE id = ?", _json.dumps(moved), held["id"]
                )
    ctx.db.execute("DELETE FROM coupons WHERE id = ?", coupon_id)


#: Where a discount object (with its `source.coupon`) is stored inline.
_DISCOUNT_COLUMNS = (
    ("customers", "discount"),
    ("subscriptions", "discounts"),
    ("subscription_items", "discounts"),
    ("invoices", "discounts"),
    ("invoiceitems", "discounts"),
)


def _repoint(stored: Any, coupon_id: str, archive_id: str) -> Any:
    """`stored` with every discount object minted from `coupon_id` naming `archive_id`."""
    if isinstance(stored, list):
        return [_repoint(item, coupon_id, archive_id) for item in stored]
    if isinstance(stored, dict):
        source = stored.get("source")
        if isinstance(source, dict) and source.get("coupon") == coupon_id:
            return {**stored, "source": {**source, "coupon": archive_id}}
    return stored


def _archive_promotion_codes(ctx: seahaven.Ctx, coupon: Mapping[str, Any]) -> None:
    """Q-19: a deleted coupon's promotion codes go inactive, each with its
    `promotion_code.updated` event, so their code text is free for a new code
    (https://docs.stripe.com/billing/subscriptions/coupons#promotion-codes: "if the underlying
    coupon ... becomes invalid, all of its promotion codes become permanently inactive").
    Unprobed: the event order against `coupon.deleted`, and whether real Stripe emits one."""
    from seahaven_stripe_world.resources import promotion_codes

    for row in ctx.db.rows(
        "SELECT * FROM promotion_codes WHERE coupon = ? AND active = 1 ORDER BY x_seq",
        coupon["id"],
    ):
        ctx.db.execute("UPDATE promotion_codes SET active = 0 WHERE id = ?", row["id"])
        fresh = _lookup.require_row(
            ctx, "promotion_codes", "promotion code", row["id"], param="promotion_code"
        )
        events.emit_event(
            ctx,
            type="promotion_code.updated",
            obj=promotion_codes.SPEC.serializer(ctx, fresh),
            previous={"active": True},
        )


SPEC = register(
    ResourceSpec(
        object="coupon",
        table="coupons",
        id_prefix="",
        collection_url="/v1/coupons",
        serializer=_serialize,
        columns=tuple(FIELDS.columns),
        # The unprefixed, caller-suppliable id: `coupon_id` mints or adopts.
        mint_id=_mint,
        # Probed: a missing coupon path id keeps the placeholder
        # (`No such coupon: 'NOPE123'`, param coupon).
        missing_path_param=None,
        list_filters=(ListFilter(name="created", column="created", kind="range"),),
        creatable=COUPON_CREATE,
        updatable=COUPON_UPDATE,
        # Probed (Phase 7): the soft delete also zeroes `valid` (the
        # `coupon.deleted` snapshot carries `valid: false`), and a later
        # retrieve of the tombstone is a 404, not the customers' stub.
        delete=DeleteSpec(
            mode="soft",
            zero_columns=("valid",),
            deleted_retrieve="missing",
            after=_archive_promotion_codes,
        ),
        metadata=True,
        before_create=_before_create,
        before_update=_before_update,
        created_event="coupon.created",
        updated_event="coupon.updated",
        deleted_event="coupon.deleted",
    )
)
