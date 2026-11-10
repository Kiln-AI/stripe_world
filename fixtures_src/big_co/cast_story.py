"""The dense cast as steps (`cast.py`): a customer at each member's `created`, then one step per
beat, every one an API call through the world's dispatcher at the beat's instant.

**The drawn population replays exactly as it would without the cast.** Every cast step (its
beats, and its subscriptions' renewals, retries and finalizations) runs on a `CastTimeline`: the
company's one timeline, so history interleaves in time order, but with an id stream of the
cast's own (`seahaven.ids.Ids`), so no id the population mints moves. The cast has its own
subscription driver with `CastHooks` (a retry pays when the card it would charge is good; an
unpaid subscription closes 45 days on, the account's rule), never draws from the population's
`rng`, and schedules its own April SLA credits by the same rule, so the population's credits
keep their slots. What the cast still shares is the account balance, so payout amounts include
its money.
"""

import dataclasses
import hashlib
from collections.abc import Callable, Sequence
from typing import Any

import seahaven
from fixtures_src.big_co.cast import (
    Accept,
    Adjust,
    Beat,
    CancelAtPeriodEnd,
    CancelNow,
    Card,
    CreditNote,
    Evidence,
    InvoiceMetadata,
    Member,
    Move,
    Onboarding,
    Pay,
    Refund,
    Retier,
    ScheduleDowngrade,
    Seats,
    Service,
    SetMetadata,
    Subscribe,
)
from fixtures_src.big_co.shape import Shape
from fixtures_src.big_co.simulate import SLA_SELECT_AT, Catalog, Lives, phase_tax
from fixtures_src.replay import cards
from fixtures_src.replay.client import Client
from fixtures_src.replay.clock import plus
from fixtures_src.replay.subscriptions import Subscriptions, finalize_when_due
from fixtures_src.replay.timeline import FixtureBuildError, Timeline
from seahaven.ids import Ids

from seahaven_stripe_world import _json, _time
from seahaven_stripe_world.billing import magic_cards

__all__ = ["CastHooks", "CastStory", "CastTimeline"]

# The cast's own id stream: fixed, so the cast's ids are as reproducible as the population's.
CAST_IDS_SEED = hashlib.sha256(b"big_co dense cast").digest()

_GOOD = frozenset(magic_cards.fingerprint(card.number) for card in cards.GOOD)


class CastTimeline(Timeline):
    """The company's timeline, seen by the cast: every step it adds runs with the cast's ids."""

    def __init__(self, timeline: Timeline, ids: Ids) -> None:
        self.timeline = timeline
        self.ids = ids
        self.until = timeline.until

    @property
    def now(self) -> str:
        return self.timeline.now

    def add(self, at: str, label: str, run: Callable[[seahaven.Ctx], None]) -> bool:
        ids = self.ids

        def in_cast_stream(ctx: seahaven.Ctx) -> None:
            run(dataclasses.replace(ctx, ids=ids))

        return self.timeline.add(at, label, in_cast_stream)

    def run(self) -> None:
        raise FixtureBuildError("run the company's timeline, not the cast's view of it")


class CastStory:
    def __init__(
        self, tl: Timeline, client: Client, catalog: Catalog, lives: Lives, shape: Shape
    ) -> None:
        self.tl = CastTimeline(tl, Ids(CAST_IDS_SEED))
        self.client = client
        self.catalog = catalog
        self.lives = lives
        self.shape = shape
        self.customers: dict[str, str] = {}  # member key -> customer id
        self.subs: dict[str, list[str]] = {}  # member key -> subscription ids, oldest first
        self.members: dict[str, Member] = {}
        self.owned: set[str] = set()  # every cast subscription id
        self.driver = Subscriptions(self.tl, client, CastHooks(self))

    def _driver(self) -> Subscriptions:
        return self.driver

    # --- scheduling -----------------------------------------------------------------------------

    def schedule(self, cast: Sequence[Member]) -> None:
        for member in cast:
            self.members[member.key] = member
            self.tl.add(member.created, f"cast {member.key}", self._create(member))
            for beat in member.beats:
                self.tl.add(beat.at, f"cast {member.key}: {type(beat).__name__}",
                            self._beat(member.key, beat))  # fmt: skip
        self.tl.add(SLA_SELECT_AT, "cast SLA batch", self._sla_select)

    def _sla_select(self, ctx: seahaven.Ctx) -> None:
        """The April outage credits for the cast, by the account's rule (`Lives`)."""
        customers = self.lives.sla_customers(ctx, only=set(self.customers.values()))
        for slot, customer in zip(Lives.sla_slots(len(customers)), customers, strict=True):
            self.tl.add(slot, "cast SLA credit", self.lives.sla_credit(customer))

    def _create(self, member: Member) -> Callable[[seahaven.Ctx], None]:
        def run(ctx: seahaven.Ctx) -> None:
            params: dict[str, Any] = {
                "name": member.name,
                "email": member.email,
                "phone": member.phone,
                "address": member.address_param(),
            }
            if member.description is not None:
                params["description"] = member.description
            if member.metadata:
                params["metadata"] = dict(member.metadata)
            self.customers[member.key] = self.client.call(ctx, "POST", "/v1/customers", params)[
                "id"
            ]
            self.lives.sla_excluded.add(self.customers[member.key])

        return run

    # --- lookups --------------------------------------------------------------------------------

    def _sub(self, key: str) -> str:
        subs = self.subs.get(key)
        if not subs:
            raise FixtureBuildError(f"cast {key} has no subscription")
        return subs[-1]

    def _resolve(self, value: str) -> str:
        """`{cus:key}`, `{sub:key}` or `{prev_sub:key}` -> the id it names."""
        if not (value.startswith("{") and value.endswith("}")):
            return value
        kind, key = value[1:-1].split(":", 1)
        if kind == "cus":
            return self.customers[key]
        if kind == "sub":
            return self._sub(key)
        if kind == "prev_sub":
            return self.subs[key][-2]
        raise FixtureBuildError(f"unknown reference {value!r}")

    def _metadata(self, metadata: dict[str, str]) -> dict[str, str]:
        return {k: self._resolve(v) for k, v in metadata.items()}

    def _seat_item(self, ctx: seahaven.Ctx, sub_id: str) -> dict[str, Any]:
        row = ctx.db.one(
            "SELECT id, price, quantity FROM subscription_items WHERE subscription = ?"
            " ORDER BY x_seq LIMIT 1",
            sub_id,
        )
        if row is None:
            raise FixtureBuildError(f"{sub_id} has no items")
        return dict(row)

    def _interval_suffix(self, ctx: seahaven.Ctx, price: str) -> str:
        row = ctx.db.one("SELECT recurring FROM prices WHERE id = ?", price)
        recurring = _json.loads(row["recurring"]) if row is not None else None
        interval = recurring.get("interval") if isinstance(recurring, dict) else None
        return "annual" if interval == "year" else "monthly"

    def _state_rate(self, ctx: seahaven.Ctx, customer: str) -> list[str]:
        """The account's tax habit: the rate of the customer's address state, if it has one."""
        row = ctx.db.one(
            "SELECT json_extract(address, '$.state') AS state, tax_exempt FROM customers"
            " WHERE id = ?",
            customer,
        )
        if row is None or row["tax_exempt"] == "exempt":
            return []
        rate = self.catalog.tax.get(str(row["state"]))
        return [] if rate is None else [rate]

    def _charges(self, ctx: seahaven.Ctx, customer: str, *, services: bool) -> list[str]:
        """The customer's succeeded charges, oldest first: services payments (no invoice) or
        invoice payments."""
        test = "NOT EXISTS" if services else "EXISTS"
        return [
            str(r["id"])
            for r in ctx.db.rows(
                "SELECT c.id FROM charges c WHERE c.customer = ? AND c.status = 'succeeded'"
                f" AND {test} (SELECT 1 FROM invoices i WHERE i._charge = c.id) ORDER BY c.x_seq",
                customer,
            )
        ]

    def _latest_dispute(self, ctx: seahaven.Ctx, customer: str) -> str:
        row = ctx.db.one(
            "SELECT d.id FROM disputes d JOIN charges c ON c.id = d.charge WHERE c.customer = ?"
            " ORDER BY d.x_seq DESC LIMIT 1",
            customer,
        )
        if row is None:
            raise FixtureBuildError(f"{customer}: no dispute")
        return str(row["id"])

    # --- beats ----------------------------------------------------------------------------------

    def _beat(self, key: str, beat: Beat) -> Callable[[seahaven.Ctx], None]:
        def run(ctx: seahaven.Ctx) -> None:
            self._run(ctx, key, beat)

        return run

    def _run(self, ctx: seahaven.Ctx, key: str, beat: Beat) -> None:
        client, customer = self.client, self.customers[key]
        match beat:
            case Card():
                pm = client.add_card(ctx, customer, beat.card, exp=beat.exp, default=beat.default)
                if beat.on_subscription:
                    client.update_subscription(ctx, self._sub(key), {"default_payment_method": pm})
            case Subscribe():
                self._subscribe(ctx, key, customer, beat)
            case Seats():
                sub_id = self._sub(key)
                item = self._seat_item(ctx, sub_id)
                client.update_subscription(
                    ctx,
                    sub_id,
                    {
                        "items": [{"id": item["id"], "quantity": beat.quantity}],
                        "proration_behavior": beat.proration,
                    },
                )
                self._driver().follow(ctx, sub_id)
            case Retier():
                sub_id = self._sub(key)
                item = self._seat_item(ctx, sub_id)
                suffix = self._interval_suffix(ctx, str(item["price"]))
                client.update_subscription(
                    ctx,
                    sub_id,
                    {
                        "items": [
                            {
                                "id": item["id"],
                                "price": self.catalog.prices[f"{beat.tier}_{suffix}"],
                                "quantity": beat.quantity,
                            }
                        ],
                        "proration_behavior": beat.proration,
                    },
                )
                self._driver().follow(ctx, sub_id)
            case CancelAtPeriodEnd():
                sub_id = self._sub(key)
                client.update_subscription(
                    ctx,
                    sub_id,
                    {
                        "cancel_at_period_end": True,
                        "cancellation_details": {"feedback": beat.feedback},
                    },
                )
                self._driver().follow(ctx, sub_id)
            case CancelNow():
                sub_id = self._sub(key)
                client.cancel_subscription(ctx, sub_id, feedback=beat.feedback)
                self._driver().follow(ctx, sub_id)
            case Move():
                address = {
                    "line1": beat.line1,
                    "city": beat.city,
                    "state": beat.state,
                    "postal_code": beat.postal_code,
                    "country": "US",
                }
                client.call(ctx, "POST", f"/v1/customers/{customer}", {"address": address})
                sub_id = self._sub(key)
                client.update_subscription(
                    ctx, sub_id, {"default_tax_rates": self._state_rate(ctx, customer)}
                )
            case Service():
                self._service(ctx, customer, beat)
            case Refund():
                if beat.of == "invoice":
                    charge = self._charges(ctx, customer, services=False)[-1]
                elif beat.of.startswith("service:"):
                    charge = self._charges(ctx, customer, services=True)[int(beat.of[8:])]
                else:
                    raise FixtureBuildError(f"cast {key}: refund of {beat.of!r}")
                client.refund(ctx, charge, amount=beat.amount, reason=beat.reason)
            case CreditNote():
                invoice = ctx.db.one(
                    "SELECT id FROM invoices WHERE customer = ? AND status = 'paid'"
                    " AND parent_subscription IS NOT NULL AND total > 0"
                    " ORDER BY x_seq DESC LIMIT 1",
                    customer,
                )
                if invoice is None:
                    raise FixtureBuildError(f"cast {key}: no paid invoice to credit")
                client.call(
                    ctx,
                    "POST",
                    "/v1/credit_notes",
                    {
                        "invoice": invoice["id"],
                        "amount": beat.amount,
                        "credit_amount": beat.amount,
                        "reason": beat.reason,
                    },
                )
            case Adjust():
                client.call(
                    ctx,
                    "POST",
                    f"/v1/customers/{customer}/balance_transactions",
                    {"amount": beat.amount, "currency": "usd", "description": beat.description},
                )
            case Evidence():
                client.call(
                    ctx,
                    "POST",
                    f"/v1/disputes/{self._latest_dispute(ctx, customer)}",
                    {"evidence": {"uncategorized_text": beat.text}, "submit": True},
                )
            case Accept():
                client.call(
                    ctx, "POST", f"/v1/disputes/{self._latest_dispute(ctx, customer)}/close"
                )
            case Onboarding():
                client.invoice_item(ctx, customer, self.catalog.prices[beat.price])
                params: dict[str, Any] = {
                    "customer": customer,
                    "collection_method": "send_invoice",
                    "days_until_due": 30,
                    "pending_invoice_items_behavior": "include",
                    "auto_advance": True,
                    "description": "FieldOps onboarding package",
                }
                invoice = client.call(ctx, "POST", "/v1/invoices", params)
                if beat.po_number is not None:
                    # Set on the draft by update: this world's create drops `metadata`.
                    client.call(
                        ctx,
                        "POST",
                        f"/v1/invoices/{invoice['id']}",
                        {"metadata": {"po_number": beat.po_number}},
                    )
                finalize_when_due(self.tl, client, invoice, lambda _ctx, _inv: None)
            case Pay():
                row = ctx.db.one(
                    "SELECT id FROM invoices WHERE customer = ? AND status = 'open'"
                    " ORDER BY x_seq LIMIT 1",
                    customer,
                )
                if row is None:
                    raise FixtureBuildError(f"cast {key}: no open invoice to pay")
                client.pay_invoice(ctx, str(row["id"]), out_of_band=beat.out_of_band)
            case InvoiceMetadata():
                row = ctx.db.one(
                    "SELECT id FROM invoices WHERE customer = ? ORDER BY x_seq DESC LIMIT 1",
                    customer,
                )
                if row is None:
                    raise FixtureBuildError(f"cast {key}: no invoice")
                client.call(ctx, "POST", f"/v1/invoices/{row['id']}", {"metadata": beat.metadata})
            case SetMetadata():
                metadata = self._metadata(beat.metadata)
                if beat.on == "customer":
                    client.call(ctx, "POST", f"/v1/customers/{customer}", {"metadata": metadata})
                else:
                    client.update_subscription(ctx, self._sub(key), {"metadata": metadata})
            case ScheduleDowngrade():
                self._schedule_downgrade(ctx, key, customer, beat.tier)

    def _subscribe(self, ctx: seahaven.Ctx, key: str, customer: str, beat: Subscribe) -> None:
        member = self.members[key]
        suffix = "annual" if beat.interval == "year" else "monthly"
        invoiced = beat.tier == "enterprise"
        if invoiced:
            if beat.enterprise_rate is None:
                raise FixtureBuildError(f"cast {key}: an Enterprise deal without a rate")
            seat_price = self.client.call(
                ctx,
                "POST",
                "/v1/prices",
                {
                    "product": self.catalog.products["enterprise"],
                    "unit_amount": beat.enterprise_rate * 12,
                    "currency": "usd",
                    "recurring": {"interval": "year"},
                    "nickname": f"Enterprise — {member.name} {beat.at[:4]}",
                },
            )["id"]
        else:
            seat_price = self.catalog.prices[f"{beat.tier}_{suffix}"]
        items: list[dict[str, Any]] = [{"price": seat_price, "quantity": beat.seats}]
        if beat.sms:
            items.append({"price": self.catalog.prices[f"sms_{suffix}"]})
        params: dict[str, Any] = {
            "customer": customer,
            "items": items,
            "collection_method": "send_invoice" if invoiced else "charge_automatically",
        }
        if invoiced:
            params["days_until_due"] = 30
        if rates := self._state_rate(ctx, customer):
            params["default_tax_rates"] = rates
        if beat.coupon is not None:
            params["discounts"] = [{"coupon": beat.coupon}]
        if beat.trial_days is not None:
            params["trial_period_days"] = beat.trial_days
        elif beat.trial_end is not None:
            params["trial_end"] = _time.to_unix(beat.trial_end)
        if beat.trial_days is not None or beat.trial_end is not None:
            behavior = "create_invoice" if invoiced else "pause"
            params["trial_settings"] = {"end_behavior": {"missing_payment_method": behavior}}
        if beat.metadata:
            params["metadata"] = self._metadata(beat.metadata)
        sub_id = str(self.client.call(ctx, "POST", "/v1/subscriptions", params)["id"])
        self.subs.setdefault(key, []).append(sub_id)
        self.owned.add(sub_id)
        self._driver().follow(ctx, sub_id)

    def _service(self, ctx: seahaven.Ctx, customer: str, beat: Service) -> None:
        if beat.card is not None:
            pm = self.client.add_card(ctx, customer, beat.card, exp=(4, 2029), default=False)
        else:
            row = ctx.db.one(
                "SELECT json_extract(invoice_settings, '$.default_payment_method') AS pm"
                " FROM customers WHERE id = ?",
                customer,
            )
            if row is None or row["pm"] is None:
                raise FixtureBuildError(f"{customer} has no default card")
            pm = str(row["pm"])
        amount = {
            "On-site crew training day": 89900,
            "Legacy data import": 49900,
            "Custom dispatch report build": 34900,
            "Technician app rollout session": 24900,
        }[beat.description]
        intent = self.client.call(
            ctx,
            "POST",
            "/v1/payment_intents",
            {
                "amount": amount,
                "currency": "usd",
                "customer": customer,
                "payment_method": pm,
                "confirm": True,
                "off_session": True,
                "description": beat.description,
            },
        )
        disputes = (cards.DISPUTE_FRAUDULENT, cards.DISPUTE_NOT_RECEIVED, cards.DISPUTE_INQUIRY)
        opened = ctx.db.one("SELECT id FROM disputes WHERE payment_intent = ?", intent["id"])
        if beat.card in disputes and opened is None:
            raise FixtureBuildError(f"card {beat.card.number} opened no dispute")

    def _schedule_downgrade(self, ctx: seahaven.Ctx, key: str, customer: str, tier: str) -> None:
        """As `Lives._schedule_downgrade`: the account makes every scheduled downgrade this way."""
        sub_id = self._sub(key)
        period = ctx.db.one(
            "SELECT MIN(current_period_start) AS start_at, MIN(current_period_end) AS end_at"
            " FROM subscription_items WHERE subscription = ?",
            sub_id,
        )
        items = ctx.db.rows(
            "SELECT price, quantity FROM subscription_items WHERE subscription = ? ORDER BY x_seq",
            sub_id,
        )
        if period is None or not items:
            raise FixtureBuildError(f"cast {key}: nothing to downgrade")
        current = [{"price": r["price"], "quantity": int(r["quantity"] or 1)} for r in items]
        suffix = self._interval_suffix(ctx, str(items[0]["price"]))
        low, high = self.shape.seats[tier]
        later = [dict(item) for item in current]
        later[0] = {
            "price": self.catalog.prices[f"{tier}_{suffix}"],
            "quantity": min(high, max(low, current[0]["quantity"])),
        }
        taxed = phase_tax(ctx, sub_id)
        schedule = self.client.call(
            ctx, "POST", "/v1/subscription_schedules",
            {"customer": customer, "from_subscription": sub_id},
        )["id"]  # fmt: skip
        self.client.call(
            ctx,
            "POST",
            f"/v1/subscription_schedules/{schedule}",
            {
                "end_behavior": "release",
                "phases": [
                    {
                        "items": current,
                        **taxed,
                        "start_date": _time.to_unix(str(period["start_at"])),
                        "end_date": _time.to_unix(str(period["end_at"])),
                    },
                    {"items": later, "iterations": 1, **taxed},
                ],
            },
        )


class CastHooks:
    """The driver's hooks for the cast's subscriptions."""

    def __init__(self, story: CastStory) -> None:
        self.story = story

    def before_boundary(self, ctx: seahaven.Ctx, sub_id: str, n: int) -> None:
        pass

    def after_boundary(self, ctx: seahaven.Ctx, sub_id: str, n: int) -> None:
        pass

    def on_open_invoice(self, ctx: seahaven.Ctx, sub_id: str, invoice_id: str) -> None:
        pass  # contracts are paid by `Pay` beats

    def on_retry(self, ctx: seahaven.Ctx, sub_id: str, invoice_id: str, attempt: int) -> bool:
        """Pay when the card the retry would charge (the subscription's own, else the
        customer's default) is a good one."""
        row = ctx.db.one(
            "SELECT json_extract(pm.rail, '$.fingerprint') AS fp FROM subscriptions s"
            " JOIN customers c ON c.id = s.customer JOIN payment_methods pm ON pm.id ="
            " COALESCE(s.default_payment_method,"
            " json_extract(c.invoice_settings, '$.default_payment_method')) WHERE s.id = ?",
            sub_id,
        )
        return row is not None and row["fp"] in _GOOD

    def on_status_change(self, ctx: seahaven.Ctx, sub_id: str, old: str, new: str) -> None:
        """An unpaid subscription is closed by customer success 45 days on (as `Lives` does)."""
        if new != "unpaid":
            return
        story = self.story
        when = plus(ctx.clock.iso(), days=story.shape.unpaid_cancel_after_days)

        def close(ctx: seahaven.Ctx) -> None:
            row = ctx.db.one("SELECT status FROM subscriptions WHERE id = ?", sub_id)
            if row is None or row["status"] not in ("active", "past_due", "trialing", "unpaid"):
                return
            story.client.cancel_subscription(
                ctx,
                sub_id,
                feedback="customer_service",
                comment="Unpaid: closed by customer success",
            )
            story.driver.follow(ctx, sub_id)

        story.tl.add(when, f"close unpaid {sub_id}", close)
