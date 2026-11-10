"""D-027: invoice create metadata, line-level tax rates, out-of-band payment, invoice payments.

QUIRKS Q-42 (metadata on create), Q-70 (a line's own tax_rates override the invoice's), Q-43
(amount_paid_off_stripe) and Q-04f (GetInvoicePayments, including an out-of-band payment and a
card payment)."""

from tools_dev.scenarios._probe_common import carded_customer

SCENARIO = "d027_invoice_fields"
DESCRIPTION = (
    "Q-42/Q-70/Q-43/Q-04f: a send_invoice invoice created with metadata and an 8% default "
    "rate; one item with its own 5% rate and one without; finalize; pay out of band; the "
    "invoice payments list for it; then a charge_automatically invoice paid by card and its "
    "invoice payments."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    eight = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "D27 State", "percentage": 8, "inclusive": False},
        binds_as="eight",
    )
    five = r.step(
        "POST",
        "/v1/tax_rates",
        {"display_name": "D27 City", "percentage": 5, "inclusive": False},
        binds_as="five",
    )
    cus, _ = carded_customer(r, "d27inv")
    inv = r.step(
        "POST",
        "/v1/invoices",
        {
            "customer": cus,
            "collection_method": "send_invoice",
            "days_until_due": 30,
            "default_tax_rates": [eight],
            "metadata": {"po": "PO-7"},
            "auto_advance": False,
        },
        binds_as="oob_invoice",
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "invoice": inv,
            "amount": 1000,
            "currency": "usd",
            "description": "own rate",
            "tax_rates": [five],
        },
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "invoice": inv,
            "amount": 2000,
            "currency": "usd",
            "description": "default rate",
        },
    )
    r.step("GET", "/v1/invoices/{invoice}", path_refs={"invoice": inv})
    r.step(
        "POST",
        "/v1/invoices/{invoice}/finalize",
        {"auto_advance": False},
        path_refs={"invoice": inv},
    )
    r.step(
        "POST", "/v1/invoices/{invoice}/pay", {"paid_out_of_band": True}, path_refs={"invoice": inv}
    )
    r.step("GET", "/v1/invoice_payments", {"invoice": inv})
    card = r.step(
        "POST",
        "/v1/invoices",
        {"customer": cus, "auto_advance": False},
        binds_as="card_invoice",
    )
    r.step(
        "POST",
        "/v1/invoiceitems",
        {
            "customer": cus,
            "invoice": card,
            "amount": 1500,
            "currency": "usd",
            "description": "card",
        },
    )
    r.step(
        "POST",
        "/v1/invoices/{invoice}/finalize",
        {"auto_advance": False},
        path_refs={"invoice": card},
    )
    r.step("POST", "/v1/invoices/{invoice}/pay", {}, path_refs={"invoice": card})
    r.step("GET", "/v1/invoice_payments", {"invoice": card})
