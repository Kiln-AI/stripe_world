"""Q-48: GET /v1/promotion_codes?coupon=<deleted coupon id>."""

from tools_dev.scenarios._probe_common import SUFFIX

SCENARIO = "q48_promo_list_by_deleted_coupon"
DESCRIPTION = (
    "Q-48: list promotion codes filtered by a coupon before and after deleting it (with "
    "and without active=true), and by a never-existing coupon id."
)


def record(r):
    cid = f"PROBE48{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 15, "duration": "forever"})
    r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": cid}, "code": f"LIST{SUFFIX}"},
    )
    r.step("GET", "/v1/promotion_codes", {"coupon": cid})
    r.step("DELETE", f"/v1/coupons/{cid}")
    r.step("GET", "/v1/promotion_codes", {"coupon": cid})
    r.step("GET", "/v1/promotion_codes", {"coupon": cid, "active": True})
    r.step("GET", "/v1/promotion_codes", {"coupon": f"NEVER{SUFFIX}"})
