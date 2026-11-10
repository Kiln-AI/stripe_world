"""D-027: a transfer retrieve on a non-platform account (QUIRKS Q-04e)."""

SCENARIO = "d027_connect_retrieve"
DESCRIPTION = "Q-04e: GET /v1/transfers/<an id that does not exist> on a non-platform account."


def record(r):
    r.step("GET", "/v1/transfers/tr_doesnotexist000")
