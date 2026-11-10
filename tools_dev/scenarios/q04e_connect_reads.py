"""Q-04e: Connect reads on a non-platform account."""

SCENARIO = "q04e_connect_reads"
DESCRIPTION = (
    "Q-04e: GET /v1/accounts, /v1/transfers, /v1/application_fees. Reads of a specific "
    "account id carry acct_ ids (refused by the recorder) or echo a masked key, so they "
    "are in log/q04e.jsonl only."
)


def record(r):
    r.step("GET", "/v1/accounts", {"limit": 3})
    r.step("GET", "/v1/transfers", {"limit": 3})
    r.step("GET", "/v1/application_fees", {"limit": 3})
