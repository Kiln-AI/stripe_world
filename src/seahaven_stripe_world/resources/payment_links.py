"""Payment Links (stripe-bench decision D-025, QUIRKS Q-04a): the five operations the real
Stripe MCP catalogues — `PostPaymentLinks`, `GetPaymentLinks`, `GetPaymentLinksPaymentLink`,
`PostPaymentLinksPaymentLink`, `GetPaymentLinksPaymentLinkLineItems` (`mcp_catalogue.jsonl`,
probed 2026-09-23). Nothing else of Checkout is routed: a link here is the shareable object
and its line items, and no checkout session is ever completed against it.

Shapes are spec3's `payment_link` and `item` at `2026-08-26.dahlia`. The defaults a create
answers with are recorded (D-027 cassette d027_payment_links): `after_completion` a hosted
confirmation, `billing_address_collection: auto`, `customer_creation: if_required`,
`payment_method_collection: if_required` for a one-time link and `always` for a recurring one,
`submit_type: auto`, `invoice_creation` disabled for both, `subscription_data` (recurring only)
with `trial_settings.end_behavior.missing_payment_method: create_invoice`, `optional_items`
absent, and a line item's `metadata` null. Id shapes follow Stripe's own docs examples:
`plink_` in the 24-character form and `li_NpsHNiHSaDeU0X` (14 characters) for a line item; the
test-mode URL is `https://buy.stripe.com/test_<23>`.

The request surface is the core of the object. `price_data`, `optional_items`, `custom_fields`,
`shipping_*`, `subscription_data`, `payment_intent_data`, `automatic_tax`, `consent_collection`,
`payment_method_types`/`options`, `name_collection`, Connect's `on_behalf_of`/`transfer_data`/
`application_fee_*` and `currency` are cut: they answer `parameter_unknown` rather than being
silently accepted.
"""

from collections.abc import Mapping
from typing import Any

import seahaven

from seahaven_stripe_world import _ids, _json, _seq
from seahaven_stripe_world.dispatch.params import Param, ParamSpec
from seahaven_stripe_world.dispatch.resource import ListFilter, ResourceSpec, Scope, register
from seahaven_stripe_world.dispatch.response import Request
from seahaven_stripe_world.resources import _lookup, events, prices
from seahaven_stripe_world.serialize.expand import InlineList, register_inline_list
from seahaven_stripe_world.serialize.fields import (
    OMIT,
    FieldMap,
    instance_livemode,
    presence_sets,
    serializer_for,
)
from seahaven_stripe_world.stripe_errors import invalid_request, resource_missing

__all__ = [
    "LINE_ITEMS_SCOPE",
    "LINE_ITEM_SPEC",
    "PAYMENT_LINK_CREATE",
    "PAYMENT_LINK_LINE_ITEMS",
    "PAYMENT_LINK_LIST",
    "PAYMENT_LINK_RETRIEVE",
    "PAYMENT_LINK_UPDATE",
    "SPEC",
    "create",
    "update",
]

#: "Up to 20 line items are supported" (spec3, `line_items`).
MAX_LINE_ITEMS = 20
#: Recorded test URLs carry 23 characters after `test_` (D-027 cassette d027_payment_links:
#: 18 that vary per link, then 5 whose structure is not known; all drawn here).
_URL_TOKEN_LENGTH = 23

_ADJUSTABLE_QUANTITY = Param(
    name="adjustable_quantity",
    kind="object",
    shape=(
        Param(name="enabled", kind="boolean", required=True),
        Param(name="maximum", kind="integer", minimum=1, maximum=999_999),
        Param(name="minimum", kind="integer", minimum=0, maximum=999_998),
    ),
)

_AFTER_COMPLETION = Param(
    name="after_completion",
    kind="object",
    shape=(
        Param(
            name="hosted_confirmation",
            kind="object",
            shape=(Param(name="custom_message", kind="string", max_length=500),),
        ),
        Param(
            name="redirect",
            kind="object",
            shape=(Param(name="url", kind="string", max_length=2_048, required=True),),
        ),
        Param(
            name="type",
            kind="literal",
            choices=("hosted_confirmation", "redirect"),
            required=True,
        ),
    ),
)

_COMMON_BODY = (
    _AFTER_COMPLETION,
    Param(name="allow_promotion_codes", kind="boolean"),
    Param(name="billing_address_collection", kind="literal", choices=("auto", "required")),
    Param(name="customer_creation", kind="literal", choices=("always", "if_required")),
    Param(name="inactive_message", kind="string", max_length=500, unset_with_empty_string=True),
    Param(
        name="invoice_creation",
        kind="object",
        shape=(Param(name="enabled", kind="boolean", required=True),),
    ),
    Param(name="payment_method_collection", kind="literal", choices=("always", "if_required")),
    Param(
        name="phone_number_collection",
        kind="object",
        shape=(Param(name="enabled", kind="boolean", required=True),),
    ),
    Param(
        name="restrictions",
        kind="object",
        unset_with_empty_string=True,
        shape=(
            Param(
                name="completed_sessions",
                kind="object",
                required=True,
                shape=(Param(name="limit", kind="integer", minimum=1, required=True),),
            ),
        ),
    ),
    Param(
        name="submit_type",
        kind="literal",
        choices=("auto", "book", "donate", "pay", "subscribe"),
    ),
    Param(
        name="tax_id_collection",
        kind="object",
        shape=(
            Param(name="enabled", kind="boolean", required=True),
            Param(name="required", kind="literal", choices=("if_supported", "never")),
        ),
    ),
)

PAYMENT_LINK_CREATE = ParamSpec(
    op_id="PostPaymentLinks",
    body=(
        Param(
            name="line_items",
            kind="array",
            required=True,
            item=Param(
                name="",
                kind="object",
                shape=(
                    _ADJUSTABLE_QUANTITY,
                    # `price_data` is cut, so `price` is the only way to name what is sold.
                    Param(name="price", kind="id", id_prefixes=("price_",), required=True),
                    Param(name="quantity", kind="integer", minimum=0, required=True),
                ),
            ),
        ),
        *_COMMON_BODY,
    ),
    metadata=True,
)

PAYMENT_LINK_UPDATE = ParamSpec(
    op_id="PostPaymentLinksPaymentLink",
    path=("payment_link",),
    body=(
        Param(name="active", kind="boolean"),
        Param(
            name="line_items",
            kind="array",
            item=Param(
                name="",
                kind="object",
                shape=(
                    _ADJUSTABLE_QUANTITY,
                    Param(name="id", kind="id", id_prefixes=("li_",), required=True),
                    Param(name="quantity", kind="integer", minimum=0),
                ),
            ),
        ),
        *_COMMON_BODY,
    ),
    metadata=True,
)

PAYMENT_LINK_LIST = ParamSpec(
    op_id="GetPaymentLinks",
    paginated=True,
    body=(Param(name="active", kind="boolean"),),
)

PAYMENT_LINK_RETRIEVE = ParamSpec(op_id="GetPaymentLinksPaymentLink", path=("payment_link",))

PAYMENT_LINK_LINE_ITEMS = ParamSpec(
    op_id="GetPaymentLinksPaymentLinkLineItems",
    path=("payment_link",),
    paginated=True,
)

# --- the serializers ------------------------------------------------------------------

_DEFAULT_AFTER_COMPLETION: dict[str, Any] = {
    "hosted_confirmation": {"custom_message": None},
    "type": "hosted_confirmation",
}
_DEFAULT_CUSTOM_TEXT: dict[str, Any] = {
    "after_submit": None,
    "shipping_address": None,
    "submit": None,
    "terms_of_service_acceptance": None,
}
_DEFAULT_INVOICE_DATA: dict[str, Any] = {
    "account_tax_ids": None,
    "custom_fields": None,
    "description": None,
    "footer": None,
    "issuer": None,
    "metadata": {},
    "rendering_options": None,
}

always_present, omit_when_none = presence_sets("payment_link")

FIELDS = FieldMap(
    object="payment_link",
    table="payment_links",
    columns={
        "id": "id",
        "active": "active",
        "after_completion": "after_completion",
        "allow_promotion_codes": "allow_promotion_codes",
        "billing_address_collection": "billing_address_collection",
        "currency": "currency",
        "custom_text": "custom_text",
        "customer_creation": "customer_creation",
        "inactive_message": "inactive_message",
        "invoice_creation": "invoice_creation",
        "metadata": "metadata",
        "payment_method_collection": "payment_method_collection",
        "phone_number_collection": "phone_number_collection",
        "restrictions": "restrictions",
        "submit_type": "submit_type",
        "subscription_data": "subscription_data",
        "tax_id_collection": "tax_id_collection",
        "url": "url",
    },
    json_columns=frozenset(
        {
            "after_completion",
            "custom_text",
            "invoice_creation",
            "metadata",
            "phone_number_collection",
            "restrictions",
            "subscription_data",
            "tax_id_collection",
        }
    ),
    booleans=frozenset({"active", "allow_promotion_codes"}),
    constants={
        "application": None,
        "application_fee_amount": None,
        "application_fee_percent": None,
        "automatic_tax": {"enabled": False, "liability": None},
        "consent_collection": None,
        "custom_fields": [],
        "managed_payments": None,
        "on_behalf_of": None,
        # Recorded absent (not required by spec3).
        "optional_items": OMIT,
        "payment_intent_data": None,
        "payment_method_options": None,
        "payment_method_types": None,
        "shipping_address_collection": None,
        "shipping_options": [],
        "transfer_data": None,
        # Includable: present only under `expand[]=line_items` (INLINE_LISTS below).
        "line_items": OMIT,
    },
    always_present=always_present,
    omit_when_none=omit_when_none,
)

_serialize = serializer_for(FIELDS)


def _line_item_body(ctx: seahaven.Ctx, row: Mapping[str, Any]) -> dict[str, Any]:
    price_row = _lookup.require_row(ctx, "prices", "price", row["price"], param="price")
    product = _lookup.require_row(ctx, "products", "product", price_row["product"], param="product")
    subtotal = int(price_row["unit_amount"] or 0) * int(row["quantity"])
    loaded: object = _json.loads(row["adjustable_quantity"])
    adjustable = loaded if isinstance(loaded, dict) else None
    body: dict[str, Any] = {
        "id": row["id"],
        "object": "item",
        "adjustable_quantity": adjustable,
        "amount_discount": 0,
        "amount_subtotal": subtotal,
        "amount_tax": 0,
        "amount_total": subtotal,
        "currency": price_row["currency"],
        "description": product["name"],
        "metadata": None,  # recorded null
        "price": prices.SPEC.serializer(ctx, price_row),
        "quantity": row["quantity"],
    }
    return body


SPEC = register(
    ResourceSpec(
        object="payment_link",
        table="payment_links",
        id_prefix="plink_",
        collection_url="/v1/payment_links",
        serializer=_serialize,
        columns=tuple(FIELDS.columns),
        list_filters=(ListFilter(name="active", column="active", kind="boolean"),),
        metadata=True,
        created_event="payment_link.created",
        updated_event="payment_link.updated",
    )
)

#: The `item` rows behind `GET /v1/payment_links/{id}/line_items` and `expand[]=line_items`,
#: oldest-first: a link's items read in the order its create named them.
LINE_ITEM_SPEC = register(
    ResourceSpec(
        object="item",
        table="payment_link_line_items",
        id_prefix="li_",
        collection_url="/v1/payment_links/{payment_link}/line_items",
        serializer=_line_item_body,
        columns=("id", "payment_link", "price", "quantity", "adjustable_quantity"),
        list_ascending=True,
        metadata=False,
    )
)

LINE_ITEMS_SCOPE = Scope(path_param="payment_link", column="payment_link", parent=SPEC)

register_inline_list(
    "payment_link",
    "line_items",
    InlineList(
        child_object="item",
        scope_column="payment_link",
        url_template="/v1/payment_links/{id}/line_items",
        ascending=True,
    ),
)

# --- the handlers ---------------------------------------------------------------------


def _adjustable(value: Mapping[str, Any] | None) -> str | None:
    if value is None:
        return None
    if (
        value.get("enabled")
        and "minimum" in value
        and "maximum" in value
        and value["minimum"] > value["maximum"]
    ):
        # Unprobed spelling (declared): the refusal is certain, its words are not.
        raise invalid_request(
            "The `adjustable_quantity[minimum]` must be less than or equal to "
            "`adjustable_quantity[maximum]`."
        )
    return _json.dumps(
        {
            "enabled": bool(value["enabled"]),
            "maximum": value.get("maximum"),
            "minimum": value.get("minimum"),
        }
    )


def _common_columns(params: Mapping[str, Any], *, recurring: bool) -> dict[str, Any]:
    """The columns `_COMMON_BODY` sets, in their stored form, for the keys present."""
    cols: dict[str, Any] = {}
    if "after_completion" in params:
        after = dict(params["after_completion"])
        if after["type"] == "redirect" and "redirect" not in after:
            raise invalid_request(
                "Missing required param: after_completion[redirect].",
                code="parameter_missing",
                param="after_completion[redirect]",
            )
        stored: dict[str, Any] = {"type": after["type"]}
        if after["type"] == "redirect":
            stored["redirect"] = {"url": after["redirect"]["url"]}
        else:
            confirmation = dict(after.get("hosted_confirmation") or {})
            stored["hosted_confirmation"] = {"custom_message": confirmation.get("custom_message")}
        cols["after_completion"] = _json.dumps(stored)
    for key in ("allow_promotion_codes",):
        if key in params:
            cols[key] = int(params[key])
    for key in (
        "billing_address_collection",
        "customer_creation",
        "inactive_message",
        "payment_method_collection",
        "submit_type",
    ):
        if key in params:
            cols[key] = params[key]
    if "invoice_creation" in params:
        if recurring:
            # Invoices for a subscription link are the subscription's own.
            raise invalid_request(
                "You can only set `invoice_creation` when your payment link is in "
                "`payment` mode (all line items are one-time prices).",
                param="invoice_creation",
            )
        cols["invoice_creation"] = _json.dumps(
            {
                "enabled": bool(params["invoice_creation"]["enabled"]),
                "invoice_data": dict(_DEFAULT_INVOICE_DATA),
            }
        )
    if "phone_number_collection" in params:
        cols["phone_number_collection"] = _json.dumps(
            {"enabled": bool(params["phone_number_collection"]["enabled"])}
        )
    if "restrictions" in params:
        restrictions = params["restrictions"]
        cols["restrictions"] = (
            None
            if restrictions is None
            else _json.dumps(
                {
                    "completed_sessions": {
                        "count": 0,
                        "limit": restrictions["completed_sessions"]["limit"],
                    }
                }
            )
        )
    if "tax_id_collection" in params:
        tax_ids = params["tax_id_collection"]
        enabled = bool(tax_ids["enabled"])
        cols["tax_id_collection"] = _json.dumps(
            {
                "enabled": enabled,
                "required": tax_ids.get("required", "never"),
            }
        )
    return cols


def _url(ctx: seahaven.Ctx) -> str:
    token = "".join(_ids.stream(ctx).choice(_ids.ID_ALPHABET) for _ in range(_URL_TOKEN_LENGTH))
    mode = "" if instance_livemode(ctx) else "test_"
    return f"https://buy.stripe.com/{mode}{token}"


def _line_price(ctx: seahaven.Ctx, price_id: str, index: int) -> dict[str, Any]:
    param = f"line_items[{index}][price]"
    row = _lookup.require_live_row(ctx, "prices", "price", price_id, param=param)
    if not row["active"]:
        raise invalid_request(
            "The price specified is inactive. This field only accepts active prices.",
            param=param,
        )
    if row["unit_amount"] is None:
        raise invalid_request(
            f"The price `{price_id}` has no `unit_amount` and cannot be used in a payment link.",
            param=param,
        )
    return row


def _is_recurring(price_row: Mapping[str, Any]) -> bool:
    return price_row["type"] == "recurring"


def create(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`POST /v1/payment_links`: the link, its line items, `payment_link.created`."""
    params = req.params
    lines = list(params["line_items"])
    if not lines:
        raise invalid_request(
            "Missing required param: line_items.", code="parameter_missing", param="line_items"
        )
    if len(lines) > MAX_LINE_ITEMS:
        raise invalid_request(
            f"You can only have up to {MAX_LINE_ITEMS} line items.", param="line_items"
        )
    price_rows = [_line_price(ctx, line["price"], index) for index, line in enumerate(lines)]
    currency = price_rows[0]["currency"]
    for index, row in enumerate(price_rows):
        if row["currency"] != currency:
            raise invalid_request(
                "All prices on a payment link must have the same currency.",
                param=f"line_items[{index}][price]",
            )
    recurring = any(_is_recurring(row) for row in price_rows)
    now = ctx.clock.iso()
    link_id = _ids.stripe_id(ctx, "plink_", timestamp=now)
    cols: dict[str, Any] = {
        "id": link_id,
        "x_seq": _seq.next_seq(ctx, "payment_links"),
        "created": now,
        "active": 1,
        "after_completion": _json.dumps(_DEFAULT_AFTER_COMPLETION),
        "currency": currency,
        "custom_text": _json.dumps(_DEFAULT_CUSTOM_TEXT),
        # Recorded (D-027 cassette d027_payment_links): disabled for a one-time and a
        # recurring link alike.
        "invoice_creation": _json.dumps(
            {"enabled": False, "invoice_data": dict(_DEFAULT_INVOICE_DATA)}
        ),
        # Recorded: `if_required` for a one-time link, `always` for a recurring one.
        "payment_method_collection": "always" if recurring else "if_required",
        "metadata": _json.dumps(dict(req.metadata.apply({})) if req.metadata else {}),
        "phone_number_collection": _json.dumps({"enabled": False}),
        "subscription_data": _json.dumps(
            {
                "description": None,
                "invoice_settings": {"issuer": {"type": "self"}},
                "metadata": {},
                "trial_period_days": None,
                "trial_settings": {"end_behavior": {"missing_payment_method": "create_invoice"}},
            }
        )
        if recurring
        else None,
        "tax_id_collection": _json.dumps({"enabled": False, "required": "never"}),
        "url": _url(ctx),
    }
    cols.update(_common_columns(params, recurring=recurring))
    names = ", ".join(cols)
    ctx.db.execute(
        f"INSERT INTO payment_links ({names}) VALUES ({', '.join('?' for _ in cols)})",
        *cols.values(),
    )
    for line, price_row in zip(lines, price_rows, strict=True):
        ctx.db.execute(
            "INSERT INTO payment_link_line_items (id, x_seq, created, payment_link, price,"
            " quantity, adjustable_quantity) VALUES (?, ?, ?, ?, ?, ?, ?)",
            _ids.stripe_id(ctx, "li_", timestamp=now),
            _seq.next_seq(ctx, "payment_link_line_items"),
            now,
            link_id,
            price_row["id"],
            line["quantity"],
            _adjustable(line.get("adjustable_quantity")),
        )
    body = _serialize(
        ctx, _lookup.require_row(ctx, "payment_links", "payment_link", link_id, param="id")
    )
    events.emit_event(ctx, type="payment_link.created", obj=body)
    return body


def update(ctx: seahaven.Ctx, req: Request) -> dict[str, Any]:
    """`POST /v1/payment_links/{id}`: present-means-set; `line_items` names existing items by
    `id` and changes only their quantity and adjustable-quantity settings (spec3's
    `line_items_update_params`: no price, no additions)."""
    params = req.params
    link_id = req.path_params["payment_link"]
    row = _lookup.require_row(ctx, "payment_links", "payment_link", link_id, param="payment_link")
    old = _serialize(ctx, row)
    existing = {
        item["id"]: item
        for item in ctx.db.rows(
            "SELECT * FROM payment_link_line_items WHERE payment_link = ?", link_id
        )
    }
    recurring = row["subscription_data"] is not None
    sets = _common_columns(params, recurring=recurring)
    if "active" in params:
        sets["active"] = int(params["active"])
    if req.metadata is not None:
        sets["metadata"] = _json.dumps(dict(req.metadata.apply(_json.loads(row["metadata"]) or {})))
    for index, line in enumerate(params.get("line_items", ())):
        if line["id"] not in existing:
            raise resource_missing(
                "line item", line["id"], param=f"line_items[{index}][id]", status=400
            )
    if sets:
        assignments = ", ".join(f"{column} = ?" for column in sets)
        ctx.db.execute(
            f"UPDATE payment_links SET {assignments} WHERE id = ?", *sets.values(), link_id
        )
    for line in params.get("line_items", ()):
        item_sets: dict[str, Any] = {}
        if "quantity" in line:
            item_sets["quantity"] = line["quantity"]
        if "adjustable_quantity" in line:
            item_sets["adjustable_quantity"] = _adjustable(line["adjustable_quantity"])
        if item_sets:
            assignments = ", ".join(f"{column} = ?" for column in item_sets)
            ctx.db.execute(
                f"UPDATE payment_link_line_items SET {assignments} WHERE id = ?",
                *item_sets.values(),
                line["id"],
            )
    fresh = _serialize(
        ctx,
        _lookup.require_row(ctx, "payment_links", "payment_link", link_id, param="payment_link"),
    )
    from seahaven_stripe_world.dispatch import resource

    previous = resource._previous_attributes(old, fresh)
    events.emit_event(ctx, type="payment_link.updated", obj=fresh, previous=previous or None)
    return fresh
