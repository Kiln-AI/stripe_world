"""Q-46: promotion code uniqueness among active codes, case-insensitive?"""

from tools_dev.scenarios._probe_common import SUFFIX

SCENARIO = "q46_promo_code_case_uniqueness"
DESCRIPTION = (
    "Q-46: create ABC10<sfx>, then abc10<sfx> while the first is active, an exact "
    "duplicate, then the lowercase one again after deactivating the first."
)


def record(r):
    cid = f"PROBE46{SUFFIX}"
    up = f"ABC10{SUFFIX}"
    promo = {"type": "coupon", "coupon": cid}
    r.step("POST", "/v1/coupons", {"id": cid, "percent_off": 10, "duration": "once"})
    a = r.step("POST", "/v1/promotion_codes", {"promotion": promo, "code": up}, binds_as="upper")
    r.step("POST", "/v1/promotion_codes", {"promotion": promo, "code": up.lower()})
    r.step("POST", "/v1/promotion_codes", {"promotion": promo, "code": up})
    r.step("POST", "/v1/promotion_codes/{promo}", {"active": False}, path_refs={"promo": a})
    r.step("POST", "/v1/promotion_codes", {"promotion": promo, "code": up.lower()})
