"""Causal indicators over a single series of closed OHLCV bars."""

from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from typing import Sequence

from .market_data.models import BarStatus, OHLCVBar


@dataclass(frozen=True)
class Indicators:
    sma: Decimal | None
    ema: Decimal | None
    rsi: Decimal | None
    atr: Decimal | None
    mean_volume: Decimal | None


def _wilder(values: list[Decimal], period: int) -> Decimal | None:
    if len(values) < period:
        return None
    average = sum(values[:period]) / period
    for value in values[period:]:
        average = (average * (period - 1) + value) / period
    return average


def calculate_indicators(
    bars: Sequence[OHLCVBar], *, sma_period: int = 20, ema_period: int = 50,
    rsi_period: int = 14, atr_period: int = 14, volume_period: int = 20,
) -> Indicators:
    """Return indicators at the last close, using only the supplied prefix."""
    periods = (sma_period, ema_period, rsi_period, atr_period, volume_period)
    if any(type(period) is not int or period < 1 for period in periods):
        raise ValueError("Los periodos deben ser enteros positivos.")
    if not bars:
        return Indicators(None, None, None, None, None)

    first = bars[0]
    identity = (first.instrument_id, first.interval, first.provider, first.source,
                first.adjustment_type, first.volume_unit)
    previous_end = first.start_utc
    for bar in bars:
        if (bar.instrument_id, bar.interval, bar.provider, bar.source,
                bar.adjustment_type, bar.volume_unit) != identity:
            raise ValueError("Los indicadores requieren una sola serie.")
        if bar.status is not BarStatus.CLOSED or bar.start_utc < previous_end:
            raise ValueError("Se requieren velas cerradas, ordenadas y sin solapamientos.")
        previous_end = bar.end_utc

    with localcontext(Context(prec=34, rounding=ROUND_HALF_EVEN)):
        closes = [bar.close for bar in bars]
        sma = sum(closes[-sma_period:]) / sma_period if len(bars) >= sma_period else None
        ema = None
        if len(bars) >= ema_period:
            ema = sum(closes[:ema_period]) / ema_period
            weight = Decimal(2) / (ema_period + 1)
            for close in closes[ema_period:]:
                ema += weight * (close - ema)

        changes = [current - previous for previous, current in zip(closes, closes[1:])]
        gain = _wilder([max(Decimal(0), change) for change in changes], rsi_period)
        loss = _wilder([max(Decimal(0), -change) for change in changes], rsi_period)
        rsi = None
        if gain is not None and loss is not None:
            rsi = Decimal(50) if gain == loss == 0 else 100 * gain / (gain + loss)

        true_ranges = [first.high - first.low]
        for previous, bar in zip(closes, bars[1:]):
            true_ranges.append(max(bar.high - bar.low, abs(bar.high - previous),
                                   abs(bar.low - previous)))
        atr = _wilder(true_ranges, atr_period)

        volumes = [bar.volume for bar in bars[-volume_period:]]
        known_volumes = [value for value in volumes if value is not None]
        mean_volume = (
            sum(known_volumes) / volume_period if len(known_volumes) == volume_period else None
        )
        return Indicators(sma, ema, rsi, atr, mean_volume)
