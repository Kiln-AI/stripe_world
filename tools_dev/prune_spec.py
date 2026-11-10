"""Regenerate the committed spec artifacts under ``src/seahaven_stripe_world/spec/``.

Reads the pinned Stripe OpenAPI snapshot (``research/stripe-openapi/spec3.json``,
git-ignored; provenance in ``research/MANIFEST.md``) and the route table
(``src/seahaven_stripe_world/dispatch/routes.py``) and writes:

- ``spec3.min.json`` — only the routed operations, only the reachable schemas,
  with HTML stripped from every summary/description;
- ``spec3.min.json.sha256`` — the sha256 of the exact source blob, so CI can
  check provenance without the 8 MB file;
- ``expandable.py`` — each closure schema's non-empty ``x-expandableFields``;
- ``enums.py`` — the six hand-transcribed doc-only enum sets, plus the schema
  conformance validator's ``ENUM_OVERRIDES`` superset (every closure field
  whose description genuinely closes its set, per data_model.md §12's pass 2);
- ``event_types.py`` — the committed 266-entry closed set, verbatim;
- ``schema_rules.json`` — the normalized structural rules ``validate_object``
  reads: per discriminated object, required fields, types, nullability, enums,
  closed property sets, keyed by ``object`` discriminator value.

Usage::

    python -m tools_dev.prune_spec                     # regenerate and write
    python -m tools_dev.prune_spec --check             # diff in memory, exit 1 on drift
    python -m tools_dev.prune_spec --bootstrap-routes  # rewrite routes.py's table

``--bootstrap-routes`` derives the 148-entry table mechanically from the spec.
It is a bootstrap command: once the dispatcher phase attaches handlers to the
entries by hand it no longer round-trips, and normal mode (which imports the
committed table as the authority) is the only one used thereafter.

The generated subset of Stripe's spec is MIT-licensed material; the notice
lives in ``THIRD_PARTY_LICENSES.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from seahaven_stripe_world.dispatch.routes import Route

REPO = Path(__file__).resolve().parents[1]
SPEC_PATH = REPO / "research/stripe-openapi/spec3.json"
SPEC_DIR = REPO / "src/seahaven_stripe_world/spec"
ROUTES_PY = REPO / "src/seahaven_stripe_world/dispatch/routes.py"
EVENT_TYPES_TXT = (
    REPO / "specs/projects/stripe_world/research/stripe-billing-and-payments/"
    "api-surface-and-object-graph/event-types-closed-set.txt"
)

API_VERSION = "2026-08-26.dahlia"
ROUTE_COUNT = 165
# Regression guards against a spec bump silently reintroducing the closure
# inflation (components/discovery.md §3): crossing either forces a human
# decision rather than a quiet multi-hundred-schema regrowth.
SIZE_BUDGET_BYTES = 2_500_000
SCHEMA_BUDGET = 500

# The 24 resource-root prefixes of the routed surface (functional spec §3.1, plus D-025's two).
ROOTS = (
    "/v1/customers",
    "/v1/payment_methods",
    "/v1/products",
    "/v1/prices",
    "/v1/coupons",
    "/v1/promotion_codes",
    "/v1/tax_rates",
    "/v1/payment_intents",
    "/v1/charges",
    "/v1/refunds",
    "/v1/disputes",
    "/v1/setup_intents",
    "/v1/balance_transactions",
    "/v1/payouts",
    "/v1/balance",
    "/v1/subscriptions",
    "/v1/subscription_items",
    "/v1/invoices",
    "/v1/invoiceitems",
    "/v1/credit_notes",
    "/v1/subscription_schedules",
    "/v1/events",
    # D-025: Payment Links (all five operations, every one catalogued by the real MCP) and
    # the invoice payments list (its retrieve is absent on the real MCP: cut below, D-009).
    "/v1/payment_links",
    "/v1/invoice_payments",
)

# D-027 (QUIRKS Q-04e): the Connect reads the real MCP catalogues, routed one by one (their
# roots carry dozens of Connect writes this world does not route). A non-platform account
# answers them with empty lists and "No such transfer" (recorded, cassettes
# q04e_connect_reads and d027_connect_retrieve). `GetAccountsAccount` stays unrouted: its
# real answers embed the caller's masked key or a dashboard URL naming the account.
CONNECT_READS = frozenset(
    {
        ("get", "/v1/accounts"),
        ("get", "/v1/application_fees"),
        ("get", "/v1/transfers"),
        ("get", "/v1/transfers/{transfer}"),
    }
)

# The customer sub-resource families cut outright (functional spec §3.2). The
# legacy /v1/customers/{customer}/subscriptions* alias family is NOT here: the
# 148 routes it (components/dispatcher.md §3.1.3), as it does
# customers/{customer}/payment_methods (read-only alias) and
# customers/{customer}/discount (embedded object).
CUT_CUSTOMER_SUBRESOURCES = frozenset(
    {
        "bank_accounts",
        "cards",
        "sources",
        "cash_balance",
        "cash_balance_transactions",
        "tax_ids",
        "funding_instructions",
    }
)

# Schemas reachable from tool outputs but not from routed operations
# (architecture §7, functional spec §11.1). Seeded into the closure after
# the main walk so the schema-conformance validator can check them, without
# removing them from STOPLIST_NAMES (which would let every on_behalf_of
# union inflate the closure). `application_fee` and `transfer` are the item
# schemas of the D-027 Connect read lists (always empty here).
TOOL_OUTPUT_SCHEMAS = frozenset({"account", "application_fee", "transfer"})

# Schemas the closure walker never enters, per the rulings in
# specs/.../api-surface-and-object-graph/scope-boundary-edges.md. The list is
# representative of that document's summary table rather than exhaustive; the
# residual-schema drift test is the backstop for what transcription misses
# (components/discovery.md §2). ``topup`` rides with the Connect/Tax
# stragglers: a balance_transaction.source member for a product this world
# does not route.
STOPLIST_NAMES = frozenset(
    {
        # Connect (account stays in the stoplist for *reference* resolution —
        # other schemas' $ref to it are still nulled — but gets seeded
        # separately via TOOL_OUTPUT_SCHEMAS so its own schema enters the
        # closure for schema-conformance validation).
        "account",
        "application",
        "transfer",
        "transfer_reversal",
        "connect_collection_transfer",
        "reserve_transaction",
        "application_fee",
        "application_fee_refund",
        "person",
        # Stripe Tax (the automatic-calculation product, not flat tax_rates).
        "customer_tax",
        "tax_code",
        # Radar.
        "review",
        "radar_radar_options",
        # Checkout Sessions (Payment Links are routed since D-025).
        "checkout.session",
        # Legacy Sources/Cards/BankAccounts (`card` here is the legacy
        # top-level schema; payment_method_card is kept).
        "source",
        "card",
        "bank_account",
        "deleted_source",
        "deleted_card",
        "deleted_bank_account",
        # Stubbed as id-only strings, never resolved.
        "mandate",
        "setup_attempt",
        # Cash Balance, a separate product from customer_balance_transaction.
        "cash_balance",
        "customer_cash_balance_transaction",
        # Managed Payments, out of declared scope.
        "smor_resource_managed_payments",
        # balance_transaction.source stragglers (components/discovery.md §2).
        "fee_refund",
        "tax_deducted_at_source",
        "topup",
    }
)
STOPLIST_PREFIXES = (
    "tax.",
    "tax_product_",
    "issuing.",
    "issuing_",
    "treasury.",
    "terminal.",
    "capital.",
    "climate.",
    "financial_connections",
    "checkout.",
)

# The payment rails modelled in full; every other rail stays only as a stubbed
# {type} member (scope-boundary-edges.md's rail ruling; `link` rides with card
# and us_bank_account — components/discovery.md §3).
KEEP_RAILS = frozenset({"card", "us_bank_account", "link"})

# The six bare-string-but-closed-set fields, hand-transcribed from
# resource-inventory.md's citations of the spec's own description prose. These
# cannot be regex-extracted reliably (components/discovery.md §5); a cited
# hand transcription pinned by test is the honest mechanism.
# `setup_intent.usage` is not among them: its closed set is this project's
# declaration, not the spec's prose, so it lives in the validator's table
# below under DECLARED_OVERRIDES — while the DDL still carries its CHECK,
# per data_model.md §12's seven-row table (Phase 10's recording: the
# parameter itself is dead at the pinned version, accepted and ignored).
DOC_ONLY_ENUMS: dict[str, dict[str, tuple[str, ...]]] = {
    "balance_transaction": {
        # resource-inventory.md, balance_transaction.status.
        "status": ("available", "pending"),
    },
    "dispute": {
        # resource-inventory.md, dispute.reason (15 values, from description).
        "reason": (
            "bank_cannot_process",
            "check_returned",
            "credit_not_processed",
            "customer_initiated",
            "debit_not_authorized",
            "duplicate",
            "fraudulent",
            "general",
            "incorrect_account_details",
            "insufficient_funds",
            "noncompliant",
            "product_not_received",
            "product_unacceptable",
            "subscription_canceled",
            "unrecognized",
        ),
    },
    "payout": {
        # resource-inventory.md, payout.{method,source_type,status}.
        "method": ("standard", "instant"),
        "source_type": ("card", "fpx", "bank_account"),
        "status": ("paid", "pending", "in_transit", "canceled", "failed"),
    },
    "refund": {
        # resource-inventory.md, refund.status.
        "status": ("pending", "requires_action", "succeeded", "failed", "canceled"),
    },
}

# The further bare-string fields the schema-conformance validator also
# treats as closed (components/conformance.md "Schema conformance";
# components/data_model.md §12, pass 2 applied mechanically over the whole
# closure): fields whose description prose genuinely closes the set. The
# same enum often appears under several schema names — `brand`/`funding`
# exist on the payment-method storage shape, the charge wire shape and the
# dispute wire shape — and each copy needs its own entry, keyed by the
# schema the walk is inside. Plus `setup_intent.usage`: two values named in
# prose without being phrased as an exhaustive set, whose closed reading is
# this project's declaration (functional spec §4), recorded in
# DECLARED_OVERRIDES and in Phase 5's conformance allow-list, not presented
# as documented fact. The DDL carries its CHECK like the six above
# (data_model.md §12's seven-row table); Phase 10's recording adds that the
# parameter itself is dead at the pinned version — accepted and ignored,
# `off_session` emitted every time — so the CHECK governs what may be
# stored, never what a caller sent. Fields the pass found whose prose does
# *not* close the set are recorded, with reasons, in phase_plans/phase_4.md.
# "Status of the reference on the refund. This can be `pending`, `available`
# or `unavailable`." — one sentence shared verbatim by all eight
# refund_destination_details_* schemas' reference_status fields.
_REFERENCE_STATUS: dict[str, tuple[str, ...]] = {
    "reference_status": ("pending", "available", "unavailable"),
}

EXTRA_DOC_ONLY_ENUMS: dict[str, dict[str, tuple[str, ...]]] = {
    "charge_fraud_details": {
        # "possible values of are `safe` and `fraudulent`"
        "user_report": ("safe", "fraudulent"),
    },
    "charge_outcome": {
        # data_model.md §12, charge_outcome.type (inside charges.outcome).
        "type": ("authorized", "manual_review", "issuer_declined", "blocked", "invalid"),
        # "Possible values are …" — the four network dispositions.
        "network_status": (
            "approved_by_network",
            "declined_by_network",
            "not_sent_to_network",
            "reversed_after_approval",
        ),
        # Evaluated payments are normal/elevated/highest; non-card and
        # predating payments are `not_assessed`; evaluation errors are
        # `unknown` — the three cases cover every payment.
        "risk_level": ("normal", "elevated", "highest", "not_assessed", "unknown"),
    },
    "dispute_payment_method_details_card": {
        # The dispute wire copy of the card brand set.
        "brand": (
            "amex",
            "cartes_bancaires",
            "diners",
            "discover",
            "eftpos_au",
            "jcb",
            "link",
            "mastercard",
            "unionpay",
            "visa",
            "unknown",
        ),
        # "Can be …" — the network set, `interac` included.
        "network": (
            "amex",
            "cartes_bancaires",
            "diners",
            "discover",
            "eftpos_au",
            "interac",
            "jcb",
            "link",
            "mastercard",
            "unionpay",
            "visa",
            "unknown",
        ),
    },
    "fee": {
        # data_model.md §12, fee.type (inside balance_transactions.fee_details).
        "type": (
            "application_fee",
            "payment_method_passthrough_fee",
            "stripe_fee",
            "tax",
            "withheld_tax",
        ),
    },
    "invoice_payment": {
        # "one of `open`, `paid`, or `canceled`"
        "status": ("open", "paid", "canceled"),
    },
    "payment_method_card": {
        # data_model.md §3.9: the two card-rail sets the magic-card table writes.
        "brand": (
            "amex",
            "cartes_bancaires",
            "diners",
            "discover",
            "eftpos_au",
            "jcb",
            "link",
            "mastercard",
            "unionpay",
            "visa",
            "unknown",
        ),
        "funding": ("credit", "debit", "prepaid", "unknown"),
    },
    "payment_method_card_checks": {
        # "one of `pass`, `fail`, `unavailable`, or `unchecked`" — all three
        # check fields share the sentence.
        "address_line1_check": ("pass", "fail", "unavailable", "unchecked"),
        "address_postal_code_check": ("pass", "fail", "unavailable", "unchecked"),
        "cvc_check": ("pass", "fail", "unavailable", "unchecked"),
    },
    "payment_method_details_card": {
        # The charge wire copy (charge.payment_method_details.card) — the
        # path Phase 8's magic-card serializer writes brands through.
        "brand": (
            "amex",
            "cartes_bancaires",
            "diners",
            "discover",
            "eftpos_au",
            "jcb",
            "link",
            "mastercard",
            "unionpay",
            "visa",
            "unknown",
        ),
        "funding": ("credit", "debit", "prepaid", "unknown"),
        "network": (
            "amex",
            "cartes_bancaires",
            "diners",
            "discover",
            "eftpos_au",
            "interac",
            "jcb",
            "link",
            "mastercard",
            "unionpay",
            "visa",
            "unknown",
        ),
    },
    "payment_method_details_card_checks": {
        # The charge wire copy of the checks sets.
        "address_line1_check": ("pass", "fail", "unavailable", "unchecked"),
        "address_postal_code_check": ("pass", "fail", "unavailable", "unchecked"),
        "cvc_check": ("pass", "fail", "unavailable", "unchecked"),
    },
    "payouts_trace_id": {
        # "Possible values are `pending`, `supported`, and `unsupported`"
        "status": ("pending", "supported", "unsupported"),
    },
    "refund": {
        # "Possible values are: …" (failure_reason is nullable; the override
        # applies only to non-null strings).
        "failure_reason": (
            "lost_or_stolen_card",
            "expired_or_canceled_card",
            "charge_for_pending_refund_disputed",
            "insufficient_funds",
            "declined",
            "merchant_request",
            "unknown",
        ),
    },
    "refund_destination_details_br_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_card": _REFERENCE_STATUS,
    "refund_destination_details_eu_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_gb_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_jp_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_mx_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_th_bank_transfer": _REFERENCE_STATUS,
    "refund_destination_details_us_bank_transfer": _REFERENCE_STATUS,
    "setup_intent": {
        # The declared reading, not a documented exhaustive set.
        "usage": ("on_session", "off_session"),
    },
}

#: The validator's table: the six `DOC_ONLY_ENUMS` field paths plus every
#: pass-2 field above. The pair count is pinned by
#: `test_enum_overrides_are_exactly_the_generated_set`, not by prose here,
#: so enrolling or removing a field cannot leave this comment stale.
ENUM_OVERRIDES: dict[str, dict[str, tuple[str, ...]]] = {
    obj: {**DOC_ONLY_ENUMS.get(obj, {}), **EXTRA_DOC_ONLY_ENUMS.get(obj, {})}
    for obj in sorted(DOC_ONLY_ENUMS.keys() | EXTRA_DOC_ONLY_ENUMS.keys())
}

#: The override pairs that are this project's reading rather than Stripe's
#: documentation, so a reviewer can find every declared assumption in one place.
DECLARED_OVERRIDES: frozenset[tuple[str, str]] = frozenset({("setup_intent", "usage")})

#: The card `decline_code` enumeration, all 50 values, hand-transcribed from
#: the authoritative `docs.stripe.com/declines/codes` table re-fetched in the
#: 2026-09-18 gap-closure pass (item 7 of cross-cutting-semantics'
#: `gap-closure-2026-09-18.md`, which quotes every row verbatim). Unlike every
#: other table here there is no spec description to assert against:
#: `decline_code` exists only on the wire and in the docs, so the committed
#: count is the guard — a change to Stripe's table is a re-transcription, made
#: by hand and pinned by `test_spec_artifacts.py`.
DECLINE_CODES: tuple[str, ...] = (
    "authentication_not_handled",
    "authentication_required",
    "approve_with_id",
    "call_issuer",
    "card_not_supported",
    "card_velocity_exceeded",
    "currency_not_supported",
    "do_not_honor",
    "do_not_try_again",
    "duplicate_transaction",
    "expired_card",
    "fraudulent",
    "generic_decline",
    "incorrect_address",
    "incorrect_cvc",
    "incorrect_number",
    "incorrect_pin",
    "incorrect_zip",
    "insufficient_funds",
    "invalid_account",
    "invalid_amount",
    "invalid_cvc",
    "invalid_expiry_month",
    "invalid_expiry_year",
    "invalid_number",
    "invalid_pin",
    "issuer_not_available",
    "lost_card",
    "merchant_blacklist",
    "mobile_device_authentication_required",
    "new_account_information_available",
    "no_action_taken",
    "not_permitted",
    "offline_pin_required",
    "online_or_offline_pin_required",
    "pickup_card",
    "pin_try_exceeded",
    "processing_error",
    "reenter_transaction",
    "restricted_card",
    "revocation_of_all_authorizations",
    "revocation_of_authorization",
    "security_violation",
    "service_not_allowed",
    "stolen_card",
    "stop_payment_order",
    "testmode_decline",
    "transaction_not_allowed",
    "try_again_later",
    "withdrawal_count_limit_exceeded",
)

REF_PATTERN = re.compile(r"#/components/schemas/([A-Za-z0-9_.\-]+)")
TAG_PATTERN = re.compile(r"<[^>]+>")
# Block-level tags become a separator; the rest (code, a, em, Stripe's inline
# currency/amount/api marks) vanish, so "<code>x</code>." does not grow a
# space before the period. The sets come from the tags actually present in
# the spec: p, code, a, currency, strong, li, br, amount, ul, em, api, base64.
BLOCK_TAG_PATTERN = re.compile(r"</?(?:p|li|ul|ol|br|div|h[1-6]|table|tr)\b[^>]*>")
OPERATION_KEYS = ("summary", "description", "operationId", "parameters", "requestBody", "responses")

GENERATED_HEADER = (
    "Generated by tools_dev/prune_spec.py from Stripe's OpenAPI spec — do not edit.\n"
    "\n"
    "Regenerate with `python -m tools_dev.prune_spec`. The source spec carries the\n"
    "MIT licence; see THIRD_PARTY_LICENSES.md."
)


def _docstring(body: str) -> str:
    return f'"""{GENERATED_HEADER}\n\n{body}\n"""\n'


class GenerationError(Exception):
    """A route table or spec input the pruner refuses to guess around."""


# --- The routed operation set, derived from the spec -------------------------


def derive_operations(
    full_spec: dict[str, Any], *, expected_count: int = ROUTE_COUNT
) -> tuple[Route, ...]:
    """The 165 routed operations, mechanically: the 24 resource-root prefixes
    minus the 33 cuts (components/dispatcher.md §1.3, plus the absent invoice-payment
    retrieve), plus the 7 search endpoints (Phase 22), plus the 4 `CONNECT_READS`. The count
    is asserted (`expected_count` exists so a synthetic spec can exercise the cut rules), so a spec
    bump that moves it fails generation instead of drifting scope."""
    routes: list[Route] = []
    for path, path_item in full_spec["paths"].items():
        for method, operation in path_item.items():
            if (method, path) in CONNECT_READS:
                routes.append(
                    Route(method=method.upper(), pattern=path, op_id=operation["operationId"])
                )
        if "/".join(path.split("/")[:3]) not in ROOTS:
            continue
        for method, operation in path_item.items():
            if method not in ("get", "post", "delete"):
                continue
            segments = [s for s in path.split("/") if s]
            if path.startswith("/v1/balance/history"):
                continue
            if segments[1] == "products" and "features" in segments:
                continue
            if path == "/v1/invoice_payments/{invoice_payment}":
                # Absent on the real MCP (`mcp_catalogue.jsonl`): D-009 routes nothing the
                # real MCP lacks, and only the list is catalogued.
                continue
            if (
                len(segments) >= 4
                and segments[1] == "customers"
                and segments[3] in CUT_CUSTOMER_SUBRESOURCES
            ):
                continue
            routes.append(
                Route(method=method.upper(), pattern=path, op_id=operation["operationId"])
            )
    if len(routes) != expected_count:
        msg = f"derived {len(routes)} routed operations, expected exactly {expected_count}"
        raise GenerationError(msg)
    return tuple(routes)


# --- The schema transforms ----------------------------------------------------


def _stoplisted(name: str) -> bool:
    return name in STOPLIST_NAMES or name.startswith(STOPLIST_PREFIXES)


def _member_ref(node: Any) -> str | None:
    """The single schema a union member points at, through one-member
    wrappers; None when the member is a plain type."""
    if isinstance(node, dict):
        if "$ref" in node:
            match = REF_PATTERN.fullmatch(node["$ref"])
            return match.group(1) if match else None
        for key in ("anyOf", "oneOf", "allOf"):
            if isinstance(node.get(key), list) and len(node[key]) == 1:
                target = _member_ref(node[key][0])
                if target:
                    return target
    return None


def _apply_stoplist(node: Any, in_expansion: bool = False) -> Any:
    """Drop stoplisted schema references wherever they appear.

    A union (anyOf/oneOf/allOf) keeps its non-stoplisted members as an array;
    one left empty promotes the id-only string stub onto the node itself (the
    union key goes) — these unions almost always carry a bare string sibling.
    Inside ``x-expansionResources`` an emptied union means the field can no
    longer expand into anything, so the key simply goes. A direct ``$ref`` to
    a stoplisted schema becomes the null stub those rulings describe
    (scope-boundary-edges.md: "null / omit").
    """
    if isinstance(node, dict):
        if "$ref" in node:
            match = REF_PATTERN.fullmatch(node["$ref"])
            if match and _stoplisted(match.group(1)):
                return {"type": "null"}
        out: dict[str, Any] = {}
        stub = False
        for key, value in node.items():
            if key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
                kept = [
                    member
                    for member in value
                    if not (target := _member_ref(member)) or not _stoplisted(target)
                ]
                processed = [
                    member
                    for member in (_apply_stoplist(m, in_expansion=in_expansion) for m in kept)
                    if member
                ]
                if processed:
                    out[key] = processed
                elif not in_expansion:
                    stub = True
            elif key == "x-expansionResources":
                trimmed = _apply_stoplist(value, in_expansion=True)
                if trimmed:
                    out[key] = trimmed
            else:
                out[key] = _apply_stoplist(value)
        if stub and "type" not in out:
            out["type"] = "string"
        return out
    if isinstance(node, list):
        return [_apply_stoplist(member, in_expansion=in_expansion) for member in node]
    return node


def _drop_rails(node: Any, rails: frozenset[str]) -> Any:
    """Drop properties named for a stubbed payment rail.

    Matching by property name against the payment_method.type enum catches
    every per-rail fan-out hub (payment_method, the *_details hubs, the
    options hubs, and any future wrapper) without keeping a list of hubs
    (components/discovery.md §3). Dropped properties leave ``required`` and
    ``x-expandableFields`` too.
    """
    if isinstance(node, dict):
        node = dict(node)
        properties = node.get("properties")
        if isinstance(properties, dict):
            dropped = {name for name in properties if name in rails and name not in KEEP_RAILS}
            if dropped:
                node["properties"] = {k: v for k, v in properties.items() if k not in dropped}
                if "required" in node:
                    required = [name for name in node["required"] if name not in dropped]
                    if required:
                        node["required"] = required
                    else:
                        node.pop("required")
        if isinstance(node.get("x-expandableFields"), list):
            node["x-expandableFields"] = [
                field
                for field in node["x-expandableFields"]
                if not (field in rails and field not in KEEP_RAILS)
            ]
        return {
            key: (value if key == "x-expandableFields" else _drop_rails(value, rails))
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_drop_rails(item, rails) for item in node]
    return node


def _strip_markup(text: str) -> str:
    """Stripe's prose arrives HTML-wrapped; discovery serves this text
    directly, so the tags go here, once, at generation time. Block tags
    become separators, inline tags vanish, entities unescape, and whitespace
    runs collapse — which is also what makes the no-`<>` drift test clean."""
    untagged = TAG_PATTERN.sub("", BLOCK_TAG_PATTERN.sub(" ", text))
    return re.sub(r"\s+", " ", html.unescape(untagged)).strip()


def _strip_all_markup(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: (
                _strip_markup(value)
                if key in ("description", "summary") and isinstance(value, str)
                else _strip_all_markup(value)
            )
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_strip_all_markup(item) for item in node]
    return node


def _harvest_refs(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                match = REF_PATTERN.fullmatch(value)
                if match:
                    out.add(match.group(1))
            else:
                _harvest_refs(value, out)
    elif isinstance(node, list):
        for item in node:
            _harvest_refs(item, out)


# --- The schema-conformance rule set -----------------------------------------

# Keys a structural rule keeps: everything else in a schema node (description,
# title, maxLength, format, pattern, x-*) is documentation or input-side
# constraint, not output shape.
_RULE_IGNORED_KEYS = frozenset(
    {
        "description",
        "title",
        "maxLength",
        "format",
        "pattern",
        "x-stripeBypassValidation",
        "x-resourceId",
        "x-expandableFields",
        "x-expansionResources",
    }
)

_RULE_ENUM_KINDS = (str, bool)


def _normalize_rule(node: Any) -> Any:
    """One spec schema node as a structural rule the validator can walk.

    Rule shapes (plain JSON data, so the artifact stays canonical-dumpable):
    ``ref`` (a schema name, resolved against the rules table at validate
    time), ``any`` (union members — an unexpanded id string and an expanded
    object both pass), ``t``/``nul``/``enum``, ``items``, ``props``+``req``
    (a *closed* property set), ``map`` (an open ``additionalProperties`` map
    such as ``metadata``; ``null`` means "anything goes" — the reading of
    ``additionalProperties: true``, while ``false`` stays closed and leaves
    no ``map`` key at all). ``None`` also means "accept anything" — the
    honest reading of any node shape the normalizer does not recognize.
    """
    if not isinstance(node, dict):
        return None
    if "$ref" in node:
        match = REF_PATTERN.fullmatch(node["$ref"])
        return {"ref": match.group(1)} if match else None
    if "allOf" in node:
        msg = "an allOf outside x-expansionResources reached the rule normalizer"
        raise GenerationError(msg)
    if "anyOf" in node:
        members = [
            member
            for member in (_normalize_rule(child) for child in node["anyOf"])
            if member is not None
        ]
        union: dict[str, Any] = {"any": members}
        if node.get("nullable"):
            union["nul"] = True
        return union
    rule: dict[str, Any] = {}
    if node.get("nullable"):
        rule["nul"] = True
    if isinstance(node.get("type"), str):
        rule["t"] = node["type"]
    if isinstance(node.get("enum"), list):
        rule["enum"] = node["enum"]
    if "items" in node:
        items = _normalize_rule(node["items"])
        if items is not None:
            rule["items"] = items
    if isinstance(node.get("properties"), dict):
        rule["props"] = {name: _normalize_rule(child) for name, child in node["properties"].items()}
        if node.get("required"):
            rule["req"] = node["required"]
    if "additionalProperties" in node:
        extra = node["additionalProperties"]
        if extra is False:
            # Closed: the property set alone governs, so no ``map`` key. A
            # node that names no properties becomes an *empty* closed set —
            # ``props: {}``, never a bare ``t: object``, which the validator
            # reads as open under JSON Schema semantics.
            rule.setdefault("props", {})
            rule.pop("map", None)
        elif extra is True:
            rule["map"] = None
        elif isinstance(extra, dict):
            rule["map"] = _normalize_rule(extra)
        else:
            msg = f"unrecognized additionalProperties shape: {extra!r}"
            raise GenerationError(msg)
    return rule or None


def _rule_refs(node: Any, out: set[str]) -> None:
    if isinstance(node, dict):
        if "ref" in node:
            out.add(node["ref"])
        for value in node.values():
            _rule_refs(value, out)
    elif isinstance(node, list):
        for member in node:
            _rule_refs(member, out)


def _assert_rule_shapes(name: str, node: Any) -> None:
    """The invariant half of the generated-rules contract: enum values are
    only str/bool (so a validator can compare type-strictly), no union is
    empty (the stoplist's stub promotion must have handled those), and every
    property rule is a dict or None."""
    if isinstance(node, dict):
        if "enum" in node and any(type(value) not in _RULE_ENUM_KINDS for value in node["enum"]):
            msg = f"{name}: enum carries a non-str/bool value"
            raise GenerationError(msg)
        if "any" in node and not node["any"]:
            msg = f"{name}: an empty union reached the rules"
            raise GenerationError(msg)
        if isinstance(node.get("props"), dict):
            for prop_rule in node["props"].values():
                if prop_rule is not None and not isinstance(prop_rule, dict):
                    msg = f"{name}: a property rule is neither a dict nor None"
                    raise GenerationError(msg)
        for value in node.values():
            _assert_rule_shapes(name, value)
    elif isinstance(node, list):
        for member in node:
            _assert_rule_shapes(name, member)


def _build_schema_rules(bodies: dict[str, Any]) -> dict[str, Any]:
    """The rules table: every schema reachable from a discriminated object.

    Roots are the schemas whose ``object`` property pins one discriminator
    value, plus every ``deleted_*`` stub (some are reachable only through
    ``x-expansionResources``, which the rules drop, yet a delete response
    must still validate against one). Everything else in the closure —
    request-parameter schemas above all — is not an object this world can
    return and stays out.
    """
    by_object: dict[str, str] = {}
    deleted_by_object: dict[str, str] = {}
    for name, body in sorted(bodies.items()):
        obj = body.get("properties", {}).get("object")
        if (
            isinstance(obj, dict)
            and isinstance(obj.get("enum"), list)
            and len(obj["enum"]) == 1
            and isinstance(obj["enum"][0], str)
        ):
            table = deleted_by_object if name.startswith("deleted_") else by_object
            if obj["enum"][0] in table:
                msg = (
                    f"discriminator {obj['enum'][0]!r} is claimed by both "
                    f"{table[obj['enum'][0]]!r} and {name!r}"
                )
                raise GenerationError(msg)
            table[obj["enum"][0]] = name
    # Ignore TOOL_OUTPUT_SCHEMAS when checking for a degenerate closure:
    # they may enter without an object discriminator (they are not routed
    # responses — they are tool return values seeded separately).
    non_seed_bodies = {n for n in bodies if n not in TOOL_OUTPUT_SCHEMAS}
    if non_seed_bodies and not by_object:
        # A non-empty closure with no discriminated object anywhere means a
        # spec bump nuked every `object` discriminator.
        msg = "no discriminated object schemas found in the pruned closure"
        raise GenerationError(msg)

    rules: dict[str, Any] = {}

    def harvest(name: str) -> None:
        if name in rules or name not in bodies:
            return
        node = _normalize_rule(
            {k: v for k, v in bodies[name].items() if k not in _RULE_IGNORED_KEYS}
        )
        rules[name] = node
        if node is None:
            return
        _assert_rule_shapes(name, node)
        found: set[str] = set()
        _rule_refs(node, found)
        for target in sorted(found):
            harvest(target)

    for name in sorted(by_object.values()):
        harvest(name)
    for name in sorted(n for n in bodies if n.startswith("deleted_")):
        harvest(name)

    dangling: set[str] = set()
    for node in rules.values():
        _rule_refs(node, dangling)
    dangling -= rules.keys()
    if dangling:
        msg = f"schema rules carry dangling refs: {sorted(dangling)}"
        raise GenerationError(msg)

    return {
        "by_object": by_object,
        "deleted_by_object": deleted_by_object,
        "rules": {name: rules[name] for name in sorted(rules)},
    }


# --- Artifact construction ---------------------------------------------------


class Artifacts(NamedTuple):
    spec3_min: dict[str, Any]
    expandable: dict[str, tuple[str, ...]]
    enums: dict[str, dict[str, tuple[str, ...]]]
    enum_overrides: dict[str, dict[str, tuple[str, ...]]]
    declared_overrides: frozenset[tuple[str, str]]
    decline_codes: tuple[str, ...]
    schema_rules: dict[str, Any]
    event_types: frozenset[str]


def _assert_enum_tokens_in_descriptions(
    full_spec: dict[str, Any], table: dict[str, dict[str, tuple[str, ...]]]
) -> None:
    """Every hand-transcribed value must still be in the live description.

    The closed sets exist only in prose, so the one drift that can happen
    silently is Stripe rewording a description; this turns it into a
    generation failure instead (components/data_model.md §12). Also asserts
    each property is still a bare `string` with no machine-readable `enum`
    — a spec bump adding one would make the hand table redundant, and that
    is a human decision, not something to encode.
    """
    schemas = full_spec["components"]["schemas"]
    for obj, fields in sorted(table.items()):
        schema = schemas.get(obj)
        if not isinstance(schema, dict):
            msg = f"enum override {obj!r} has no schema in the source spec"
            raise GenerationError(msg)
        for field, values in sorted(fields.items()):
            prop = schema.get("properties", {}).get(field)
            if not isinstance(prop, dict):
                msg = f"enum override {obj}.{field} has no property in the source spec"
                raise GenerationError(msg)
            if prop.get("type") != "string" or "enum" in prop:
                msg = (
                    f"enum override {obj}.{field} is no longer a bare string "
                    f"without a machine-readable enum: {prop.get('type')!r}"
                )
                raise GenerationError(msg)
            description = prop.get("description") or ""
            missing = [value for value in values if value not in description]
            if missing:
                msg = (
                    f"enum override {obj}.{field}: value(s) {missing} no longer "
                    "appear in the spec's description of that field — re-read "
                    "the prose and re-transcribe"
                )
                raise GenerationError(msg)


def _filter_request_surface(trimmed: dict[str, Any], route: Route) -> dict[str, Any]:
    """Discovery §8a: a wired route is documented only with the parameters
    this world's `ParamSpec` accepts — in the request body *and* in the spec's
    query `parameters`, which otherwise arrive verbatim (`test_clock` on
    `GET /v1/customers` was documented and then rejected as
    `parameter_unknown`: exactly the "advertised but unimplemented" hole this
    rule exists to close, one level below paths).

    Path placeholders (`in: "path"`) are always kept: they name the pattern's
    own segments. The central parameters are kept where the spec accepts
    them: `expand` when `ParamSpec.expand`, the three pagination parameters
    when `ParamSpec.paginated`, `metadata` when `ParamSpec.metadata`. An
    *unwired* route (no `ParamSpec` yet — its resource phase has not landed)
    keeps everything verbatim until that phase wires it and the artifacts are
    regenerated.
    """
    spec = route.params
    if spec is None:
        return trimmed
    from seahaven_stripe_world.dispatch.params import body_of

    allowed_body = {param.name for param in body_of(route)}
    if spec.expand:
        allowed_body.add("expand")
    if spec.metadata:
        allowed_body.add("metadata")
    allowed_query = set(allowed_body)
    if spec.paginated:
        allowed_query |= {"limit", "starting_after", "ending_before"}

    parameters = trimmed.get("parameters")
    if isinstance(parameters, list):
        trimmed["parameters"] = [
            parameter
            for parameter in parameters
            if parameter.get("in") == "path" or parameter.get("name") in allowed_query
        ]
    if "requestBody" in trimmed:
        body = trimmed["requestBody"]
        for media in body.get("content", {}).values():
            schema = media.get("schema")
            if not isinstance(schema, dict) or "properties" not in schema:
                continue
            schema["properties"] = {
                name: prop for name, prop in schema["properties"].items() if name in allowed_body
            }
            if "required" in schema:
                schema["required"] = [name for name in schema["required"] if name in allowed_body]
                if not schema["required"]:
                    schema.pop("required")
    return trimmed


def build_artifacts(
    full_spec: dict[str, Any], routes: Sequence[Route], event_types: frozenset[str]
) -> Artifacts:
    """Pure: (full spec3.json, the route table, the event-type set) -> the
    artifacts' in-memory contents. No filesystem I/O, so ``--check`` can
    diff without writing (components/discovery.md)."""
    if full_spec["info"]["version"] != API_VERSION:
        msg = f"spec version {full_spec['info']['version']!r} != pinned {API_VERSION!r}"
        raise GenerationError(msg)
    _assert_enum_tokens_in_descriptions(full_spec, DOC_ONLY_ENUMS)
    _assert_enum_tokens_in_descriptions(full_spec, EXTRA_DOC_ONLY_ENUMS)
    paths = full_spec["paths"]
    schemas = full_spec["components"]["schemas"]

    seen: set[tuple[str, str]] = set()
    pruned_paths: dict[str, dict[str, Any]] = {}
    frontier: set[str] = set()
    for route in routes:
        key = (route.method.lower(), route.pattern)
        if key in seen:
            msg = f"duplicate route {route.method} {route.pattern}"
            raise GenerationError(msg)
        seen.add(key)
        path_item = paths.get(route.pattern)
        if not isinstance(path_item, dict) or route.method.lower() not in path_item:
            msg = f"route {route.method} {route.pattern} has no match in the spec"
            raise GenerationError(msg)
        operation = path_item[route.method.lower()]
        if operation.get("operationId") != route.op_id:
            msg = (
                f"route {route.method} {route.pattern} op_id {route.op_id!r} "
                f"!= spec operationId {operation.get('operationId')!r}"
            )
            raise GenerationError(msg)
        trimmed = _strip_all_markup(
            {op_key: operation[op_key] for op_key in OPERATION_KEYS if op_key in operation}
        )
        trimmed = _filter_request_surface(trimmed, route)
        pruned_paths.setdefault(route.pattern, {})[route.method.lower()] = trimmed
        _harvest_refs(trimmed, frontier)

    rails = frozenset(schemas["payment_method"]["properties"]["type"]["enum"])
    closure: set[str] = set()
    bodies: dict[str, Any] = {}
    todo = sorted(name for name in frontier if not _stoplisted(name))
    while todo:
        name = todo.pop()
        if name in closure or name not in schemas or _stoplisted(name):
            continue
        closure.add(name)
        body = _strip_all_markup(_drop_rails(_apply_stoplist(schemas[name]), rails))
        bodies[name] = body
        found: set[str] = set()
        _harvest_refs(body, found)
        for next_name in sorted(found):
            if next_name not in closure:
                todo.append(next_name)

    # Second pass: seed tool-output schemas (architecture §7). Each seed
    # bypasses the stoplist for itself but honours it for its refs, so the
    # account schema enters without inflating every on_behalf_of union.
    for seed in sorted(TOOL_OUTPUT_SCHEMAS):
        if seed in closure or seed not in schemas:
            continue
        closure.add(seed)
        body = _strip_all_markup(_drop_rails(_apply_stoplist(schemas[seed]), rails))
        bodies[seed] = body
        found_seed: set[str] = set()
        _harvest_refs(body, found_seed)
        extra = sorted(name for name in found_seed if name not in closure)
        while extra:
            name = extra.pop()
            if name in closure or name not in schemas or _stoplisted(name):
                continue
            closure.add(name)
            body = _strip_all_markup(_drop_rails(_apply_stoplist(schemas[name]), rails))
            bodies[name] = body
            found2: set[str] = set()
            _harvest_refs(body, found2)
            for next_name in sorted(found2):
                if next_name not in closure:
                    extra.append(next_name)

    if len(closure) >= SCHEMA_BUDGET:
        msg = f"closure reached {len(closure)} schemas, over the {SCHEMA_BUDGET} budget"
        raise GenerationError(msg)

    spec3_min = {
        "openapi": full_spec["openapi"],
        "info": full_spec["info"],
        "paths": pruned_paths,
        "components": {"schemas": {name: bodies[name] for name in sorted(closure)}},
    }
    expandable = {
        name: tuple(body["x-expandableFields"])
        for name, body in sorted(bodies.items())
        if body.get("x-expandableFields")
    }
    return Artifacts(
        spec3_min=spec3_min,
        expandable=expandable,
        enums=DOC_ONLY_ENUMS,
        enum_overrides=ENUM_OVERRIDES,
        declared_overrides=DECLARED_OVERRIDES,
        decline_codes=DECLINE_CODES,
        schema_rules=_build_schema_rules(bodies),
        event_types=event_types,
    )


# --- Rendering the committed files --------------------------------------------


def _dump_canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _tuple_literal(values: tuple[str, ...], prefix: str) -> str:
    """A tuple literal as one dict entry, in double quotes — `ruff format`
    normalizes repr's single quotes, so the renderer emits the canonical form
    itself. A one-element tuple keeps its trailing comma (otherwise it is not
    a tuple at all); an entry too long for one line explodes with the magic
    trailing comma that holds that shape stable under the formatter."""
    if not values:
        return "()"
    inline = (
        "(" + ", ".join(f'"{value}"' for value in values) + ("," if len(values) == 1 else "") + ")"
    )
    if len(f"{prefix}{inline},") <= 100:
        return inline
    base = prefix[: len(prefix) - len(prefix.lstrip())]
    inner = f"{base}    "
    return "(\n" + "".join(f'{inner}"{value}",\n' for value in values) + f"{base})"


def _render_expandable(artifacts: Artifacts) -> str:
    docstring = _docstring(
        "Which fields of each object may appear in an `expand[]` path, verbatim\n"
        "from the pruned spec's non-empty `x-expandableFields` arrays. The\n"
        "expansion resolver reads this for legality; the target object type is\n"
        "resolved at request time against spec3.min.json, not precomputed here\n"
        "(components/discovery.md §5)."
    )
    lines = [
        docstring,
        "EXPANDABLE_FIELDS: dict[str, tuple[str, ...]] = {",
    ]
    for name, fields in artifacts.expandable.items():
        prefix = f'    "{name}": '
        literal = _tuple_literal(fields, prefix)
        entry = f"{prefix}{literal},".splitlines()
        # A schema name can alone overflow the line; the formatter cannot
        # split a string, so the generator silences the length lint itself,
        # on the long line.
        if len(entry[0]) > 100:
            entry[0] += "  # noqa: E501"
        lines.append("\n".join(entry))
    lines.append("}")
    return "\n".join(lines) + "\n"


def _render_enum_table(name: str, table: dict[str, dict[str, tuple[str, ...]]]) -> list[str]:
    lines = [f"{name}: dict[str, dict[str, tuple[str, ...]]] = {{"]
    for obj, fields in sorted(table.items()):
        lines.append(f'    "{obj}": {{')
        for field, values in sorted(fields.items()):
            prefix = f'        "{field}": '
            lines.append(f"{prefix}{_tuple_literal(values, prefix)},")
        lines.append("    },")
    lines.append("}")
    return lines


def _render_enums(artifacts: Artifacts) -> str:
    docstring = _docstring(
        "DOC_ONLY_ENUMS: the six fields whose closed value set exists only in\n"
        "the spec's description prose (no machine-readable `enum`),\n"
        "hand-transcribed from resource-inventory.md's citations. The schema's\n"
        "CHECK constraints read this; `setup_intent.usage` is not one of the\n"
        "six — its closed set is this project's declaration — but its DDL\n"
        "CHECK ships all the same (data_model.md §12's seven-row table), and\n"
        "Phase 10's recording adds that the parameter itself is dead at the\n"
        "pinned version: accepted and ignored, `off_session` every time.\n"
        "\n"
        "ENUM_OVERRIDES: the schema-conformance validator's superset — those\n"
        "six plus every further closure field whose description genuinely\n"
        "closes its set (components/data_model.md §12's pass-2 enrollment,\n"
        "including the copies of one enum under each schema name it takes on\n"
        "the wire), plus `setup_intent.usage`, whose closed reading is this\n"
        "project's declaration, not Stripe's documentation, and is marked as\n"
        "such in DECLARED_OVERRIDES (functional spec §4). The excluded\n"
        "candidates and their reasons are recorded in phase_plans/phase_4.md.\n"
        "\n"
        "Every value token is asserted at generation time to still appear in\n"
        "the live description of its field, so a Stripe wording change fails\n"
        "regeneration rather than silently dropping a value.\n"
        "\n"
        "DECLINE_CODES: the card decline_code enumeration, 50 values,\n"
        "hand-transcribed from docs.stripe.com/declines/codes\n"
        "(gap-closure-2026-09-18.md item 7). No spec description exists to\n"
        "assert against — decline_code lives only on the wire and in the docs —\n"
        "so the committed count is the drift guard instead.\n"
        "`stripe_errors.declined` validates every emitted decline_code against\n"
        "this set; an unlisted code is a WorldBug for the §3.4.4 reason."
    )
    lines = [docstring]
    lines += _render_enum_table("DOC_ONLY_ENUMS", artifacts.enums)
    lines.append("")
    lines += _render_enum_table("ENUM_OVERRIDES", artifacts.enum_overrides)
    lines.append("")
    lines.append("DECLINE_CODES: frozenset[str] = frozenset(")
    lines.append("    {")
    lines.extend(f'        "{name}",' for name in artifacts.decline_codes)
    lines.append("    }")
    lines.append(")")
    lines.append("")
    lines.append("DECLARED_OVERRIDES: frozenset[tuple[str, str]] = frozenset(")
    lines.append("    {")
    for obj, field in sorted(artifacts.declared_overrides):
        lines.append(f'        ("{obj}", "{field}"),')
    lines.append("    }")
    lines.append(")")
    return "\n".join(lines) + "\n"


def _render_event_types(artifacts: Artifacts) -> str:
    docstring = _docstring(
        "Every `event.type` value Stripe defines: 266 entries, the union of\n"
        "Stripe's published list and stripe-python's generated enum, verbatim\n"
        "from the committed event-types-closed-set.txt. `emit_event` validates\n"
        "against this whole set at call time; it is deliberately not filtered\n"
        "to routed resources (functional spec §6.6)."
    )
    lines = [
        docstring,
        "EVENT_TYPES: frozenset[str] = frozenset(",
        "    {",
    ]
    lines.extend(f'        "{name}",' for name in sorted(artifacts.event_types))
    lines.append("    }")
    lines.append(")")
    return "\n".join(lines) + "\n"


ROUTES_TEMPLATE = '''"""The routing table: the 148-operation scope of this world. Data, not code.

Every entry's `(method, pattern)` matches the pinned spec3.json verbatim,
placeholder names included, and the spec pipeline validates that on every
regeneration — so a typo'd path or a spec bump that moves the surface fails
generation rather than silently narrowing discovery (components/discovery.md
§1). Handlers and ParamSpecs attach to these entries in the dispatcher phase;
`alias_of` will mark the eight legacy aliases that share a canonical handler
(components/dispatcher.md §3.1.3).

Bootstrapped mechanically by `python -m tools_dev.prune_spec --bootstrap-routes`
and hand-maintained thereafter.
"""

from dataclasses import dataclass
from typing import Final

__all__ = ["ALL", "Route"]


@dataclass(frozen=True, slots=True)
class Route:
    """One routed operation: the HTTP verb, the path pattern with `{placeholder}`
    segments as they appear in the spec, and the spec's own operationId."""

    method: str
    pattern: str
    op_id: str
'''

METHOD_ORDER = {"GET": 0, "POST": 1, "DELETE": 2}


def _render_routes(routes: Sequence[Route]) -> str:
    lines = [ROUTES_TEMPLATE, "", "ALL: Final[tuple[Route, ...]] = ("]
    by_root: dict[str, list[Route]] = {}
    for route in routes:
        root = "/".join(route.pattern.split("/")[:3])
        by_root.setdefault(root, []).append(route)
    for root in sorted(by_root):
        lines.append(f"    # {root.removeprefix('/v1/')}")
        for route in sorted(by_root[root], key=lambda r: (r.pattern, METHOD_ORDER[r.method])):
            inline = (
                f'Route(method="{route.method}", pattern="{route.pattern}", op_id="{route.op_id}"),'
            )
            if len(f"    {inline}") <= 100:
                lines.append(f"    {inline}")
            else:
                # The trailing comma is magic: it holds the one-argument-per-line
                # shape stable under `ruff format --check`.
                lines.append("    Route(")
                lines.append(f'        method="{route.method}",')
                lines.append(f'        pattern="{route.pattern}",')
                lines.append(f'        op_id="{route.op_id}",')
                lines.append("    ),")
    lines.append(")")
    return "\n".join(lines) + "\n"


# --- Discovery index (architecture §5.1) --------------------------------------

CATALOGUE_PATH = SPEC_DIR / "mcp_catalogue.jsonl"

# Placeholder normalisation: the real MCP uses {id} everywhere
# (functional spec §7). Our route patterns use {customer}, {invoice} etc.
_PATH_PLACEHOLDER = re.compile(r"\{[^}]+\}")


def _normalise_path(path: str) -> str:
    """Replace all path placeholders with ``{id}`` (discovery output only)."""
    return _PATH_PLACEHOLDER.sub("{id}", path)


def _derive_tag(path: str, response_ref: str | None) -> str:
    """Derive the tag from the response schema ref or the path.

    The real MCP returns tags like ``["customer"]``, ``["issuing.card"]``,
    ``["balance_transaction"]``. The schema ref name matches these exactly
    (``customer``, ``issuing.card``).  For list endpoints whose response
    ref is not directly the schema name, we fall back to path-based derivation.
    """
    if response_ref:
        match = REF_PATTERN.fullmatch(response_ref)
        if match:
            name = match.group(1)
            if not name.startswith("deleted_"):
                return name
    # Path-based fallback: /v1/customers -> customer, /v1/issuing/cards -> issuing.card
    segments = [
        s for s in path.split("/") if s and s != "v1" and s != "v2" and not s.startswith("{")
    ]
    if not segments:
        return ""
    # Join with dot for multi-level (issuing/cards -> issuing.card)
    # Singularise the last segment (remove trailing 's' heuristic)
    parts = []
    for i, seg in enumerate(segments):
        if i == len(segments) - 1:
            # Simple singularisation: remove trailing 's' for common patterns
            if seg.endswith("ies"):
                seg = seg[:-3] + "y"
            elif seg.endswith("ses") or seg.endswith("ches"):
                seg = seg[:-2]
            elif seg.endswith("s") and not seg.endswith("ss"):
                seg = seg[:-1]
        parts.append(seg)
    return ".".join(parts)


def _response_ref(operation: dict[str, Any]) -> str | None:
    """Extract the response schema $ref from an operation."""
    resp_200 = operation.get("responses", {}).get("200", {})
    content = resp_200.get("content", {}).get("application/json", {}).get("schema", {})
    # Direct ref
    if "$ref" in content:
        return content["$ref"]
    # List envelope: data.items.$ref
    items = content.get("properties", {}).get("data", {}).get("items", {})
    if "$ref" in items:
        return items["$ref"]
    return None


def _generate_keywords(path: str, method: str, summary: str, tag: str) -> list[str]:
    """Generate keywords matching the real MCP's pattern.

    Order (from live probe 2026-09-22): path segments (with underscore
    splits), HTTP verb, path placeholder names (without braces),
    summary verb, tag (with underscore splits but NOT dot splits).

    Example GetBalanceTransactions:
      ['v1', 'balance_transactions', 'balance', 'transactions', 'get',
       'list', 'balance_transaction', 'transaction']
    Example GetIssuingCardsCard:
      ['v1', 'issuing', 'cards', 'get', 'card', 'retrieve', 'issuing.card']
    """
    kw: list[str] = []
    seen: set[str] = set()

    def add(word: str) -> None:
        w = word.lower()
        if w and w not in seen:
            seen.add(w)
            kw.append(w)

    # 1. Path segments (non-placeholder) with underscore splits
    placeholders: list[str] = []
    for seg in path.split("/"):
        if not seg:
            continue
        if seg.startswith("{") and seg.endswith("}"):
            placeholders.append(seg[1:-1])
        else:
            add(seg)
            for part in seg.split("_"):
                add(part)

    # 2. HTTP verb
    add(method.lower())

    # 3. Path placeholder names (without braces) -- the live server
    # places these after the verb and before the summary verb.
    for ph in placeholders:
        add(ph)

    # 4. Summary verb (first word of summary, lowered)
    summary_words = summary.split()
    if summary_words:
        add(summary_words[0].lower())

    # 5. Tag and tag underscore parts.  The live server does NOT
    # dot-split dotted tags (e.g. 'issuing.card' is one keyword,
    # NOT three).  Underscore splits are included.
    if tag:
        add(tag)
        for part in tag.split("_"):
            add(part)

    return kw


def _discovery_param(
    name: str, schema: dict[str, Any], required: bool, description: str
) -> dict[str, Any]:
    """Build a parameter entry for the discovery index.

    Unlike the old index, this nests to full depth (DT-17) and uses the
    live server's shape: {type, description, required, enum?, properties?}.
    """
    doc: dict[str, Any] = {}
    doc["type"] = _discovery_type(schema)
    doc["description"] = _strip_markup(description)
    doc["required"] = required

    # Enum values
    enum = schema.get("enum")
    if enum is None:
        for union_key in ("anyOf", "oneOf"):
            for member in schema.get(union_key, []):
                if isinstance(member, dict) and "enum" in member:
                    enum = member["enum"]
                    break
            if enum is not None:
                break
    if enum is not None:
        doc["enum"] = list(enum)

    # Nested properties (full depth, DT-17)
    props = _discovery_properties(schema)
    if props:
        doc["properties"] = props

    # Array items
    if schema.get("type") == "array":
        items_schema = schema.get("items", {})
        if items_schema:
            items_doc: dict[str, Any] = {}
            items_doc["type"] = _discovery_type(items_schema)
            items_desc = items_schema.get("description", "")
            items_doc["description"] = _strip_markup(items_desc) if items_desc else ""
            items_doc["required"] = False
            items_props = _discovery_properties(items_schema)
            if items_props:
                items_doc["properties"] = items_props
            doc["items"] = items_doc

    return doc


def _discovery_type(schema: dict[str, Any]) -> str:
    """Type string for a discovery parameter."""
    if "$ref" in schema:
        return "object"
    for union_key in ("anyOf", "oneOf"):
        members = schema.get(union_key)
        if isinstance(members, list) and members:
            types = []
            for member in members:
                t = _discovery_type(member)
                if t not in types:
                    types.append(t)
            if len(types) == 1:
                return types[0]
            return " | ".join(types)
    return str(schema.get("type", "object"))


def _discovery_properties(schema: dict[str, Any]) -> dict[str, Any]:
    """Nested properties for a discovery parameter, recursing to full depth."""
    props_schema: dict[str, Any] = {}
    if "properties" in schema:
        props_schema = schema["properties"]
    else:
        for union_key in ("anyOf", "oneOf"):
            for member in schema.get(union_key, []):
                if isinstance(member, dict) and "properties" in member:
                    props_schema = member["properties"]
                    break
            if props_schema:
                break

    if not props_schema:
        return {}

    required_set = set(schema.get("required", []))
    result: dict[str, Any] = {}
    for name, prop in props_schema.items():
        result[name] = _discovery_param(
            name, prop, name in required_set, prop.get("description", "")
        )
    return result


def _build_discovery_params(
    operation: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Build the {path, query, body} parameter groups for a discovery document."""
    path_params: dict[str, Any] = {}
    query_params: dict[str, Any] = {}
    body_params: dict[str, Any] = {}

    for parameter in operation.get("parameters", []):
        schema = parameter.get("schema", {})
        location = parameter.get("in", "query")
        name = parameter["name"]
        doc = _discovery_param(
            name,
            schema,
            bool(parameter.get("required")),
            parameter.get("description", ""),
        )
        if location == "path":
            path_params[name] = doc
        else:
            query_params[name] = doc

    content = (
        operation.get("requestBody", {}).get("content", {}).get("application/x-www-form-urlencoded")
    )
    if content:
        schema = content.get("schema", {})
        properties = {}
        if "properties" in schema:
            properties = schema["properties"]
        else:
            for union_key in ("anyOf", "oneOf"):
                for member in schema.get(union_key, []):
                    if isinstance(member, dict) and "properties" in member:
                        properties = member["properties"]
                        break
                if properties:
                    break

        required = set(schema.get("required", []))
        for name, prop in properties.items():
            body_params[name] = _discovery_param(
                name, prop, name in required, prop.get("description", "")
            )

    return {"path": path_params, "query": query_params, "body": body_params}


def build_discovery_index(full_spec: dict[str, Any]) -> dict[str, Any]:
    """Build the discovery index: one details document per catalogued operation.

    Reads the catalogue from the committed artifact to know which operations
    are catalogued (architecture §5.1). The index is keyed by operation id.
    """
    # Load catalogue
    if not CATALOGUE_PATH.is_file():
        msg = f"{CATALOGUE_PATH} not found — run enumerate_catalogue.py first"
        raise GenerationError(msg)
    catalogue_text = CATALOGUE_PATH.read_text()
    catalogued_ops: dict[str, list[str]] = {}  # op_id -> permissions
    for line in catalogue_text.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("verdict") == "catalogued":
            catalogued_ops[rec["op"]] = rec.get("permissions", [])

    api_version = full_spec["info"]["version"]
    paths = full_spec["paths"]
    index: dict[str, Any] = {}

    for path, path_item in paths.items():
        for method_lower, operation in path_item.items():
            if method_lower not in ("get", "post", "delete"):
                continue
            op_id = operation.get("operationId", "")
            if op_id not in catalogued_ops:
                continue

            method = method_lower.upper()
            summary = _strip_markup(operation.get("summary", ""))
            description = _strip_markup(operation.get("description", ""))
            ref = _response_ref(operation)
            tag = _derive_tag(path, ref)

            keywords = _generate_keywords(path, method, summary, tag)
            parameters = _build_discovery_params(operation)
            normalised_path = _normalise_path(path)

            # Normalise path parameter names to match {id}.
            # All placeholders become {id} in the normalised path, so
            # every path parameter maps to the single key "id".  When
            # multiple path params exist (e.g. /v1/customers/{customer}/
            # payment_methods/{payment_method}), we keep the LAST one --
            # in practice it is the most specific resource identifier,
            # and the real MCP's details doc shows a single "id" entry.
            if parameters["path"]:
                last_val = list(parameters["path"].values())[-1]
                parameters["path"] = {"id": last_val}

            doc: dict[str, Any] = {
                "id": op_id,
                "method": method,
                "path": normalised_path,
                "summary": summary,
                "description": description,
                "tags": [tag] if tag else [],
                "keywords": keywords,
                "parameters": parameters,
                "required_permissions": catalogued_ops[op_id],
                "openapi_spec_version": api_version,
            }
            index[op_id] = doc

    return index


# --- The CLI ------------------------------------------------------------------


def _load_full_spec() -> tuple[dict[str, Any], str]:
    if not SPEC_PATH.is_file():
        msg = (
            f"{SPEC_PATH} is absent. It is git-ignored; fetch it with the "
            "re-record command in research/MANIFEST.md and verify its sha256."
        )
        raise SystemExit(msg)
    blob = SPEC_PATH.read_bytes()
    return json.loads(blob), hashlib.sha256(blob).hexdigest()


def _load_event_types() -> frozenset[str]:
    return frozenset(
        line.strip() for line in EVENT_TYPES_TXT.read_text().splitlines() if line.strip()
    )


def _committed(name: str) -> str | None:
    path = SPEC_DIR / name
    return path.read_text() if path.is_file() else None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="regenerate in memory and exit non-zero if any committed file would change",
    )
    parser.add_argument(
        "--bootstrap-routes",
        action="store_true",
        help="mechanically rewrite dispatch/routes.py's table from the spec (bootstrap only)",
    )
    args = parser.parse_args(argv)

    full_spec, source_sha = _load_full_spec()

    if args.bootstrap_routes:
        ROUTES_PY.write_text(_render_routes(derive_operations(full_spec)))
        print(f"wrote {ROUTES_PY.relative_to(REPO)}")
        return 0

    from seahaven_stripe_world.dispatch import routes as routes_module

    artifacts = build_artifacts(full_spec, routes_module.ALL, _load_event_types())
    discovery_index = build_discovery_index(full_spec)
    expected: dict[str, str] = {
        "spec3.min.json": _dump_canonical(artifacts.spec3_min) + "\n",
        "spec3.min.json.sha256": f"{source_sha}\n",
        "expandable.py": _render_expandable(artifacts),
        "enums.py": _render_enums(artifacts),
        "event_types.py": _render_event_types(artifacts),
        "schema_rules.json": _dump_canonical(artifacts.schema_rules) + "\n",
        "discovery_index.json": _dump_canonical(discovery_index) + "\n",
    }

    if args.check:
        drifted = [name for name, content in expected.items() if _committed(name) != content]
        for name in drifted:
            print(f"drifted: src/seahaven_stripe_world/spec/{name}", file=sys.stderr)
        return 1 if drifted else 0

    for name, content in expected.items():
        (SPEC_DIR / name).write_text(content)
        print(f"wrote src/seahaven_stripe_world/spec/{name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
