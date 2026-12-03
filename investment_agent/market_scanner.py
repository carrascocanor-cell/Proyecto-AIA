"""Read-only, deterministic analysis of explicitly selected market series."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Iterable

from .indicator_engine import Indicators, calculate_indicators
from .market_data.models import _require_utc_datetime
from .market_data.storage import MarketDataStorage


class Signal(StrEnum):
    LONG = "long"
    SHORT = "short"
    WAIT = "wait"
    ABSTAIN = "abstain"


@dataclass(frozen=True)
class SeriesSignal:
    series_id: str
    bar_end_utc: datetime | None
    bar_version_id: int | None
    indicators: Indicators
    signal: Signal


@dataclass(frozen=True)
class ScanResult:
    cutoff_utc: datetime
    watermark: int
    signals: tuple[SeriesSignal, ...]


def scan_market(
    store: MarketDataStorage, series_ids: Iterable[str], cutoff_utc: datetime,
    *, watermark: int | None = None,
) -> ScanResult:
    """Scan independently by series at one UTC cutoff and SQLite snapshot."""
    _require_utc_datetime(cutoff_utc, "cutoff_utc")
    if isinstance(series_ids, str):
        raise TypeError("Proporciona una colección de identificadores de serie.")
    universe = sorted(set(series_ids))
    results = []
    with store.snapshot() as visible:
        if watermark is None:
            watermark = visible
        elif type(watermark) is not int or not 0 <= watermark <= visible:
            raise ValueError("El watermark debe estar dentro de la instantánea visible.")
        for series_id in universe:
            versions = store.load_series_as_of_time(
                series_id, cutoff_utc, max_bar_version_id=watermark,
            )
            indicators = calculate_indicators([version.bar for version in versions])
            latest = versions[-1] if versions else None
            signal = Signal.ABSTAIN
            if latest is not None and indicators.sma is not None and indicators.ema is not None:
                close = latest.bar.close
                if close > indicators.sma > indicators.ema:
                    signal = Signal.LONG
                elif close < indicators.sma < indicators.ema:
                    signal = Signal.SHORT
                else:
                    signal = Signal.WAIT
            results.append(SeriesSignal(
                series_id, latest.bar.end_utc if latest else None,
                latest.bar_version_id if latest else None, indicators, signal,
            ))
    return ScanResult(cutoff_utc, watermark, tuple(results))
