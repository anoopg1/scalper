from decimal import Decimal as D

import pytest

from kite_scalp.pricing import (
    LEVERAGE,
    PricingError,
    Side,
    auto_quantity,
    capital_used,
    ceil_to_tick,
    exit_prices,
    exposure,
    floor_to_lot,
    floor_to_tick,
    is_on_tick,
    pnl,
    pnl_pct_of_capital,
    validate_manual_quantity,
)


def test_leverage_is_fixed_at_5():
    assert LEVERAGE == 5


# ---------------------------------------------------------------- tick


@pytest.mark.parametrize(
    "price, expected",
    [
        ("100.07", "100.05"),
        ("100.05", "100.05"),
        ("100.0999", "100.05"),
        ("100.049", "100.00"),
        ("100", "100.00"),
        ("0.07", "0.05"),
        ("2500.04", "2500.00"),
    ],
)
def test_floor_to_tick_005(price, expected):
    assert floor_to_tick(D(price)) == D(expected)
    assert str(floor_to_tick(D(price))) == expected


def test_floor_to_tick_other_tick():
    assert floor_to_tick(D("100.079"), D("0.01")) == D("100.07")
    assert floor_to_tick(D("1234.7"), D("0.5")) == D("1234.5")


def test_floor_to_tick_float_input_does_not_drift():
    # In binary float, 100.1 / 0.05 = 2001.9999..., which naive floor turns into 100.05.
    assert floor_to_tick(100.1) == D("100.10")
    assert floor_to_tick(0.3) == D("0.30")


@pytest.mark.parametrize("bad", [0, -1, "abc", float("nan"), float("inf"), True, None])
def test_floor_to_tick_rejects_bad_price(bad):
    with pytest.raises(PricingError):
        floor_to_tick(bad)


@pytest.mark.parametrize("price, expected", [
    ("100.01", "100.05"), ("100.05", "100.05"), ("100.0001", "100.05"), ("124.06725", "124.10"),
])
def test_ceil_to_tick(price, expected):
    assert ceil_to_tick(D(price)) == D(expected)


def test_is_on_tick():
    assert is_on_tick(D("100.05"))
    assert not is_on_tick(D("100.07"))


# ---------------------------------------------------------------- lots & sizing


@pytest.mark.parametrize(
    "qty, lot, expected", [(416, 75, 375), (75, 75, 75), (74, 75, 0), (0, 75, 0), (149, 1, 149)]
)
def test_floor_to_lot(qty, lot, expected):
    assert floor_to_lot(qty, lot) == expected


def test_floor_to_lot_rejects_bad_lot():
    with pytest.raises(PricingError):
        floor_to_lot(10, 0)


@pytest.mark.parametrize(
    "capital, price, expected",
    [
        ("10000", "100", 500),  # 50000 / 100
        ("10000", "333.35", 149),  # 149.99 -> 149
        ("10000", "2500.05", 19),  # 19.99 -> 19
        ("10000", "50001", 0),  # cannot afford one share
        ("1", "0.05", 100),
    ],
)
def test_auto_quantity_stocks(capital, price, expected):
    assert auto_quantity(D(capital), D(price)) == expected


def test_auto_quantity_fno_floors_to_whole_lots():
    # 10000 x 5 / 120 = 416.67 units -> 416 -> 5 lots of 75 = 375 units
    assert auto_quantity(D("10000"), D("120"), lot_size=75) == 375
    # exactly one lot
    assert auto_quantity(D("1800"), D("120"), lot_size=75) == 75
    # just under one lot
    assert auto_quantity(D("1799"), D("120"), lot_size=75) == 0


def test_auto_quantity_recalculates_with_limit_price():
    assert auto_quantity(D("10000"), D("100")) == 500
    assert auto_quantity(D("10000"), D("101")) == 495  # 495.04


def test_auto_quantity_never_exceeds_5x_capital():
    for price in ("99.95", "100.05", "333.35", "1234.55", "2999.95"):
        q = auto_quantity(D("25000"), D(price))
        assert exposure(q, D(price)) <= D("25000") * 5
        assert exposure(q + 1, D(price)) > D("25000") * 5


@pytest.mark.parametrize("bad", [0, "-5", "x"])
def test_auto_quantity_rejects_bad_capital(bad):
    with pytest.raises(PricingError):
        auto_quantity(bad, D("100"))


def test_validate_manual_quantity():
    assert validate_manual_quantity(150, 75) == 150
    for bad, lot in [(0, 1), (-1, 1), (100, 75), (1.5, 1), (True, 1)]:
        with pytest.raises(PricingError):
            validate_manual_quantity(bad, lot)


def test_exposure_and_capital_used():
    assert exposure(500, D("100")) == D("50000")
    assert capital_used(500, D("100")) == D("10000")


# ---------------------------------------------------------------- exits


def test_exit_prices_long_round_number():
    p = exit_prices(Side.LONG, D("100"))
    assert p.target == D("100.50")
    assert p.sl_trigger == D("99.70")
    assert p.sl_limit == D("99.65")  # 99.70 x 0.9995 = 99.65015


def test_exit_prices_short_round_number():
    p = exit_prices(Side.SHORT, D("100"))
    assert p.target == D("99.50")
    assert p.sl_trigger == D("100.30")
    assert p.sl_limit == D("100.40")  # 100.30 x 1.0005 = 100.35015, rounded up


def test_exit_prices_long_needs_rounding():
    p = exit_prices(Side.LONG, D("123.45"))
    assert p.target == D("124.10")  # 124.06725 rounded up (away from entry)
    assert p.sl_trigger == D("123.05")  # 123.07965 rounded down
    assert p.sl_limit == D("122.95")  # 123.05 x 0.9995 = 122.988475 rounded down


def test_exit_prices_short_needs_rounding():
    p = exit_prices(Side.SHORT, D("123.45"))
    assert p.target == D("122.80")  # 122.83275 rounded down
    assert p.sl_trigger == D("123.85")  # 123.82035 rounded up
    assert p.sl_limit == D("123.95")  # 123.85 x 1.0005 = 123.911925 rounded up


def test_exit_prices_use_instrument_tick():
    p = exit_prices(Side.LONG, D("1210.0"), tick=D("0.1"))  # AXISBANK ticks at 0.10
    assert (p.target, p.sl_trigger, p.sl_limit) == (D("1216.1"), D("1206.3"), D("1205.6"))


def test_exit_prices_custom_percentages():
    p = exit_prices(Side.LONG, D("200"), target_pct=D("1"), sl_pct=D("0.5"))
    assert (p.target, p.sl_trigger, p.sl_limit) == (D("202.00"), D("199.00"), D("198.90"))


def test_sl_limit_is_computed_from_rounded_trigger():
    p = exit_prices(Side.LONG, D("123.45"))
    assert p.sl_limit == floor_to_tick(p.sl_trigger * D("0.9995"))


@pytest.mark.parametrize("side", [Side.LONG, Side.SHORT])
def test_exit_prices_ordering_and_ticks(side):
    """At any price every leg is on tick and strictly on the correct side."""
    entry = D("1.00")
    while entry < D("5000"):
        p = exit_prices(side, entry)
        for price in (p.target, p.sl_trigger, p.sl_limit):
            assert is_on_tick(price), (entry, p)
        if side is Side.LONG:
            assert p.sl_limit < p.sl_trigger < entry < p.target, (entry, p)
        else:
            assert p.target < entry < p.sl_trigger < p.sl_limit, (entry, p)
        # buffer is at least one tick and at most 0.05% of trigger plus one tick
        gap = abs(p.sl_limit - p.sl_trigger)
        assert D("0.05") <= gap <= p.sl_trigger * D("0.0005") + D("0.05"), (entry, p)
        # no leg sits closer to entry than its percentage
        assert abs(p.target - entry) >= entry * D("0.005"), (entry, p)
        assert abs(p.sl_trigger - entry) >= entry * D("0.003"), (entry, p)
        entry += D("7.35")


def test_short_sl_limit_is_at_least_one_tick_beyond_trigger_below_100():
    p = exit_prices(Side.SHORT, D("50"))
    assert p.sl_trigger == D("50.15")
    assert p.sl_limit == D("50.20")  # 0.05% of 50.15 is under one tick


def test_cheap_stock_target_never_equals_entry():
    p = exit_prices(Side.LONG, D("5.00"))
    assert p.target == D("5.05") and p.sl_trigger == D("4.95") and p.sl_limit == D("4.90")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"entry": 0},
        {"entry": D("100"), "target_pct": 0},
        {"entry": D("100"), "sl_pct": D("-0.3")},
        {"entry": D("100"), "sl_pct": 100},
    ],
)
def test_exit_prices_rejects_bad_input(kwargs):
    with pytest.raises(PricingError):
        exit_prices(Side.LONG, **kwargs)


def test_exit_prices_rejects_unknown_side():
    with pytest.raises(ValueError):
        exit_prices("SIDEWAYS", D("100"))


# ---------------------------------------------------------------- pnl


def test_pnl_long_and_short():
    assert pnl(Side.LONG, 100, D("100"), D("100.5")) == D("50")
    assert pnl(Side.SHORT, 100, D("100"), D("100.5")) == D("-50")
    assert pnl(Side.SHORT, 100, D("100"), D("99.5")) == D("50")


def test_pnl_pct_of_capital_used():
    # capital used = 100 x 100 / 5 = 2000; 50 / 2000 = 2.5%
    assert pnl_pct_of_capital(Side.LONG, 100, D("100"), D("100.5")) == D("2.5")
    assert pnl_pct_of_capital(Side.LONG, 0, D("100"), D("100.5")) == 0
