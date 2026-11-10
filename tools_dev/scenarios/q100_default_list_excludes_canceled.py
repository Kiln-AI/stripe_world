"""Q-100: `GET /v1/subscriptions` with no `status` leaves out canceled subscriptions; `status=all`
brings them back."""

from tools_dev.scenarios._probe_common import carded_customer, monthly_price

SCENARIO = "q100_default_list_excludes_canceled"
DESCRIPTION = (
    "Q-100: two subscriptions on one customer, one cancelled; list by customer with no status, "
    "with status=all, and with status=canceled."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    price = monthly_price(r, "q100")
    cus, _ = carded_customer(r, "q100")
    gone = r.step(
        "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}, binds_as="gone"
    )
    r.step("DELETE", "/v1/subscriptions/{sub}", path_refs={"sub": gone})
    r.step(
        "POST", "/v1/subscriptions", {"customer": cus, "items": [{"price": price}]}, binds_as="kept"
    )
    r.step("GET", "/v1/subscriptions", {"customer": cus})
    r.step("GET", "/v1/subscriptions", {"customer": cus, "status": "all"})
    r.step("GET", "/v1/subscriptions", {"customer": cus, "status": "canceled"})
