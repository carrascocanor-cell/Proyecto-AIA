import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, localcontext

from investment_agent.indicator_engine import calculate_indicators
from investment_agent.market_data.models import BarStatus
from investment_agent.market_data.storage import MarketDataStorage
from investment_agent.market_scanner import Signal, scan_market

from test_storage import DAY, INSTRUMENT, NOW, candle


def priced_bar(day, price, **metadata):
    close = Decimal(price)
    return replace(candle(day), open=close, high=close + 1, low=close - 1,
                   close=close, **metadata)


class IndicatorTests(unittest.TestCase):
    def test_seed_and_wilder_updates(self):
        bars = [priced_bar(day, close, volume=Decimal(2 * day))
                for day, close in enumerate((10, 12, 14, 12))]
        options = dict(sma_period=2, ema_period=3, rsi_period=2, atr_period=2, volume_period=2)
        seeded = calculate_indicators(bars[:3], **options)
        self.assertEqual((seeded.ema, seeded.rsi), (Decimal(12), Decimal(100)))

        with localcontext() as context:
            context.prec = 2
            result = calculate_indicators(bars, **options)
        self.assertEqual(result, calculate_indicators(bars, **options))
        self.assertEqual((result.sma, result.ema, result.rsi, result.atr, result.mean_volume),
                         tuple(map(Decimal, ("13", "12", "50", "2.875", "5"))))

    def test_missing_volume_and_invalid_series(self):
        bar = priced_bar(0, 10, volume=None, volume_unit=None)
        self.assertIsNone(calculate_indicators([bar], volume_period=1).mean_volume)
        self.assertIsNone(calculate_indicators([bar]).sma)
        with self.assertRaises(ValueError):
            calculate_indicators([bar, bar])
        with self.assertRaises(ValueError):
            calculate_indicators([replace(bar, status=BarStatus.INCOMPLETE)])
        with self.assertRaises(ValueError):
            calculate_indicators([priced_bar(0, 10), priced_bar(1, 11, provider="other")])


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.cutoff = DAY + timedelta(days=60)
        self.clock = self.cutoff
        self.store = self.enterContext(MarketDataStorage(":memory:", clock=lambda: self.clock))
        for series, asset in (("btc", "btc"), ("eth", "eth"), ("flat", "flat"), ("empty", "empty")):
            instrument = replace(INSTRUMENT, instrument_id=f"{asset}-usd",
                                 asset_id=asset, provider_symbol=f"{asset.upper()}USD")
            self.store.register_series(series, f"{asset}-test", instrument, source="feed",
                                       interval="1d", adjustment_type=candle().adjustment_type,
                                       volume_unit="BTC")
        for series, prices in (("btc", range(10, 60)), ("eth", range(60, 10, -1)),
                               ("flat", [20] * 50)):
            self.store.ingest(series, [priced_bar(day, price, instrument_id=f"{series}-usd")
                                       for day, price in enumerate(prices)])

    def test_independent_signals_and_stable_order(self):
        result = scan_market(self.store, ["eth", "flat", "empty", "btc", "btc"], self.cutoff)
        self.assertEqual([(item.series_id, item.signal) for item in result.signals],
                         [("btc", Signal.LONG), ("empty", Signal.ABSTAIN),
                          ("eth", Signal.SHORT), ("flat", Signal.WAIT)])
        self.assertIsNone(result.signals[1].bar_version_id)
        self.assertEqual(result, scan_market(self.store, ["flat", "btc", "empty", "eth"], self.cutoff))

    def test_future_ingest_and_publication_do_not_change_past_signal(self):
        original = scan_market(self.store, ["btc"], self.cutoff)
        self.clock += timedelta(days=2)
        published = self.clock + timedelta(days=1)
        self.store.ingest("btc", [
            priced_bar(49, 3, available_at_utc=published),
            priced_bar(60, 3, available_at_utc=published),
        ])
        self.assertEqual(scan_market(self.store, ["btc"], self.cutoff).signals, original.signals)
        self.assertEqual(scan_market(self.store, ["btc"], self.clock).signals, original.signals)
        self.assertNotEqual(scan_market(self.store, ["btc"], published).signals, original.signals)
        replay = scan_market(self.store, ["btc"], self.cutoff, watermark=original.watermark)
        self.assertEqual(replay, original)
        self.assertEqual(scan_market(self.store, ["btc"], published,
                                     watermark=original.watermark).signals, original.signals)

    def test_rejects_non_utc_cutoff_and_future_watermark(self):
        with self.assertRaises(ValueError):
            scan_market(self.store, [], NOW.replace(tzinfo=None))
        with self.assertRaises(ValueError):
            scan_market(self.store, ["btc"], self.cutoff, watermark=151)
