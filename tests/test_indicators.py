import pytest

from kite_scalp.indicators import ema, rsi


def test_ema_needs_enough_data_and_matches_hand_calc():
    assert ema([1, 2], 3) is None
    assert ema([1, 2, 3], 3) == pytest.approx(2.0)             # seed = SMA
    # k = 0.5: seed 2 -> 4*0.5 + 2*0.5 = 3 -> 5*0.5 + 3*0.5 = 4
    assert ema([1, 2, 3, 4, 5], 3) == pytest.approx(4.0)
    assert ema([10] * 50, 20) == pytest.approx(10.0)


def test_rsi_extremes_and_known_value():
    assert rsi(list(range(15)), 14) == 100.0                  # only gains
    assert rsi(list(range(15, 0, -1)), 14) == pytest.approx(0.0)
    assert rsi([5] * 20, 14) == 50.0                          # flat
    assert rsi([1, 2], 14) is None
    # Wilder's classic data set. Diffs: gains sum 3.34, losses sum 1.40 over 14 periods
    # -> RS = (3.34/14)/(1.40/14) = 2.3857 -> RSI = 100 - 100/3.3857 = 70.464
    # (StockCharts prints 70.53 because it rounds the averages first.)
    closes = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61,
              46.28, 46.28]
    assert rsi(closes, 14) == pytest.approx(70.464, abs=0.001)
    # Wilder smoothing on the next value (46.00): avg gain 0.2215, avg loss 0.1129 -> 66.25
    assert rsi(closes + [46.00], 14) == pytest.approx(66.25, abs=0.01)


def test_bad_period():
    with pytest.raises(ValueError):
        ema([1, 2, 3], 0)
    with pytest.raises(ValueError):
        rsi([1, 2, 3], 0)
