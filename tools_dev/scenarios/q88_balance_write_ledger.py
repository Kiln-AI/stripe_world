"""Q-88: a customer update with `balance` writes a customer balance transaction.
Set 0 -> -2500 -> -1000 and list the customer's balance transactions after each."""

from tools_dev.scenarios._probe_common import plain_customer

SCENARIO = "q88_balance_write_ledger"
DESCRIPTION = (
    "Q-88: PostCustomersCustomer balance=-2500 then -1000; list balance_transactions after each."
)
CLEANUP = {"customer": "/v1/customers"}


def record(r):
    cus = plain_customer(r, "q88")
    r.step("POST", "/v1/customers/{c}", {"balance": -2500}, path_refs={"c": cus})
    r.step("GET", "/v1/customers/{c}/balance_transactions", path_refs={"c": cus})
    r.step("POST", "/v1/customers/{c}", {"balance": -1000}, path_refs={"c": cus})
    r.step("GET", "/v1/customers/{c}/balance_transactions", path_refs={"c": cus})
