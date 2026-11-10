"""Q-45: price with only unit_amount_decimal -> unit_amount."""

SCENARIO = "q45_price_unit_amount_decimal"
DESCRIPTION = (
    "Q-45: one-time prices with unit_amount_decimal 1500, 1500.00, 1500.0 and 123.45 only."
)


def record(r):
    prod = r.step("POST", "/v1/products", {"name": "Probe 45"}, binds_as="product")
    for dec in ("1500", "1500.00", "1500.0", "123.45"):
        r.step(
            "POST", "/v1/prices", {"product": prod, "currency": "usd", "unit_amount_decimal": dec}
        )
