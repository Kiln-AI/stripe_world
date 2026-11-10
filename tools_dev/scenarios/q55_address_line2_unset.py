"""Q-55: address[line2]="" on customer update."""

from tools_dev.scenarios._probe_common import plain_customer

SCENARIO = "q55_address_line2_unset"
DESCRIPTION = (
    'Q-55: a customer with line2; update address[line2]=""; set it again; then send an '
    "address without line2."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(
        r,
        "q55",
        address={
            "line1": "1 Main St",
            "line2": "Suite 5",
            "city": "Austin",
            "state": "TX",
            "postal_code": "78701",
            "country": "US",
        },
    )
    r.step(
        "POST", "/v1/customers/{customer}", {"address": {"line2": ""}}, path_refs={"customer": cus}
    )
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {"address": {"line2": "Suite 6"}},
        path_refs={"customer": cus},
    )
    r.step(
        "POST",
        "/v1/customers/{customer}",
        {
            "address": {
                "line1": "2 Main St",
                "city": "Austin",
                "state": "TX",
                "postal_code": "78701",
                "country": "US",
            }
        },
        path_refs={"customer": cus},
    )
