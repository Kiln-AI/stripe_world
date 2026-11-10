"""Q-47: can a deleted coupon's id be reused?"""

from tools_dev.scenarios._probe_common import SUFFIX

SCENARIO = "q47_coupon_id_reuse_after_delete"
DESCRIPTION = (
    "Q-47: create coupon id X, delete it, retrieve it, create X again with other terms, retrieve."
)


def record(r):
    cid = f"PROBE47{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 10, "duration": "once"})
    r.step("DELETE", f"/v1/coupons/{cid}")
    r.step("GET", f"/v1/coupons/{cid}")
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 25, "duration": "once"})
    r.step("GET", f"/v1/coupons/{cid}")
