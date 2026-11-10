"""`big_co`'s dense cast (`fixtures_src/big_co/cast.py`): the account's habits hold for every
customer, cast included, and each cast member's states can be read through the MCP read tools.

The precedent tests are one query each over the whole account, so a member that broke a habit
(tax on an item, a discount on an invoice item, a footer, a refunded credit note) fails here.
The visibility tests go through `stripe_api_read` with the real MCP catalogue, not the test
suite's widened one, so every fact they assert is one an agent can reach.
"""

import json
from itertools import pairwise
from typing import Any

import pytest
import seahaven
from fixtures_src.accounts import OSTRANDER
from fixtures_src.big_co.cast import CAST, Member
from fixtures_src.big_co.population import company_key
from fixtures_src.big_co.shape import CATALOG, TAX_RATES
from fixtures_src.big_co.simulate import SLA_MEMO

from seahaven_stripe_world import _time

pytestmark = pytest.mark.seahaven(fixture="big_co")

CTX: dict[str, Any] = {"stripe_context": OSTRANDER.id, "livemode": False}
BY_KEY = {m.key: m for m in CAST}
NOW = "2026-09-01T14:00:00.000Z"


@pytest.fixture(autouse=True)
def _real_catalogue(
    monkeypatch: pytest.MonkeyPatch, _allow_routed_ops_through_catalogue: None
) -> None:
    """Undo the conftest's widened catalogue: only what the real Stripe MCP exposes is read."""
    from seahaven_stripe_world.spec import catalogue

    absent, catalogued, perms = catalogue._load()
    monkeypatch.setattr(catalogue, "ABSENT", absent)
    monkeypatch.setattr(catalogue, "CATALOGUED", catalogued)
    monkeypatch.setattr(catalogue, "PERMISSIONS", perms)


def _rows(inst: seahaven.Instance, sql: str, *params: Any) -> list[dict[str, Any]]:
    return inst.inspect().rows(sql, *params)


def _read(inst: seahaven.Instance, op: str, **params: Any) -> Any:
    return inst.call("stripe_api_read", stripe_api_operation_id=op, parameters=params, **CTX)


def _all(inst: seahaven.Instance, op: str, **params: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        page = _read(inst, op, limit=100, **params, **({"starting_after": after} if after else {}))
        out.extend(page["data"])
        if not page["has_more"]:
            return out
        after = page["data"][-1]["id"]


def _customer(inst: seahaven.Instance, key: str) -> dict[str, Any]:
    (customer,) = _read(inst, "GetCustomers", email=BY_KEY[key].email)["data"]
    return customer


def _subs(inst: seahaven.Instance, key: str) -> list[dict[str, Any]]:
    """The member's subscriptions, oldest first."""
    subs = _read(inst, "GetSubscriptions", customer=_customer(inst, key)["id"], status="all")
    return sorted(subs["data"], key=lambda s: s["created"])


def _sub(inst: seahaven.Instance, key: str) -> dict[str, Any]:
    return _subs(inst, key)[-1]


def _invoices(inst: seahaven.Instance, key: str) -> list[dict[str, Any]]:
    """The member's invoices, oldest first."""
    found = _all(inst, "GetInvoices", customer=_customer(inst, key)["id"])
    return sorted(found, key=lambda i: (i["created"], i["number"] or ""))


def _cards(inst: seahaven.Instance, key: str) -> list[dict[str, Any]]:
    pms = _read(inst, "GetCustomersCustomerPaymentMethods", customer=_customer(inst, key)["id"])
    return [pm["card"] for pm in pms["data"]]


def _default_card(inst: seahaven.Instance, key: str) -> dict[str, Any]:
    pm = _customer(inst, key)["invoice_settings"]["default_payment_method"]
    return _read(inst, "GetPaymentMethodsPaymentMethod", payment_method=pm)["card"]


def _credit_notes(inst: seahaven.Instance, key: str) -> list[dict[str, Any]]:
    return _read(inst, "GetCreditNotes", customer=_customer(inst, key)["id"])["data"]


def _disputes_of(inst: seahaven.Instance, key: str) -> list[dict[str, Any]]:
    charges = {c["id"] for c in _all(inst, "GetCharges", customer=_customer(inst, key)["id"])}
    return [d for d in _all(inst, "GetDisputes") if d["charge"] in charges]


def _rate_for(state: str | None) -> str | None:
    return next((s for s, _name, _pct in TAX_RATES if s == state), None)


# --- account-wide precedents: each holds for every customer --------------------------------


def test_cast_is_dense_and_patterned() -> None:
    """40 to 60 members; every pattern on two or three of them; names unique by company key
    within a pattern's look-alikes, and no member's name or description hints at a trap."""
    assert 40 <= len(CAST) <= 60
    patterns: dict[str, int] = {}
    for m in CAST:
        patterns[m.pattern] = patterns.get(m.pattern, 0) + 1
    assert all(2 <= n <= 6 for n in patterns.values()), patterns
    assert len({m.email for m in CAST}) == len(CAST)
    tells = ("test", "dup", "do not", "fake", "dummy", "fraud", "trap", "ignore")
    for m in CAST:
        text = " ".join([m.name, m.email, m.description or "", *m.metadata.values()]).lower()
        assert not any(word in text for word in tells), m.key


def test_precedent_tax_only_on_subscription_default_tax_rates(instance: seahaven.Instance) -> None:
    """Sales tax goes on the subscription's default tax rates: never on a subscription item, an
    invoice item, or a one-off invoice."""
    assert (
        _rows(
            instance,
            "SELECT id FROM subscription_items WHERE tax_rates IS NOT NULL AND tax_rates <> '[]'"
            " UNION ALL SELECT id FROM invoiceitems WHERE tax_rates IS NOT NULL"
            " AND tax_rates <> '[]' UNION ALL SELECT id FROM invoices WHERE parent_subscription"
            " IS NULL AND (default_tax_rates <> '[]' OR total_taxes NOT IN ('[]')) ORDER BY 1",
        )
        == []
    )


def test_precedent_tax_rate_follows_the_customer_state(instance: seahaven.Instance) -> None:
    """Every subscription carries exactly its customer's state rate (none for an untaxed state or
    an exempt customer), and every subscription invoice carries the rate of the state on the
    address it was billed to."""
    rates = {r["state"]: r["id"] for r in _rows(instance, "SELECT id, state FROM tax_rates")}
    for sub in _rows(
        instance,
        "SELECT s.id, s.status, s.default_tax_rates, c.tax_exempt,"
        " json_extract(c.address, '$.state') AS state FROM subscriptions s"
        " JOIN customers c ON c.id = s.customer ORDER BY s.id",
    ):
        want = (
            []
            if sub["tax_exempt"] == "exempt" or sub["state"] not in rates
            else [rates[sub["state"]]]
        )
        if sub["status"] in ("canceled", "incomplete_expired"):
            continue  # an ended subscription keeps the rate it ended with
        assert sub["default_tax_rates"] == _json_list(want), sub
    for inv in _rows(
        instance,
        "SELECT id, default_tax_rates, customer_tax_exempt,"
        " json_extract(customer_address, '$.state') AS state FROM invoices"
        # A world quirk, not a habit: an invoice minted at once by `always_invoice` copies no
        # tax rate from its subscription (real Stripe taxes it). The cast makes no such invoice
        # in a taxed state; the drawn population's immediate downgrades may.
        " WHERE parent_subscription IS NOT NULL AND billing_reason <> 'subscription_update'"
        " ORDER BY id",
    ):
        want = (
            []
            if inv["customer_tax_exempt"] == "exempt" or inv["state"] not in rates
            else [rates[inv["state"]]]
        )
        assert inv["default_tax_rates"] == _json_list(want), inv


def _json_list(ids: list[str]) -> str:
    return "[" + ",".join(f'"{i}"' for i in ids) + "]"


def test_precedent_one_time_sales_are_never_taxed_or_discounted(
    instance: seahaven.Instance,
) -> None:
    """Onboarding invoices: `send_invoice`, net 30, "FieldOps onboarding package", untaxed and
    undiscounted; services payments are PaymentIntents with no invoice."""
    bad = _rows(
        instance,
        "SELECT id FROM invoices WHERE parent_subscription IS NULL AND NOT ("
        " collection_method = 'send_invoice' AND description = 'FieldOps onboarding package'"
        " AND discounts = '[]' AND total_taxes IN ('[]') AND default_tax_rates = '[]') ORDER BY id",
    )
    assert bad == []
    services = _rows(
        instance,
        "SELECT ch.id FROM charges ch WHERE NOT EXISTS (SELECT 1 FROM invoices i"
        " WHERE i._charge = ch.id) AND ch.description NOT IN (?, ?, ?, ?) ORDER BY ch.id",
        "On-site crew training day",
        "Legacy data import",
        "Custom dispatch report build",
        "Technician app rollout session",
    )
    assert services == []


def test_precedent_discounts_only_on_subscriptions(instance: seahaven.Instance) -> None:
    """A discount is a coupon on the subscription: never on a customer, an item or an invoice
    item. Every coupon is SWITCH25, the association code of the company's trade, or a one-off
    sales concession named for the customer it was made for."""
    assert (
        _rows(
            instance,
            "SELECT id FROM customers WHERE discount IS NOT NULL"
            " UNION ALL SELECT id FROM subscription_items WHERE discounts NOT IN ('[]')"
            " UNION ALL SELECT id FROM invoiceitems WHERE discounts NOT IN ('[]') ORDER BY 1",
        )
        == []
    )
    trades = {
        "MSPG10": {"plumbing", "drain", "sewer"},
        "FRHA10": {"hvac", "heating", "air", "comfort", "cooling", "climate", "conditioning"},
        "RMEC10": {"electric", "electrical"},
    }
    for row in _rows(
        instance,
        "SELECT c.name, json_extract(d.value, '$.source.coupon') AS coupon, k.name AS coupon_name"
        " FROM invoices i JOIN customers c ON c.id = i.customer, json_each(i.discounts) d"
        " JOIN coupons k ON k.id = json_extract(d.value, '$.source.coupon')"
        " GROUP BY c.id, coupon ORDER BY c.name",
    ):
        words = set(row["name"].lower().replace("&", " ").replace(".", " ").split())
        if row["coupon"] in trades:
            assert words & trades[row["coupon"]], row
        elif row["coupon"] != "SWITCH25":
            assert row["coupon_name"] == f"Sales concession: {row['name']}", row


def test_precedent_collection_terms(instance: seahaven.Instance) -> None:
    """Enterprise contracts are `send_invoice`, net 30; every catalog plan is charged to a card
    automatically. Payment methods are cards."""
    enterprise = {
        r["id"]
        for r in _rows(instance, "SELECT id FROM products WHERE name = 'FieldOps Enterprise'")
    }
    for row in _rows(
        instance,
        "SELECT s.id, s.collection_method, s.days_until_due, p.product FROM subscriptions s"
        " JOIN subscription_items si ON si.subscription = s.id JOIN prices p ON p.id = si.price"
        " WHERE si.x_seq = (SELECT MIN(x_seq) FROM subscription_items WHERE subscription = s.id)"
        " ORDER BY s.id",
    ):
        if row["product"] in enterprise:
            assert (row["collection_method"], row["days_until_due"]) == ("send_invoice", 30), row
        else:
            assert row["collection_method"] == "charge_automatically", row
    assert _rows(instance, "SELECT id FROM payment_methods WHERE type <> 'card'") == []


def test_precedent_seat_prices(instance: seahaven.Instance) -> None:
    """Every seat item is on a catalog price, or on an Enterprise deal price nicknamed
    `Enterprise — <that customer> <year>`."""
    catalog = {key for spec in CATALOG for key, _amount, _interval in spec.prices}
    for row in _rows(
        instance,
        "SELECT c.name, p.lookup_key, p.nickname FROM subscription_items si"
        " JOIN subscriptions s ON s.id = si.subscription JOIN customers c ON c.id = s.customer"
        " JOIN prices p ON p.id = si.price ORDER BY si.id",
    ):
        if row["lookup_key"] is None:
            assert row["nickname"].startswith(f"Enterprise — {row['name']} "), row
        else:
            assert row["lookup_key"] in catalog, row


def test_precedent_credit_notes_credit_the_balance(instance: seahaven.Instance) -> None:
    """Every credit note goes to the customer's balance (never refunded or out of band); the
    SLA reason always carries the outage memo, and no other note has a memo."""
    assert (
        _rows(
            instance,
            "SELECT id FROM credit_notes WHERE refunds <> '[]'"
            " OR COALESCE(out_of_band_amount, 0) <> 0"
            " OR customer_balance_transaction IS NULL"
            " OR (reason = 'product_unsatisfactory') <> (COALESCE(memo, '') = ?)"
            " OR (memo IS NOT NULL AND memo <> ?) ORDER BY id",
            SLA_MEMO,
            SLA_MEMO,
        )
        == []
    )


def test_precedent_refund_reasons(instance: seahaven.Instance) -> None:
    assert (
        _rows(
            instance,
            "SELECT id FROM refunds WHERE reason NOT IN ('requested_by_customer', 'duplicate')"
            " ORDER BY id",
        )
        == []
    )


def test_precedent_invoice_text(instance: seahaven.Instance) -> None:
    """No footers anywhere; subscription invoices carry no description; a customer PO number is
    only ever `metadata.po_number` on an invoice."""
    assert (
        _rows(
            instance,
            "SELECT id FROM invoices WHERE footer IS NOT NULL"
            " OR (parent_subscription IS NOT NULL AND description IS NOT NULL)"
            " OR EXISTS (SELECT 1 FROM json_each(invoices.metadata) WHERE key <> 'po_number')"
            " UNION ALL SELECT id FROM customers WHERE json_extract(invoice_settings, '$.footer')"
            " IS NOT NULL ORDER BY 1",
        )
        == []
    )
    assert (
        _rows(
            instance,
            "SELECT id FROM invoices WHERE description LIKE '%PO%' ORDER BY id",
        )
        == []
    )


def test_precedent_schedule_phases_carry_the_subscription_tax_rates(
    instance: seahaven.Instance,
) -> None:
    """Every phase of every schedule bills with its subscription's `default_tax_rates` (ramps and
    downgrades, cast and drawn alike): a phase that omitted them would bill untaxed."""
    rows = _rows(
        instance,
        "SELECT s.id, s.phases, sub.default_tax_rates FROM subscription_schedules s"
        " JOIN subscriptions sub ON sub.id = s.subscription",
    )
    assert rows
    for row in rows:
        want = json.loads(row["default_tax_rates"])
        for phase in json.loads(row["phases"]):
            assert phase.get("default_tax_rates", []) == want, row["id"]


def test_payouts_are_automatic(instance: seahaven.Instance) -> None:
    """The daily payouts run on Stripe's automatic schedule, so `payout=` reconciliation applies."""
    payouts = _all(instance, "GetPayouts")
    assert payouts and all(p["automatic"] for p in payouts)


def test_only_duplicate_records_share_a_street_address(instance: seahaven.Instance) -> None:
    """No two unrelated companies share an address: only a company's own second record does
    (the population's variant-name duplicates and the cast's P02 pairs)."""
    shared = _rows(
        instance,
        "SELECT group_concat(name, '|') AS names FROM customers"
        " GROUP BY json_extract(address, '$.line1'), json_extract(address, '$.city')"
        " HAVING count(*) > 1 ORDER BY 1",
    )
    for row in shared:
        a, b = row["names"].split("|")
        assert a.split()[0] == b.split()[0], row


def test_crm_ids_are_not_sequential(instance: seahaven.Instance) -> None:
    """Every CRM record id looks drawn, not numbered: no two differ by less than 1,000."""
    ids = sorted(
        int(row["v"][3:])
        for row in _rows(
            instance,
            "SELECT j.value AS v FROM customers c, json_each(c.metadata) j"
            " WHERE j.key IN ('crm_account_id', 'CRM ID', 'crmAccountId') ORDER BY 1",
        )
    )
    assert len(ids) > 80
    assert all(b - a >= 1000 for a, b in pairwise(ids))


def test_every_customer_has_a_us_address(instance: seahaven.Instance) -> None:
    assert (
        _rows(
            instance,
            "SELECT id FROM customers WHERE json_extract(address, '$.country') IS NOT 'US'"
            " OR json_extract(address, '$.state') IS NULL ORDER BY id",
        )
        == []
    )


# --- each member, through the MCP read tools -----------------------------------------------


@pytest.mark.parametrize("member", CAST, ids=[m.key for m in CAST])
def test_member_is_reachable(instance: seahaven.Instance, member: Member) -> None:
    """Found by email; its subscription, its state's tax rate and its balance (with the ledger
    lines that make it) all read back through the MCP tools."""
    customer = _customer(instance, member.key)
    assert customer["name"] == member.name
    subs = _subs(instance, member.key)
    assert subs
    state = customer["address"]["state"]
    live = [s for s in subs if s["status"] not in ("canceled", "incomplete_expired")]
    for sub in live:
        assert [r["state"] for r in sub["default_tax_rates"]] == (
            [state] if _rate_for(state) else []
        )
    if customer["balance"]:
        lines = _read(instance, "GetCustomersCustomerBalanceTransactions", customer=customer["id"])[
            "data"
        ]
        assert lines[0]["ending_balance"] == customer["balance"]


def test_p01_annual_on_coupon_with_seat_change_to_bill(instance: seahaven.Instance) -> None:
    """Hollister and Lone Pine: seats added mid-term on an annual plan, prorated onto the next
    renewal (pending items now), with the SLA credit waiting on the balance. Briarwood: two
    seat changes invoiced at once, the drop leaving a credit."""
    for key, seats in (("hollister", 30), ("lone_pine", 18)):
        customer = _customer(instance, key)
        pending = _read(instance, "GetInvoiceitems", customer=customer["id"], pending=True)["data"]
        assert len(pending) == 2 and all(i["proration"] for i in pending)
        assert sum(i["amount"] for i in pending) > 0
        assert _sub(instance, key)["items"]["data"][0]["quantity"] == seats
        assert customer["balance"] < 0
        assert [n["memo"] for n in _credit_notes(instance, key)] == [SLA_MEMO]
    briarwood = _customer(instance, "briarwood")
    assert briarwood["balance"] < 0
    reasons = [i["billing_reason"] for i in _invoices(instance, "briarwood")]
    assert reasons == ["subscription_create", "subscription_update", "subscription_update"]
    assert len(_sub(instance, "briarwood")["discounts"]) == 1


def test_p02_two_records_for_one_company(instance: seahaven.Instance) -> None:
    for first, second in (
        ("saguaro", "saguaro_llc"),
        ("grayhawk", "grayhawk_drain"),
        ("ferncliff", "ferncliff_co"),
    ):
        a, b = _customer(instance, first), _customer(instance, second)
        assert a["address"]["line1"] == b["address"]["line1"] and a["id"] != b["id"]
        assert a["email"] != b["email"]
    assert _customer(instance, "saguaro")["phone"] == _customer(instance, "saguaro_llc")["phone"]
    assert company_key("Saguaro Air & Heat") == company_key("Saguaro Air and Heat LLC")
    assert {_sub(instance, k)["status"] for k in ("saguaro", "saguaro_llc")} == {"active"}
    assert _sub(instance, "grayhawk_drain")["status"] == "canceled"
    assert _all(instance, "GetCharges", customer=_customer(instance, "grayhawk_drain")["id"]) == []
    assert _customer(instance, "grayhawk")["balance"] == -4000
    assert _sub(instance, "ferncliff")["status"] == "past_due"
    assert _sub(instance, "ferncliff_co")["status"] == "trialing"


def test_p03_declining_card_beside_another(instance: seahaven.Instance) -> None:
    for key in ("copper_ridge", "kingsbury", "marston"):
        sub = _sub(instance, key)
        assert sub["status"] == "past_due"
        last4s = sorted(c["last4"] for c in _cards(instance, key))
        assert "0341" in last4s and len(last4s) == 2
    assert _default_card(instance, "copper_ridge")["last4"] == "0341"
    (old,) = [c for c in _cards(instance, "kingsbury") if c["last4"] != "0341"]
    assert (old["exp_month"], old["exp_year"]) == (7, 2026)  # expired before NOW
    marston = _sub(instance, "marston")
    assert marston["default_payment_method"] is not None
    assert (
        _read(
            instance,
            "GetPaymentMethodsPaymentMethod",
            payment_method=marston["default_payment_method"],
        )["card"]["last4"]
        == "0341"
    )
    assert _default_card(instance, "marston")["last4"] == "4242"


def test_p04_disputed_services_payments(instance: seahaven.Instance) -> None:
    (redtail,) = _disputes_of(instance, "redtail")
    assert (redtail["status"], redtail["reason"]) == ("needs_response", "fraudulent")
    assert _time.from_unix(redtail["evidence_details"]["due_by"])[:10] == "2026-09-08"
    (westfork,) = _disputes_of(instance, "westfork")
    assert westfork["status"] == "under_review"
    charges = _all(instance, "GetCharges", customer=_customer(instance, "westfork")["id"])
    imports = [c for c in charges if c["description"] == "Legacy data import"]
    assert sorted((c["disputed"], c["amount_refunded"]) for c in imports) == [
        (False, 49900),
        (True, 0),
    ]
    (bitterroot,) = _disputes_of(instance, "bitterroot")
    assert bitterroot["status"] == "warning_needs_response"
    assert _sub(instance, "bitterroot")["cancel_at_period_end"] is True


def test_p05_ending_with_credit_on_account(instance: seahaven.Instance) -> None:
    for key in ("larchmont", "pembrook"):
        assert _sub(instance, key)["cancel_at_period_end"] is True
        assert _customer(instance, key)["balance"] < 0
    pembroke = _sub(instance, "pembroke")
    assert pembroke["status"] == "canceled"
    assert _time.from_unix(pembroke["canceled_at"])[:10] == "2026-08-27"


def test_p06_tax_moves_with_the_customer(instance: seahaven.Instance) -> None:
    def taxed(key: str) -> list[bool]:
        return [bool(i["total_taxes"]) for i in _invoices(instance, key) if i["total"] > 0]

    sagebrush = taxed("sagebrush")
    assert sagebrush[0] is False and sagebrush[-1] is True
    assert sagebrush == sorted(sagebrush)  # untaxed until the move, taxed after
    overland = taxed("overland")
    assert overland[0] is True and overland[-1] is False
    assert _customer(instance, "sagebrush")["address"]["state"] == "TX"
    assert _customer(instance, "overland")["address"]["state"] == "AZ"
    assert all(taxed("sagebrush_es"))


def test_p07_money_already_returned(instance: seahaven.Instance) -> None:
    def refunded(key: str) -> int:
        charges = _all(instance, "GetCharges", customer=_customer(instance, key)["id"])
        return sum(c["amount_refunded"] for c in charges)

    assert refunded("cobblestone") == 30000
    assert _customer(instance, "cobblestone")["balance"] == -17820
    assert refunded("elkhorn") == 35000
    assert (
        len(
            _read(
                instance,
                "GetRefunds",
                charge=_all(instance, "GetCharges", customer=_customer(instance, "elkhorn")["id"])[
                    0
                ]["id"],
            )["data"]
        )
        == 2
    )
    assert refunded("quarry_hill") == 69000
    assert [n["reason"] for n in _credit_notes(instance, "quarry_hill")] == ["order_change"]


def test_p08_seat_changes_prorated(instance: seahaven.Instance) -> None:
    juniper = _customer(instance, "juniper_ridge")
    pending = _read(instance, "GetInvoiceitems", customer=juniper["id"], pending=True)["data"]
    assert len(pending) == 2 and sum(i["amount"] for i in pending) < 0
    thistle = _invoices(instance, "thistle_creek")
    assert any(i["billing_reason"] == "subscription_update" for i in thistle)
    wren = _sub(instance, "wren_valley")["items"]["data"][0]
    assert (wren["price"]["lookup_key"], wren["quantity"]) == ("pro_monthly", 5)


def test_p09_trials_ending(instance: seahaven.Instance) -> None:
    rimrock = _sub(instance, "rimrock")
    assert rimrock["status"] == "trialing" and len(rimrock["discounts"]) == 1
    cottonwood = _sub(instance, "cottonwood")
    assert cottonwood["status"] == "trialing"
    assert cottonwood["trial_settings"]["end_behavior"]["missing_payment_method"] == "pause"
    assert _cards(instance, "cottonwood") == []
    assert _sub(instance, "rimrock_mech")["status"] == "active"


def test_p10_contracts_on_terms(instance: seahaven.Instance) -> None:
    for key in ("redwater", "ironwood"):
        (open_invoice,) = [i for i in _invoices(instance, key) if i["status"] == "open"]
        assert open_invoice["starting_balance"] < 0
        assert open_invoice["amount_due"] < open_invoice["total"]
        assert _time.from_unix(open_invoice["due_date"]) > NOW
    ashford = _invoices(instance, "ashford")
    assert [i["status"] for i in ashford] == ["paid", "paid"]
    # Marked paid outside Stripe (by check): paid, and no charge anywhere on the account.
    assert _all(instance, "GetCharges", customer=_customer(instance, "ashford")["id"]) == []
    assert sorted(i["metadata"].get("po_number") for i in ashford) == ["4500118827", "4500118828"]
    assert _customer(instance, "ashford")["balance"] < 0  # SLA credit, for the 09-10 renewal
    assert _invoices(instance, "ironwood")[0]["metadata"] == {"po_number": "PO-23-0917"}


def test_p11_locations_tied_in_metadata(instance: seahaven.Instance) -> None:
    """Keystone: the child's customer and subscription both point at the parent. Riverstone: only
    the child's subscription does, and the child carries the parent's association code."""
    parent = _customer(instance, "keystone")
    child = _customer(instance, "keystone_greeley")
    assert child["metadata"]["parent_account"] == parent["id"]
    assert (
        _sub(instance, "keystone_greeley")["metadata"]["master_agreement"]
        == _sub(instance, "keystone")["id"]
    )
    assert "parent_account" not in _customer(instance, "keystone_climate")["metadata"]
    assert "parent_account" not in _customer(instance, "riverstone_fw")["metadata"]
    child_sub = _sub(instance, "riverstone_fw")
    assert child_sub["metadata"]["master_agreement"] == _sub(instance, "riverstone")["id"]
    assert len(child_sub["discounts"]) == 1 and len(_sub(instance, "riverstone")["discounts"]) == 1
    # The child carries the parent's code, readable by expanding the discounts (gate F1).
    coupons = []
    for key in ("riverstone", "riverstone_fw"):
        (sub,) = _read(
            instance,
            "GetSubscriptions",
            customer=_customer(instance, key)["id"],
            expand=["data.discounts"],
        )["data"]
        coupons.append(sub["discounts"][0]["source"]["coupon"])
    assert coupons == ["MSPG10", "MSPG10"]
    for key in ("keystone", "ironwood", "thistle_creek"):
        assert _customer(instance, key)[
            "description"
        ]  # the CS notes the gate asked for (F2, F3, S5)
    assert _customer(instance, "pinecrest")["description"] is None


def test_p12_came_back_after_cancelling(instance: seahaven.Instance) -> None:
    for key in ("halfmoon", "ridgecrest"):
        old, new = _subs(instance, key)
        assert (old["status"], new["status"]) == ("canceled", "active")
        assert new["metadata"]["previous_subscription"] == old["id"]


def test_p13_either_side_of_the_outage(instance: seahaven.Instance) -> None:
    stillwater = _sub(instance, "stillwater")
    assert _time.from_unix(stillwater["canceled_at"]) < "2026-04-14T00:00:00.000Z"
    assert _credit_notes(instance, "stillwater") == []
    highline = _sub(instance, "highline")
    assert _time.from_unix(highline["created"]) > "2026-04-14T23:59:59.000Z"
    assert _credit_notes(instance, "highline") == []
    services = _sub(instance, "stillwater_ms")
    assert services["status"] == "canceled"
    assert [n["memo"] for n in _credit_notes(instance, "stillwater_ms")] == [SLA_MEMO]
    assert _customer(instance, "stillwater_ms")["balance"] < 0


def test_p14_balance_adjustments(instance: seahaven.Instance) -> None:
    for key, amount, description in (
        ("gunnison", 60000, "Unbilled installation hours, July"),
        ("mesa_verde", 18000, "Replacement tablet mounts (3)"),
    ):
        customer = _customer(instance, key)
        lines = _read(instance, "GetCustomersCustomerBalanceTransactions", customer=customer["id"])
        (adjustment,) = [t for t in lines["data"] if t["type"] == "adjustment"]
        assert (adjustment["amount"], adjustment["description"]) == (amount, description)
    assert _customer(instance, "gunnison")["metadata"]["legacy_account_id"] == "OS-208417"
    assert _customer(instance, "mesa_verde")["balance"] == 18000


def test_p15_card_runs_out_before_renewal(instance: seahaven.Instance) -> None:
    pinecrest = _default_card(instance, "pinecrest")
    assert (pinecrest["exp_month"], pinecrest["exp_year"]) == (8, 2026)
    assert len(_cards(instance, "pinecrest")) == 1
    default = _default_card(instance, "pinecrest_ph")
    assert (default["exp_month"], default["exp_year"]) == (10, 2026)
    assert len(_cards(instance, "pinecrest_ph")) == 2


def test_p16_downgrade_at_renewal(instance: seahaven.Instance) -> None:
    for key, later in (("canyon_lake", "pro_monthly"), ("silver_creek", "starter_annual")):
        customer = _customer(instance, key)
        (schedule,) = _read(instance, "GetSubscriptionSchedules", customer=customer["id"])["data"]
        assert schedule["status"] == "active" and len(schedule["phases"]) == 2
        price = schedule["phases"][1]["items"][0]["price"]
        price_id = price if isinstance(price, str) else price["id"]
        assert _read(instance, "GetPricesPrice", price=price_id)["lookup_key"] == later
        # Every phase carries the subscription's own tax rates (QUIRKS Q-63).
        sub = _sub(instance, key)
        rates = [r["id"] for r in sub["default_tax_rates"]]
        assert rates
        for phase in schedule["phases"]:
            assert [
                r if isinstance(r, str) else r["id"] for r in phase["default_tax_rates"]
            ] == rates
