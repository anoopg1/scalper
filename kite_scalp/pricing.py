"""Pure price and sizing math. No I/O, no Kite calls.

All prices are Decimal so tick arithmetic is exact. Callers convert to float
only at the Kite API boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from enum import Enum

# Rule 3: fixed for every trade, never an input.
LEVERAGE = Decimal(5)

DEFAULT_TICK = Decimal("0.05")
DEFAULT_TARGET_PCT = Decimal("0.5")
DEFAULT_SL_PCT = Decimal("0.3")
# Rule 5: stop-limit's limit sits this far beyond the trigger, in the exit direction.
SL_LIMIT_BUFFER_PCT = Decimal("0.05")

_HUNDRED = Decimal(100)


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class PricingError(ValueError):
    """Invalid input to a pricing or sizing calculation."""


def to_decimal(value: object, name: str = "value") -> Decimal:
    """Convert int/str/Decimal (or float via its str form) to Decimal."""
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, bool):
        raise PricingError(f"{name} must be a number, got bool")
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(value)
        except InvalidOperation as exc:
            raise PricingError(f"{name} is not a number: {value!r}") from exc
    elif isinstance(value, float):
        # str() gives the shortest repr, so 100.1 -> Decimal("100.1"), not 100.0999...
        d = Decimal(str(value))
    else:
        raise PricingError(f"{name} must be a number, got {type(value).__name__}")
    if not d.is_finite():
        raise PricingError(f"{name} must be finite, got {value!r}")
    return d


def _positive(value: object, name: str) -> Decimal:
    d = to_decimal(value, name)
    if d <= 0:
        raise PricingError(f"{name} must be > 0, got {d}")
    return d


def floor_to_tick(price: object, tick: object = DEFAULT_TICK) -> Decimal:
    """Round a price down to the nearest multiple of tick."""
    p = _positive(price, "price")
    t = _positive(tick, "tick")
    steps = (p / t).to_integral_value(rounding=ROUND_FLOOR)
    return (steps * t).quantize(t)


def ceil_to_tick(price: object, tick: object = DEFAULT_TICK) -> Decimal:
    """Round a price up to the nearest multiple of tick."""
    p = _positive(price, "price")
    t = _positive(tick, "tick")
    steps = (p / t).to_integral_value(rounding=ROUND_CEILING)
    return (steps * t).quantize(t)


def is_on_tick(price: object, tick: object = DEFAULT_TICK) -> bool:
    p = to_decimal(price, "price")
    t = _positive(tick, "tick")
    return p % t == 0


# ---------------------------------------------------------------- sizing


def floor_to_lot(quantity: int, lot_size: int = 1) -> int:
    """Round a unit quantity down to a whole number of lots."""
    if lot_size < 1:
        raise PricingError(f"lot_size must be >= 1, got {lot_size}")
    if quantity < 0:
        raise PricingError(f"quantity must be >= 0, got {quantity}")
    return (quantity // lot_size) * lot_size


def auto_quantity(capital: object, limit_price: object, lot_size: int = 1) -> int:
    """floor((capital x 5) / limit price), floored to whole lots.

    Returns quantity in units (shares, or lot_size multiples for F&O), which is
    what Kite's `quantity` field expects. 0 means capital cannot buy one lot.
    """
    c = _positive(capital, "capital")
    p = _positive(limit_price, "limit_price")
    units = int(((c * LEVERAGE) / p).to_integral_value(rounding=ROUND_FLOOR))
    return floor_to_lot(units, lot_size)


def validate_manual_quantity(quantity: int, lot_size: int = 1) -> int:
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise PricingError("quantity must be a whole number")
    if quantity <= 0:
        raise PricingError(f"quantity must be > 0, got {quantity}")
    if lot_size < 1:
        raise PricingError(f"lot_size must be >= 1, got {lot_size}")
    if quantity % lot_size:
        raise PricingError(f"quantity {quantity} is not a multiple of lot size {lot_size}")
    return quantity


def exposure(quantity: int, price: object) -> Decimal:
    """Total position value at price."""
    return Decimal(quantity) * _positive(price, "price")


def capital_used(quantity: int, price: object) -> Decimal:
    """Own capital behind a position at the fixed 5x leverage."""
    return exposure(quantity, price) / LEVERAGE


# ---------------------------------------------------------------- exits


@dataclass(frozen=True)
class ExitPrices:
    target: Decimal  # limit order price
    sl_trigger: Decimal  # stop-limit trigger
    sl_limit: Decimal  # stop-limit limit, beyond trigger in exit direction


def exit_prices(
    side: Side,
    entry: object,
    target_pct: object = DEFAULT_TARGET_PCT,
    sl_pct: object = DEFAULT_SL_PCT,
    tick: object = DEFAULT_TICK,
) -> ExitPrices:
    """Target and stop-loss prices for a position entered at `entry`.

    Long:  target = entry x (1 + t%), trigger = entry x (1 - s%),
           SL limit = trigger x (1 - 0.05%)   (sell exit, limit below trigger)
    Short: target = entry x (1 - t%), trigger = entry x (1 + s%),
           SL limit = trigger x (1 + 0.05%)   (buy exit, limit above trigger)

    Rounding (approved 2026-10-22): every price rounds to tick AWAY from the
    entry, so no leg sits closer to the entry than its percentage. The SL limit
    is computed from the rounded trigger (the trigger actually sent) and is
    always at least one tick beyond it.
    """
    side = Side(side)
    e = _positive(entry, "entry")
    t_pct = _positive(target_pct, "target_pct")
    s_pct = _positive(sl_pct, "sl_pct")
    if s_pct >= _HUNDRED:
        raise PricingError(f"sl_pct must be < 100, got {s_pct}")
    if side is Side.SHORT and t_pct >= _HUNDRED:
        raise PricingError(f"target_pct must be < 100 for a short, got {t_pct}")

    t = _positive(tick, "tick")
    if side is Side.LONG:
        target = ceil_to_tick(e * (1 + t_pct / _HUNDRED), t)
        trigger = floor_to_tick(e * (1 - s_pct / _HUNDRED), t)
        sl_limit = min(floor_to_tick(trigger * (1 - SL_LIMIT_BUFFER_PCT / _HUNDRED), t), trigger - t)
        if sl_limit <= 0:
            raise PricingError(f"entry {e} is too low for a {s_pct}% stop-loss at tick {t}")
    else:
        target = floor_to_tick(e * (1 - t_pct / _HUNDRED), t)
        trigger = ceil_to_tick(e * (1 + s_pct / _HUNDRED), t)
        sl_limit = max(ceil_to_tick(trigger * (1 + SL_LIMIT_BUFFER_PCT / _HUNDRED), t), trigger + t)
    return ExitPrices(target=target, sl_trigger=trigger, sl_limit=sl_limit)


def pnl(side: Side, quantity: int, entry: object, price: object) -> Decimal:
    """Rupee P&L of `quantity` units entered at `entry`, marked at `price`."""
    side = Side(side)
    diff = to_decimal(price, "price") - _positive(entry, "entry")
    return diff * quantity if side is Side.LONG else -diff * quantity


def pnl_pct_of_capital(side: Side, quantity: int, entry: object, price: object) -> Decimal:
    """P&L as % of capital used (exposure / 5)."""
    used = capital_used(quantity, entry)
    if used == 0:
        return Decimal(0)
    return pnl(side, quantity, entry, price) / used * _HUNDRED
