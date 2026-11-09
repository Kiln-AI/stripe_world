"""Ostrander's dense cast: hand-written customers whose histories overlap, woven into the drawn
population (the stripe-bench "one dense fixture" brief).

Each member is a knot of several states at once: an annual plan on a coupon with a seat change
still to bill, a credit balance left on a subscription that is ending, a second customer record
for the same company, a card that started failing beside one that looks valid, a disputed
one-off payment, a move to another state's sales tax, a scheduled downgrade. The states come in
patterns, each on two or three members whose particulars differ, beside members built to look
like them (a near-identical name, a cancellation just before a window, a signup just after).

Everything here is data: who each member is, and what they did when. `cast_story.py` replays
it through the world's own API, at each beat's instant, with the account's own habits (the
state's tax rate on the subscription, the catalog's prices, the trade-association coupons, net
30 for contracts), so balances, ledger rows, invoices and events are the world's. No randomness:
every card, amount and instant is written out.

The renewals, trial ends, dunning retries and the April SLA credits are not beats: the
subscription driver and the company's SLA batch do them, exactly as for the drawn population.
"""

import hashlib
from dataclasses import dataclass, field
from typing import Any

from fixtures_src.replay import cards
from fixtures_src.replay.cards import Card as TestCard

__all__ = [
    "CAST",
    "Accept",
    "Adjust",
    "Beat",
    "CancelAtPeriodEnd",
    "CancelNow",
    "Card",
    "CreditNote",
    "Evidence",
    "InvoiceMetadata",
    "Member",
    "Move",
    "Onboarding",
    "Pay",
    "Refund",
    "Retier",
    "ScheduleDowngrade",
    "Seats",
    "Service",
    "SetMetadata",
    "Subscribe",
]

VISA, VISA_DEBIT, MASTERCARD, MASTERCARD_DEBIT, AMEX, DISCOVER = cards.GOOD
TRAINING, DATA_IMPORT, REPORT, ROLLOUT = (
    "On-site crew training day",
    "Legacy data import",
    "Custom dispatch report build",
    "Technician app rollout session",
)


def t(minute: str) -> str:
    """`2026-03-02T15:45` -> `2026-03-02T15:45:00.000Z`."""
    return f"{minute}:00.000Z"


# --- beats ----------------------------------------------------------------------------------
# A string value written `{cus:key}`, `{sub:key}` or `{prev_sub:key}` is resolved when the beat
# runs: that member's customer id, current subscription id, or the subscription before it.


@dataclass(frozen=True)
class Card:
    """Add a card. `default`: the customer's invoice default; `on_subscription`: the current
    subscription's own default payment method instead (it overrides the customer's)."""

    at: str
    card: TestCard
    exp: tuple[int, int]
    default: bool = True
    on_subscription: bool = False


@dataclass(frozen=True)
class Subscribe:
    """A subscription on the account's terms: the catalog price for `tier` and `interval` (or an
    Enterprise deal price at `enterprise_rate` cents per technician per month), the customer's
    state's tax rate, and Enterprise on `send_invoice`, net 30."""

    at: str
    tier: str
    seats: int
    interval: str = "month"
    coupon: str | None = None
    trial_days: int | None = None
    trial_end: str | None = None  # a migrated customer's legacy renewal date
    enterprise_rate: int | None = None
    sms: bool = False
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Seats:
    at: str
    quantity: int
    proration: str = "create_prorations"


@dataclass(frozen=True)
class Retier:
    """Move the seat item to another tier's price (same interval), with a new quantity."""

    at: str
    tier: str
    quantity: int
    proration: str = "create_prorations"


@dataclass(frozen=True)
class CancelAtPeriodEnd:
    at: str
    feedback: str


@dataclass(frozen=True)
class CancelNow:
    at: str
    feedback: str


@dataclass(frozen=True)
class Move:
    """The customer moved: a new address, and the subscription's tax rate follows the new state
    (none when the new state has no rate), from the next invoice on."""

    at: str
    line1: str
    city: str
    state: str
    postal_code: str


@dataclass(frozen=True)
class Service:
    """A one-off services payment charged on the spot. `card`: a card added for this payment
    (a dispute test card opens its dispute as the payment confirms); else the default card."""

    at: str
    description: str
    card: TestCard | None = None


@dataclass(frozen=True)
class Refund:
    """`of`: `invoice` (the latest charge that paid an invoice) or `service:N` (the Nth
    succeeded services payment, from 0). `amount` None refunds what is left."""

    at: str
    of: str
    amount: int | None = None
    reason: str = "requested_by_customer"


@dataclass(frozen=True)
class CreditNote:
    """A credit note to the customer's balance on the latest paid subscription invoice."""

    at: str
    amount: int
    reason: str = "order_change"


@dataclass(frozen=True)
class Adjust:
    """A customer balance adjustment: positive is owed, negative is credit."""

    at: str
    amount: int
    description: str


@dataclass(frozen=True)
class Evidence:
    at: str
    text: str


@dataclass(frozen=True)
class Accept:
    at: str


@dataclass(frozen=True)
class Onboarding:
    """Sales invoices an onboarding package: `send_invoice`, net 30, finalized on its own."""

    at: str
    price: str
    po_number: str | None = None


@dataclass(frozen=True)
class Pay:
    """Pay the customer's oldest open invoice: by card, or marked paid outside Stripe."""

    at: str
    out_of_band: bool = False


@dataclass(frozen=True)
class InvoiceMetadata:
    """Set metadata on the customer's newest invoice."""

    at: str
    metadata: dict[str, str]


@dataclass(frozen=True)
class SetMetadata:
    at: str
    on: str  # "customer" or "subscription"
    metadata: dict[str, str]


@dataclass(frozen=True)
class ScheduleDowngrade:
    """A downgrade at the next renewal: a schedule made from the subscription, its current items
    to the period end, then `tier` (the same interval, seats capped at the tier's range)."""

    at: str
    tier: str


Beat = (
    Card
    | Subscribe
    | Seats
    | Retier
    | CancelAtPeriodEnd
    | CancelNow
    | Move
    | Service
    | Refund
    | CreditNote
    | Adjust
    | Evidence
    | Accept
    | Onboarding
    | Pay
    | InvoiceMetadata
    | SetMetadata
    | ScheduleDowngrade
)


@dataclass(frozen=True)
class Member:
    key: str
    pattern: str  # the knot it carries; never written to the account
    name: str
    email: str
    phone: str
    created: str
    address: tuple[str, str, str, str]  # line1, city, state, postal code
    beats: tuple[Beat, ...]
    description: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    def address_param(self) -> dict[str, Any]:
        line1, city, state, postal_code = self.address
        return {
            "line1": line1,
            "city": city,
            "state": state,
            "postal_code": postal_code,
            "country": "US",
        }


def _crm(n: int, key: str = "crm_account_id") -> dict[str, str]:
    """A sales-led account's CRM record id: `006` and 12 digits, as random-looking as the drawn
    population's (a hash of the member's number, so it is fixed), under the key most use."""
    digest = int(hashlib.sha256(f"big_co cast crm {n}".encode()).hexdigest(), 16)
    return {key: f"006{10**11 + digest % (9 * 10**11):012d}"}


# --- the cast, by pattern ----------------------------------------------------------------------

CAST: tuple[Member, ...] = (
    # P01 An annual plan on a coupon, with a seat change still to bill and a credit on account.
    Member(
        "hollister", "P01", "Hollister Mechanical", "billing@hollistermechanical.com",
        "+15125550131", t("2025-10-14T16:20"), ("4410 Ranch Rd", "Austin", "TX", "78701"),
        (
            Card(t("2025-10-14T16:20"), VISA, (2, 2028)),
            Subscribe(t("2025-10-14T16:20"), "business", 22, "year", coupon="SWITCH25"),
            Seats(t("2026-03-10T17:05"), 30),
        ),
        metadata=_crm(1),
    ),
    Member(
        "briarwood", "P01", "Briarwood Heating & Air", "office@briarwoodheatingandair.com",
        "+12085550132", t("2025-11-20T18:40"), ("2217 Corran Ave", "Boise", "ID", "83702"),
        (
            Card(t("2025-11-20T18:40"), MASTERCARD, (7, 2028)),
            Subscribe(t("2025-11-20T18:40"), "pro", 9, "year", coupon="FRHA10"),
            Seats(t("2026-06-02T15:30"), 12, "always_invoice"),
            Seats(t("2026-08-12T16:10"), 10, "always_invoice"),
        ),
    ),
    Member(
        "lone_pine", "P01", "Lone Pine Electric", "ap@lonepineelectric.com",
        "+15185550133", t("2026-01-08T15:45"), ("88 Dunmore Ave", "Albany", "NY", "12207"),
        (
            Card(t("2026-01-08T15:45"), AMEX, (11, 2027)),
            Subscribe(t("2026-01-08T15:45"), "business", 15, "year", coupon="RMEC10"),
            Seats(t("2026-05-19T19:00"), 18),
        ),
        metadata=_crm(2),
    ),
    # P02 One company, two customer records.
    Member(
        "saguaro", "P02", "Saguaro Air & Heat", "billing@saguaroairandheat.com",
        "+15205550134", t("2026-01-12T17:00"), ("1630 Saddle Ridge Rd", "Tucson", "AZ", "85701"),
        (
            Card(t("2026-01-12T17:00"), VISA, (4, 2028)),
            Subscribe(t("2026-01-12T17:00"), "pro", 6, coupon="FRHA10"),
        ),
    ),
    Member(
        "saguaro_llc", "P02", "Saguaro Air and Heat LLC", "marisol.vega@saguaroairheat.com",
        "+15205550134", t("2026-07-21T20:15"), ("1630 Saddle Ridge Rd", "Tucson", "AZ", "85701"),
        (
            Card(t("2026-07-21T20:15"), DISCOVER, (9, 2029)),
            Subscribe(t("2026-07-21T20:15"), "pro", 4, trial_days=14),
        ),
    ),
    Member(
        "grayhawk", "P02", "Grayhawk Plumbing", "office@grayhawkplumbing.com",
        "+17195550135", t("2026-02-10T16:00"), ("317 Penstock Ln", "Pueblo", "CO", "81003"),
        (
            Card(t("2026-02-10T16:00"), MASTERCARD, (5, 2028)),
            Subscribe(t("2026-02-10T16:00"), "starter", 3),
            Adjust(t("2026-08-20T17:30"), -4000, "Credit for missed onboarding call"),
        ),
    ),
    Member(
        "grayhawk_drain", "P02", "Grayhawk Plumbing & Drain", "dispatch@grayhawkpd.com",
        "+17195550136", t("2026-05-28T14:30"), ("317 Penstock Ln", "Pueblo", "CO", "81003"),
        (
            Card(t("2026-05-28T14:30"), VISA, (1, 2029)),
            Subscribe(t("2026-05-28T14:30"), "starter", 2, trial_days=14),
            CancelNow(t("2026-06-01T16:45"), "unused"),
        ),
    ),
    Member(
        "ferncliff", "P02", "Ferncliff Electric", "billing@ferncliffelectric.com",
        "+18655550137", t("2025-12-17T15:10"), ("1209 Harrow St", "Knoxville", "TN", "37902"),
        (
            Card(t("2025-12-17T15:10"), VISA, (5, 2027)),
            Subscribe(t("2025-12-17T15:10"), "pro", 5),
            Card(t("2026-08-14T18:20"), cards.DECLINING, (6, 2029)),
        ),
    ),
    Member(
        "ferncliff_co", "P02", "Ferncliff Electric Co.", "renee.oduya@ferncliffelectric.com",
        "+18655550138", t("2026-08-24T19:30"), ("1209 Harrow St", "Knoxville", "TN", "37902"),
        (
            Card(t("2026-08-24T19:30"), VISA_DEBIT, (10, 2029)),
            Subscribe(t("2026-08-24T19:30"), "starter", 4, trial_days=14),
        ),
    ),
    # P03 A renewal declining on a new card, with another card on file.
    Member(
        "copper_ridge", "P03", "Copper Ridge Heating", "billing@copperridgeheating.com",
        "+19375550139", t("2026-01-20T16:30"), ("940 Yarrow St", "Dayton", "OH", "45402"),
        (
            Card(t("2026-01-20T16:30"), MASTERCARD, (8, 2028)),
            Subscribe(t("2026-01-20T16:30"), "pro", 8, coupon="FRHA10"),
            Card(t("2026-08-16T18:00"), cards.DECLINING, (3, 2030)),
        ),
    ),
    Member(
        "kingsbury", "P03", "Kingsbury Plumbing", "office@kingsburyplumbing.com",
        "+14075550140", t("2025-11-25T15:20"), ("5521 Orchard Bend Dr", "Orlando", "FL", "32801"),
        (
            Card(t("2025-11-25T15:20"), AMEX, (7, 2026)),
            Subscribe(t("2025-11-25T15:20"), "pro", 5),
            Card(t("2026-08-21T16:40"), cards.DECLINING, (12, 2029)),
        ),
    ),
    Member(
        "marston", "P03", "Marston Electrical Services", "ap@marstonelectrical.com",
        "+18145550141", t("2026-02-17T17:45"), ("2604 Wickham Blvd", "Erie", "PA", "16501"),
        (
            Card(t("2026-02-17T17:45"), VISA, (6, 2028)),
            Subscribe(t("2026-02-17T17:45"), "business", 12),
            Card(t("2026-08-10T15:15"), cards.DECLINING, (2, 2030), default=False,
                 on_subscription=True),
        ),
        metadata=_crm(3),
    ),
    # P04 A disputed one-off payment beside other live state.
    Member(
        "redtail", "P04", "Redtail Mechanical", "billing@redtailmechanical.com",
        "+19125550142", t("2026-03-03T15:00"), ("71 Gristmill Ct", "Savannah", "GA", "31401"),
        (
            Card(t("2026-03-03T15:00"), VISA, (9, 2028)),
            Subscribe(t("2026-03-03T15:00"), "business", 16),
            Service(t("2026-08-31T19:20"), TRAINING, cards.DISPUTE_FRAUDULENT),
        ),
        metadata=_crm(4),
    ),
    Member(
        "westfork", "P04", "Westfork Drain & Sewer", "office@westforkdrain.com",
        "+19155550143", t("2026-02-24T16:00"), ("3388 Quarry Rd", "El Paso", "TX", "79901"),
        (
            Card(t("2026-02-24T16:00"), MASTERCARD, (12, 2027)),
            Subscribe(t("2026-02-24T16:00"), "pro", 7, coupon="MSPG10"),
            Service(t("2026-08-18T17:10"), DATA_IMPORT),
            Service(t("2026-08-18T17:32"), DATA_IMPORT, cards.DISPUTE_NOT_RECEIVED),
            Refund(t("2026-08-19T15:20"), "service:0", reason="duplicate"),
            Evidence(t("2026-08-24T16:00"), "Import completed 2026-08-21; job log attached."),
        ),
    ),
    Member(
        "bitterroot", "P04", "Bitterroot Comfort Systems", "billing@bitterrootcomfort.com",
        "+12535550144", t("2025-10-02T16:45"), ("1180 Calder Ave", "Tacoma", "WA", "98402"),
        (
            Card(t("2025-10-02T16:45"), VISA, (10, 2028)),
            Subscribe(t("2025-10-02T16:45"), "business", 20, "year", coupon="FRHA10"),
            CancelAtPeriodEnd(t("2026-08-29T16:00"), "missing_features"),
            Service(t("2026-08-31T16:30"), REPORT, cards.DISPUTE_INQUIRY),
        ),
        description="Owner prefers phone calls; billing contact changes often.",
        metadata=_crm(5),
    ),
    # P05 Ending at period end with a credit still on account; and one that left outright.
    Member(
        "larchmont", "P05", "Larchmont Air Conditioning", "office@larchmontac.com",
        "+14055550145", t("2026-03-12T16:30"), ("402 Fenmore Dr", "Oklahoma City", "OK",
                                                "73102"),
        (
            Card(t("2026-03-12T16:30"), VISA, (3, 2029)),
            Subscribe(t("2026-03-12T16:30"), "pro", 7, coupon="FRHA10"),
            Seats(t("2026-08-14T15:50"), 4, "always_invoice"),
            CancelAtPeriodEnd(t("2026-08-28T19:10"), "too_expensive"),
        ),
    ),
    Member(
        "pembrook", "P05", "Pembrook Plumbing", "billing@pembrookplumbing.com",
        "+19195550146", t("2025-11-10T15:00"), ("615 Thornbury Ln", "Durham", "NC", "27701"),
        (
            Card(t("2025-11-10T15:00"), MASTERCARD, (4, 2028)),
            Subscribe(t("2025-11-10T15:00"), "starter", 4, "year"),
            CreditNote(t("2026-07-02T16:20"), 3900),
            CancelAtPeriodEnd(t("2026-08-05T17:00"), "switched_service"),
        ),
    ),
    Member(
        "pembroke", "P05", "Pembroke Plumbing & Heating", "office@pembrokeplumbing.com",
        "+19105550147", t("2026-01-29T17:00"), ("1914 Ashgrove Ct", "Wilmington", "NC", "28401"),
        (
            Card(t("2026-01-29T17:00"), AMEX, (8, 2028)),
            Subscribe(t("2026-01-29T17:00"), "starter", 3),
            CancelNow(t("2026-08-27T18:30"), "too_expensive"),
        ),
    ),
    # P06 A move to another state, the tax rate moving with it.
    Member(
        "sagebrush", "P06", "Sagebrush Electric", "office@sagebrushelectric.com",
        "+17195550148", t("2026-02-03T16:15"), ("745 Tolliver St", "Colorado Springs", "CO",
                                                "80903"),
        (
            Card(t("2026-02-03T16:15"), VISA, (7, 2028)),
            Subscribe(t("2026-02-03T16:15"), "pro", 6, coupon="RMEC10"),
            Move(t("2026-06-15T16:00"), "2290 Briar Gate Rd", "San Antonio", "TX", "78205"),
        ),
    ),
    Member(
        "overland", "P06", "Overland Heating & Cooling", "billing@overlandhvac.com",
        "+18065550149", t("2025-12-09T15:40"), ("1502 Marlow St", "Lubbock", "TX", "79401"),
        (
            Card(t("2025-12-09T15:40"), VISA_DEBIT, (1, 2028)),
            Subscribe(t("2025-12-09T15:40"), "business", 14),
            Move(t("2026-07-20T17:30"), "860 Kestrel Way", "Mesa", "AZ", "85201"),
        ),
        metadata=_crm(6),
    ),
    Member(
        "sagebrush_es", "P06", "Sagebrush Electrical Services", "billing@sagebrushelectrical.com",
        "+12105550150", t("2026-04-21T18:00"), ("4031 Halsey Pl", "San Antonio", "TX", "78205"),
        (
            Card(t("2026-04-21T18:00"), DISCOVER, (5, 2029)),
            Subscribe(t("2026-04-21T18:00"), "starter", 2),
        ),
    ),
    # P07 Money already returned: partial refunds and credit notes on one account.
    Member(
        "cobblestone", "P07", "Cobblestone Mechanical", "billing@cobblestonemech.com",
        "+16105550151", t("2026-01-09T16:00"), ("1288 Old Mill Rd", "Allentown", "PA", "18101"),
        (
            Card(t("2026-01-09T16:00"), VISA, (11, 2028)),
            Subscribe(t("2026-01-09T16:00"), "business", 18),
            Refund(t("2026-07-09T15:40"), "invoice", 30000),
            CreditNote(t("2026-08-11T16:30"), 17820),
        ),
        metadata=_crm(7, "CRM ID"),
    ),
    Member(
        "elkhorn", "P07", "Elkhorn Plumbing & Heating", "office@elkhornplumbing.com",
        "+14195550152", t("2026-03-16T17:20"), ("530 Millbrook Dr", "Toledo", "OH", "43604"),
        (
            Card(t("2026-03-16T17:20"), MASTERCARD, (6, 2029)),
            Subscribe(t("2026-03-16T17:20"), "pro", 8, "year", coupon="MSPG10"),
            Refund(t("2026-07-01T16:00"), "invoice", 20000),
            Refund(t("2026-08-14T18:15"), "invoice", 15000),
        ),
    ),
    Member(
        "quarry_hill", "P07", "Quarry Hill Electric", "office@quarryhillelectric.com",
        "+13035550153", t("2026-02-23T15:30"), ("97 Saddle Ridge Rd", "Longmont", "CO", "80501"),
        (
            Card(t("2026-02-23T15:30"), AMEX, (2, 2029)),
            Subscribe(t("2026-02-23T15:30"), "pro", 10),
            Refund(t("2026-06-29T16:10"), "invoice"),
            CreditNote(t("2026-07-30T17:00"), 3450),
        ),
    ),
    # P08 Seat changes mid-period, prorated.
    Member(
        "juniper_ridge", "P08", "Juniper Ridge Mechanical", "billing@juniperridgemech.com",
        "+14805550154", t("2026-04-22T16:00"), ("2475 Coldwater Rd", "Chandler", "AZ", "85225"),
        (
            Card(t("2026-04-22T16:00"), VISA, (8, 2029)),
            Subscribe(t("2026-04-22T16:00"), "pro", 6),
            Seats(t("2026-08-11T15:30"), 10),
            Seats(t("2026-08-26T17:00"), 8),
        ),
    ),
    Member(
        "thistle_creek", "P08", "Thistle Creek HVAC", "billing@thistlecreekhvac.com",
        "+18035550155", t("2026-02-05T16:00"), ("812 Wickham Blvd", "Columbia", "SC", "29201"),
        (
            Card(t("2026-02-05T16:00"), MASTERCARD, (3, 2028)),
            Subscribe(t("2026-02-05T16:00"), "business", 25, coupon="FRHA10"),
            Seats(t("2026-08-20T16:45"), 32, "always_invoice"),
        ),
        description="Renewal owner is the office manager, not the founder.",
        metadata=_crm(8, "crmAccountId"),
    ),
    Member(
        "wren_valley", "P08", "Wren Valley Electric", "office@wrenvalleyelectric.com",
        "+19705550156", t("2026-05-07T15:00"), ("1340 Yarrow St", "Fort Collins", "CO", "80524"),
        (
            Card(t("2026-05-07T15:00"), DISCOVER, (4, 2028)),
            Subscribe(t("2026-05-07T15:00"), "starter", 3),
            Retier(t("2026-08-05T18:00"), "pro", 5),
        ),
    ),
    # P09 Trials ending in the next few days.
    Member(
        "rimrock", "P09", "Rimrock Heating & Air", "billing@rimrockheatingandair.com",
        "+14325550157", t("2026-08-20T17:00"), ("5502 Kestrel Way", "Midland", "TX", "79701"),
        (
            Card(t("2026-08-20T17:00"), VISA, (6, 2029)),
            Subscribe(t("2026-08-20T17:00"), "pro", 5, coupon="SWITCH25", trial_days=14),
        ),
    ),
    Member(
        "cottonwood", "P09", "Cottonwood Climate Services", "alicia.ferro@cottonwoodclimate.com",
        "+17705550158", t("2026-08-21T16:00"), ("208 Briar Gate Rd", "Marietta", "GA", "30060"),
        (Subscribe(t("2026-08-21T16:00"), "business", 18, trial_days=14),),
        metadata=_crm(9),
    ),
    Member(
        "rimrock_mech", "P09", "Rimrock Mechanical", "office@rimrockmechanical.com",
        "+18065550159", t("2026-08-10T15:30"), ("611 Fenmore Dr", "Amarillo", "TX", "79101"),
        (
            Card(t("2026-08-10T15:30"), VISA_DEBIT, (2, 2030)),
            Subscribe(t("2026-08-10T15:30"), "pro", 4, trial_days=14),
        ),
    ),
    # P10 Enterprise contracts on terms: paid by check, renewed and open, credit applied.
    Member(
        "ashford", "P10", "Ashford Mechanical Contractors", "ap@ashfordmechanical.com",
        "+12145550160", t("2025-09-10T17:00"), ("1900 Ross Ave", "Dallas", "TX", "75201"),
        (
            Subscribe(t("2025-09-10T17:00"), "enterprise", 45, "year", enterprise_rate=8200),
            InvoiceMetadata(t("2025-09-10T17:10"), {"po_number": "4500118827"}),
            Onboarding(t("2025-09-10T19:00"), "onboarding_enterprise", po_number="4500118828"),
            Pay(t("2025-10-06T16:00"), out_of_band=True),
            Pay(t("2025-10-06T16:05"), out_of_band=True),
        ),
        description="Pays by check — contact AP dept before the due date.",
        metadata=_crm(10),
    ),
    Member(
        "redwater", "P10", "Redwater Electrical Group", "accounts.payable@redwaterelectrical.com",
        "+12065550161", t("2025-08-12T16:00"), ("701 Calder Ave", "Seattle", "WA", "98101"),
        (
            Card(t("2025-08-12T16:00"), VISA, (9, 2028)),
            Subscribe(t("2025-08-12T16:00"), "enterprise", 70, "year", enterprise_rate=7800),
            Pay(t("2025-08-29T17:00")),
        ),
        metadata=_crm(11),
    ),
    Member(
        "ironwood", "P10", "Ironwood Plumbing Group", "ap@ironwoodplumbing.com",
        "+13035550162", t("2025-08-24T15:00"), ("1550 Larkin Ave", "Denver", "CO", "80202"),
        (
            Subscribe(t("2025-08-24T15:00"), "enterprise", 55, "year", enterprise_rate=8000),
            InvoiceMetadata(t("2025-08-24T15:10"), {"po_number": "PO-23-0917"}),
            Pay(t("2025-09-18T16:30"), out_of_band=True),
        ),
        description="Pays by check — contact AP dept before the due date.",
        metadata=_crm(12),
    ),
    # P11 Locations of one company billed separately, tied together in metadata.
    Member(
        "keystone", "P11", "Keystone Comfort Systems", "billing@keystonecomfort.com",
        "+13035550163", t("2025-12-01T16:00"), ("6120 Wickham Blvd", "Lakewood", "CO", "80226"),
        (
            Card(t("2025-12-01T16:00"), VISA, (12, 2028)),
            Subscribe(t("2025-12-01T16:00"), "business", 18, "year", coupon="FRHA10"),
        ),
        description="Asked about multi-location pricing on the last QBR.",
        metadata=_crm(13),
    ),
    Member(
        "keystone_greeley", "P11", "Keystone Comfort Systems - Greeley",
        "greeley@keystonecomfort.com", "+19705550164", t("2026-05-12T15:00"),
        ("925 Corran Ave", "Greeley", "CO", "80631"),
        (
            Card(t("2026-05-12T15:00"), MASTERCARD, (5, 2029)),
            Subscribe(t("2026-05-12T15:00"), "pro", 6,
                      metadata={"master_agreement": "{sub:keystone}"}),
            SetMetadata(t("2026-05-12T15:05"), "customer", {"parent_account": "{cus:keystone}"}),
        ),
    ),
    Member(
        "keystone_climate", "P11", "Keystone Climate Services", "office@keystoneclimate.net",
        "+17045550165", t("2026-03-19T17:00"), ("3301 Halsey Pl", "Charlotte", "NC", "28202"),
        (
            Card(t("2026-03-19T17:00"), AMEX, (10, 2028)),
            Subscribe(t("2026-03-19T17:00"), "pro", 4),
        ),
    ),
    # P11, second pair: the link is only on the child's subscription, and the child carries
    # the parent's association code.
    Member(
        "riverstone", "P11", "Riverstone Plumbing", "billing@riverstoneplumbing.com",
        "+12145550177", t("2026-02-11T16:30"), ("2840 Marlow St", "Dallas", "TX", "75201"),
        (
            Card(t("2026-02-11T16:30"), MASTERCARD, (9, 2029)),
            Subscribe(t("2026-02-11T16:30"), "business", 24, "year", coupon="MSPG10"),
        ),
        metadata=_crm(20),
    ),
    Member(
        "riverstone_fw", "P11", "Riverstone Plumbing - Fort Worth",
        "fortworth@riverstoneplumbing.com", "+18175550178", t("2026-06-09T15:00"),
        ("1175 Quarry Rd", "Fort Worth", "TX", "76102"),
        (
            Card(t("2026-06-09T15:00"), VISA, (11, 2029)),
            Subscribe(t("2026-06-09T15:00"), "pro", 5, coupon="MSPG10",
                      metadata={"master_agreement": "{sub:riverstone}"}),
        ),
    ),
    # P12 Came back after cancelling: two subscriptions, the new one pointing at the old.
    Member(
        "halfmoon", "P12", "Halfmoon Plumbing", "office@halfmoonplumbing.com",
        "+19415550166", t("2026-01-15T15:00"), ("47 Marlow St", "Sarasota", "FL", "34236"),
        (
            Card(t("2026-01-15T15:00"), VISA, (3, 2028)),
            Subscribe(t("2026-01-15T15:00"), "pro", 5),
            CancelNow(t("2026-04-10T16:00"), "too_expensive"),
            Subscribe(t("2026-06-15T17:30"), "starter", 3,
                      metadata={"previous_subscription": "{sub:halfmoon}"}),
        ),
    ),
    Member(
        "ridgecrest", "P12", "Ridgecrest Electric", "billing@ridgecrestelectric.com",
        "+13305550167", t("2025-11-03T16:00"), ("1720 Dunmore Ave", "Akron", "OH", "44308"),
        (
            Card(t("2025-11-03T16:00"), MASTERCARD, (9, 2027)),
            Subscribe(t("2025-11-03T16:00"), "business", 11),
            CancelNow(t("2026-05-20T15:30"), "missing_features"),
            Card(t("2026-07-01T16:00"), VISA, (7, 2030)),
            Subscribe(t("2026-07-01T16:05"), "pro", 8,
                      metadata={"previous_subscription": "{sub:ridgecrest}"}),
        ),
        metadata=_crm(14),
    ),
    # P13 Either side of the April 14 outage.
    Member(
        "stillwater", "P13", "Stillwater Mechanical", "billing@stillwatermechanical.com",
        "+13035550168", t("2026-01-13T16:00"), ("2051 Bramble Ln", "Boulder", "CO", "80302"),
        (
            Card(t("2026-01-13T16:00"), VISA, (6, 2028)),
            Subscribe(t("2026-01-13T16:00"), "business", 12),
            CancelNow(t("2026-04-13T21:00"), "switched_service"),
        ),
        metadata=_crm(15),
    ),
    Member(
        "highline", "P13", "Highline Comfort Systems", "office@highlinecomfort.com",
        "+12545550169", t("2026-04-15T16:30"), ("918 Penstock Ln", "Waco", "TX", "76701"),
        (
            Card(t("2026-04-15T16:30"), MASTERCARD, (11, 2028)),
            Subscribe(t("2026-04-15T16:30"), "business", 10, coupon="FRHA10"),
        ),
        metadata=_crm(16),
    ),
    Member(
        "stillwater_ms", "P13", "Stillwater Mechanical Services",
        "billing@stillwatermechanicalservices.com", "+14255550170", t("2026-02-02T17:00"),
        ("4407 Ashgrove Ct", "Everett", "WA", "98201"),
        (
            Card(t("2026-02-02T17:00"), VISA_DEBIT, (8, 2028)),
            Subscribe(t("2026-02-02T17:00"), "business", 14),
            CancelNow(t("2026-04-16T18:00"), "too_expensive"),
        ),
        metadata=_crm(17),
    ),
    # P14 Balance adjustments that the next invoice will pick up.
    Member(
        "gunnison", "P14", "Gunnison Valley Heating", "office@gunnisonvalleyheating.com",
        "+19705550171", t("2025-03-05T15:00"), ("288 Gristmill Ct", "Grand Junction", "CO",
                                                "81501"),
        (
            Card(t("2025-03-05T15:00"), VISA, (10, 2028)),
            Subscribe(t("2025-03-05T15:00"), "business", 20, "year",
                      trial_end=t("2025-10-01T16:00")),
            Adjust(t("2026-08-20T16:15"), 60000, "Unbilled installation hours, July"),
        ),
        metadata={"legacy_account_id": "OS-208417", "customer_since": "2017-04-11"},
    ),
    Member(
        "mesa_verde", "P14", "Mesa Verde Plumbing", "billing@mesaverdeplumbing.com",
        "+19285550172", t("2026-03-05T16:00"), ("1416 Old Mill Rd", "Flagstaff", "AZ", "86001"),
        (
            Card(t("2026-03-05T16:00"), DISCOVER, (7, 2029)),
            Subscribe(t("2026-03-05T16:00"), "pro", 4, coupon="MSPG10"),
            Adjust(t("2026-08-25T18:40"), 18000, "Replacement tablet mounts (3)"),
        ),
    ),
    # P15 The card on file runs out before the next annual renewal.
    Member(
        "pinecrest", "P15", "Pinecrest Electric", "billing@pinecrestelectric.com",
        "+17165550173", t("2025-09-21T16:00"), ("3140 Tolliver St", "Buffalo", "NY", "14202"),
        (
            Card(t("2025-09-21T16:00"), VISA, (8, 2026)),
            Subscribe(t("2025-09-21T16:00"), "business", 14, "year", coupon="RMEC10"),
        ),
        metadata=_crm(18),
    ),
    Member(
        "pinecrest_ph", "P15", "Pinecrest Plumbing & Heating",
        "office@pinecrestplumbingheating.com", "+15855550174", t("2025-10-05T15:30"),
        ("66 Harrow St", "Rochester", "NY", "14604"),
        (
            Card(t("2025-10-05T15:30"), MASTERCARD, (10, 2026)),
            Card(t("2025-10-05T15:32"), VISA, (3, 2029), default=False),
            Subscribe(t("2025-10-05T15:35"), "pro", 6, "year"),
        ),
    ),
    # P16 A downgrade set for the next renewal.
    Member(
        "canyon_lake", "P16", "Canyon Lake HVAC", "billing@canyonlakehvac.com",
        "+13615550175", t("2026-03-14T16:00"), ("2702 Ranch Rd", "Corpus Christi", "TX", "78401"),
        (
            Card(t("2026-03-14T16:00"), VISA, (5, 2028)),
            Subscribe(t("2026-03-14T16:00"), "business", 12),
            ScheduleDowngrade(t("2026-08-24T17:20"), "pro"),
        ),
        metadata=_crm(19),
    ),
    Member(
        "silver_creek", "P16", "Silver Creek Mechanical", "office@silvercreekmech.com",
        "+14125550176", t("2026-02-09T17:00"), ("1033 Fenmore Dr", "Pittsburgh", "PA", "15222"),
        (
            Card(t("2026-02-09T17:00"), AMEX, (12, 2028)),
            Subscribe(t("2026-02-09T17:00"), "pro", 9, "year"),
            ScheduleDowngrade(t("2026-07-15T16:40"), "starter"),
        ),
    ),
)  # fmt: skip
