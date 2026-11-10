"""Q-19: deleting a coupon -> its promotion codes' `active`; re-issuing the same code text."""

from tools_dev.scenarios._probe_common import SUFFIX

SCENARIO = "q19_coupon_delete_codes"
DESCRIPTION = (
    "Q-19: coupon with a promotion code; delete the coupon; read the code; create the "
    "same code text on a new coupon; try to reactivate the archived code."
)


def record(r):
    cid = f"PROBE19{SUFFIX}"
    code = f"LEAKY{SUFFIX}"
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 15, "duration": "forever"})
    pc = r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": cid}, "code": code},
        binds_as="promo",
    )
    r.step("DELETE", f"/v1/coupons/{cid}")
    r.step("GET", "/v1/promotion_codes/{promo}", path_refs={"promo": pc})
    r.step("GET", "/v1/promotion_codes", {"code": code})
    r.step("POST", "/v1/coupons", {"id": f"{cid}B", "percent_off": 15, "duration": "forever"})
    r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": {"type": "coupon", "coupon": f"{cid}B"}, "code": code},
    )
    r.step("POST", "/v1/promotion_codes/{promo}", {"active": True}, path_refs={"promo": pc})
