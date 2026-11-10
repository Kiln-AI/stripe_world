"""D-027: Payment Links CRUD and line items (QUIRKS Q-04a, D-025 a63c45f)."""

from tools_dev.scenarios._probe_common import monthly_price, ref

SCENARIO = "d027_payment_links"
DESCRIPTION = (
    "Q-04a: a one-time price; a payment link with 2 of it; retrieve; its line items; "
    "update the line's quantity, then deactivate; list active=false; a recurring link; an "
    "unknown price."
)


def record(r):
    prod = r.step("POST", "/v1/products", {"name": "Probe link product"}, binds_as="prod")
    once = r.step(
        "POST",
        "/v1/prices",
        {"product": prod, "currency": "usd", "unit_amount": 1200},
        binds_as="once",
    )
    link = r.step(
        "POST",
        "/v1/payment_links",
        {"line_items": [{"price": once, "quantity": 2}], "metadata": {"src": "d027"}},
        binds_as="link",
    )
    r.step("GET", "/v1/payment_links/{payment_link}", path_refs={"payment_link": link})
    r.step(
        "GET",
        "/v1/payment_links/{payment_link}/line_items",
        path_refs={"payment_link": link},
        binds_as="items",
    )
    r.step(
        "POST",
        "/v1/payment_links/{payment_link}",
        {"line_items": [{"id": ref("items", "data[0].id"), "quantity": 3}]},
        path_refs={"payment_link": link},
    )
    r.step(
        "POST",
        "/v1/payment_links/{payment_link}",
        {"active": False},
        path_refs={"payment_link": link},
    )
    r.step("GET", "/v1/payment_links", {"active": False, "limit": 1})
    recurring = monthly_price(r, "d27link")
    r.step("POST", "/v1/payment_links", {"line_items": [{"price": recurring, "quantity": 1}]})
    r.step(
        "POST",
        "/v1/payment_links",
        {"line_items": [{"price": "price_doesnotexist000000", "quantity": 1}]},
    )
