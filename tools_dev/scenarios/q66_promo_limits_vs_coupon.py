"""Q-66: promo code max_redemptions / expires_at beyond the coupon's limits."""

from tools_dev.scenarios._probe_common import SUFFIX

SCENARIO = "q66_promo_limits_vs_coupon"
DESCRIPTION = (
    "Q-66: coupon max_redemptions 5, redeem_by +10d; codes with max_redemptions 10 and "
    "expires_at +30d."
)


def record(r):
    cid = f"PROBE66{SUFFIX}"
    # The recording's clock (2026-11-10T01:03:01Z), a literal so the replay's drift
    # check sees the recorded parameters; both instants are still in the replay
    # world's future.
    now = 1794272581
    promo = {"type": "coupon", "coupon": cid}
    r.step(
        "POST",
        "/v1/coupons",
        {
            "id": cid,
            "percent_off": 10,
            "duration": "once",
            "max_redemptions": 5,
            "redeem_by": now + 10 * 86400,
        },
    )
    r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": promo, "code": f"CAP{SUFFIX}", "max_redemptions": 10},
    )
    r.step(
        "POST",
        "/v1/promotion_codes",
        {"promotion": promo, "code": f"EXP{SUFFIX}", "expires_at": now + 30 * 86400},
    )
