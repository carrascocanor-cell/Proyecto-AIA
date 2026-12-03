import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

from investment_agent.market_data.models import (
    AdjustmentType, AssetClass, BarStatus, Instrument, OHLCVBar, SessionCloseConvention,
)
from investment_agent.market_data.storage import (
    BatchPayload, MarketDataStorage, _SCHEMA, _parse_date, _parse_utc, _payload,
    _payload_hash, _utc, canonical_decimal,
)


DAY = datetime(2025, 1, 1, tzinfo=timezone.utc)
NOW = DAY + timedelta(days=10)
TICK = timedelta(microseconds=1)
INSTRUMENT = Instrument("btc-usd", AssetClass.CRYPTOCURRENCY, "spot", "test",
                        "BTCUSD", "USD", "24/7", "UTC",
                        SessionCloseConvention.UTC_INTERVAL_BOUNDARY, "btc")


def candle(day=0, close="2", **changes):
    start = DAY + timedelta(days=day)
    bar = OHLCVBar("btc-usd", "1d", start, start + timedelta(days=1), start.date(),
                   Decimal("2"), Decimal("3"), Decimal("1"), Decimal(close),
                   Decimal("0"), "BTC", BarStatus.CLOSED, AdjustmentType.RAW,
                   "test", "feed")
    return replace(bar, **changes)


class EncodingTests(unittest.TestCase):
    def test_exact_decimal_and_signed_zero_under_low_precision(self):
        for text, expected in (
            ("-0E-500", "0"), ("1.2300", "1.23e+0"), ("-100", "-1e+2"),
            ("1000", "1e+3"), ("0.00120", "1.2e-3"),
            ("7e-500000", "7e-500000"), ("1E+500000", "1e+500000"),
            ("123456789012345678901234567890123.4500", "1.2345678901234567890123456789012345e+32"),
        ):
            with self.subTest(text=text), localcontext() as context:
                context.prec = 2
                encoded = canonical_decimal(Decimal(text))
                self.assertEqual(encoded, expected)
                self.assertEqual(Decimal(encoded), Decimal(text))

    def test_refuses_non_finite_or_non_decimal(self):
        for value in (Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), 1.2):
            with self.subTest(value=value), self.assertRaises(ValueError):
                canonical_decimal(value)

    def test_hash_canonical_fields(self):
        baseline = _payload("one", candle())
        self.assertEqual(_payload_hash(baseline), _payload_hash(
            _payload("one", candle(close="2.00", volume=Decimal("-0.000")))
        ))
        for field in baseline:
            with self.subTest(field=field):
                self.assertNotEqual(_payload_hash(baseline),
                                    _payload_hash(dict(baseline, **{field: "different"})))

    def test_python_rejects_noncanonical_or_impossible_dates(self):
        for text in ("2025-02-29T00:00:00.000000Z", "2024-02-29T24:00:00.000000Z",
                     "2024-02-29T00:00:00Z", "2024-02-29T00:00:00.000000+00:00"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _parse_utc(text)
        for text in ("2025-02-29", "20240229", "2024-02-29 "):
            with self.subTest(text=text), self.assertRaises(ValueError):
                _parse_date(text)
        self.assertEqual(_parse_date("2024-02-29").isoformat(), "2024-02-29")


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "market.sqlite3"
        self.now = NOW
        self.store = self.enterContext(MarketDataStorage(self.path, clock=lambda: self.now))
        self.db = self.store._db
        self.register()

    def register(self, series="one", source_id="primary", instrument=INSTRUMENT):
        self.store.register_series(series, source_id, instrument, source="feed",
                                   interval="1d", adjustment_type=AdjustmentType.RAW,
                                   volume_unit="BTC")

    def batch(self, batch_id, start=NOW):
        self.db.execute("""
            INSERT INTO ingestion_batches(batch_id, series_id, status, started_at_utc)
            VALUES (?, 'one', 'started', ?)
        """, (batch_id, _utc(start)))

    def raw_bar(self, batch, *, day=0, when=NOW, **overrides):
        payload = _payload("one", candle(day))
        del payload["format"], payload["interval"], payload["adjustment_type"], payload["volume_unit"]
        payload.update(ingestion_batch_id=batch, ingested_at_utc=_utc(when), hash_version=1,
                       payload_sha256="0" * 64, revision_no=1)
        payload.update(overrides)
        columns = ", ".join(payload)
        parameters = ", ".join(f":{key}" for key in payload)
        self.db.execute(f"INSERT INTO bar_versions ({columns}) VALUES ({parameters})", payload)

    def finish(self, batch, *, status="succeeded", completed=NOW, inserted=0, revised=0):
        self.db.execute("""
            UPDATE ingestion_batches SET status=?, completed_at_utc=?,
                rows_received=?, rows_inserted=?, rows_revised=?, error_type=?
            WHERE batch_id=?
        """, (status, _utc(completed), inserted + revised, inserted, revised,
              None if status == "succeeded" else "Aborted", batch))

    def test_schema_matches_design_and_enables_integrity_settings(self):
        design = Path(__file__).resolve().parents[1] / "docs/design/v0.4.2-storage.md"
        self.assertEqual(design.read_text(encoding="utf-8").split("\x60\x60\x60sql\n")[1]
                         .split("\x60\x60\x60")[0].strip(), _SCHEMA.strip())
        for pragma in ("foreign_keys", "recursive_triggers", "user_version"):
            self.assertEqual(self.db.execute(f"PRAGMA {pragma}").fetchone()[0], 1)
        tables = self.db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()
        self.assertEqual({row[0] for row in tables} - {"sqlite_sequence"},
                         {"assets", "instruments", "data_sources", "series",
                          "ingestion_batches", "bar_versions"})

    def test_identity_conflicts_case_sensitivity_and_binary_sources(self):
        self.register()
        with self.assertRaises(ValueError):
            self.register(instrument=replace(INSTRUMENT, timezone="Etc/UTC"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.register(series="duplicate")
        for asset_id in ("solana:AbC", "solana:ABC"):
            self.register(asset_id, asset_id, replace(INSTRUMENT, instrument_id=asset_id,
                          asset_id=asset_id, asset_class=AssetClass.SOLANA_TOKEN))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM assets").fetchone()[0], 3)

    def test_sql_rejects_update_delete_replace_and_missing_identity(self):
        for table, field in (("assets", "asset_id"), ("instruments", "instrument_id"),
                             ("data_sources", "source_id"), ("series", "series_id")):
            for statement in (
                f"UPDATE {table} SET {field} = {field}", f"DELETE FROM {table}",
                f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    self.db.execute(statement)
        for asset_id in (None, "", " btc"):
            with self.subTest(asset_id=asset_id), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("INSERT INTO assets VALUES (?, 'equity')", (asset_id,))

    def test_provider_and_quote_are_separate(self):
        self.register("other", "secondary", replace(INSTRUMENT, provider="Test"))
        self.register("eur", "third", replace(INSTRUMENT, instrument_id="btc-eur", quote_currency="EUR"))
        self.store.ingest("one", [candle()])
        self.store.ingest("other", [candle(close="3", provider="Test")])
        self.store.ingest("eur", [candle(close="1", instrument_id="btc-eur")])
        with self.store.snapshot() as mark:
            self.assertEqual([self.store.load_series_as_of_version(s, mark)[0].bar.close
                              for s in ("one", "other", "eur")], [2, 3, 1])
        with self.assertRaises(ValueError):
            self.store.ingest("one", [candle(instrument_id="btc-eur")])

    def test_decimal_round_trip_and_revision_recurrence(self):
        original = candle(low=Decimal("1e-50000"),
                          open=Decimal("1.23456789012345678901234567890123456789"))
        first = self.store.ingest("one", [original])
        mark = self.store.capture_watermark()
        self.assertEqual(first.rows_inserted, 1)
        duplicate = self.store.ingest("one", [replace(original, close=Decimal("2.00"))])
        self.assertEqual(duplicate.rows_unchanged, 1)
        self.assertEqual(mark, self.store.capture_watermark())
        second = self.store.ingest("one", [replace(original, close=Decimal("3"))])
        third = self.store.ingest("one", [original])
        self.assertEqual((second.rows_revised, third.rows_revised), (1, 1))
        versions = [self.store.load_series_as_of_version("one", cutoff)[0]
                    for cutoff in range(mark, mark + 3)]
        self.assertEqual([v.bar.close for v in versions], [2, 3, 2])
        self.assertEqual([v.revision_no for v in versions], [1, 2, 3])
        self.assertEqual([v.supersedes_version_id for v in versions], [None, mark, mark + 1])
        self.assertEqual(versions[-1].bar, original)
        self.assertEqual(versions[0].payload_sha256, versions[-1].payload_sha256)

    def test_cutoff_filters_before_ranking(self):
        self.assertEqual(self.store.capture_watermark(), 0)
        self.assertEqual(self.store.load_series_as_of_version("one", 0), [])
        self.store.ingest("one", [candle()])
        self.assertEqual(self.store.load_series_as_of_time("one", NOW - TICK), [])
        self.store.ingest("one", [candle(close="3", available_at_utc=NOW + timedelta(days=1))])
        self.assertEqual(self.store.load_series_as_of_time("one", NOW + TICK)[0].bar.close, 2)
        self.assertEqual(self.store.load_series_as_of_time("one", NOW + timedelta(days=1))[0].bar.close, 3)
        self.assertEqual(self.store.load_series_as_of_version("one", 2)[0].bar.close, 3)

    def test_time_cutoff_excludes_revision_until_its_batch_completes(self):
        self.store.ingest("one", [candle()])
        ingested = NOW + TICK
        completed = ingested + timedelta(seconds=1)
        with patch.object(self.store, "_clock", side_effect=[NOW, ingested, completed]):
            self.store.ingest("one", [candle(close="3"), candle(day=1)])

        before = self.store.load_series_as_of_time("one", completed - TICK)
        self.assertEqual([item.bar.close for item in before], [Decimal("2")])
        at_completion = self.store.load_series_as_of_time("one", completed)
        self.assertEqual([item.bar.close for item in at_completion], [Decimal("3"), Decimal("2")])

    def test_atomic_snapshot_across_connections_and_series(self):
        with MarketDataStorage(self.path, clock=lambda: self.now) as writer:
            self.register("other", "secondary", replace(INSTRUMENT, provider="other"))
            self.store.ingest("one", [candle()])
            self.store.ingest("other", [candle(provider="other")])
            with self.store.snapshot() as mark:
                self.assertEqual(mark, 2)
                writer.ingest("one", [candle(close="3"), candle(day=1)])
                writer.ingest("other", [candle(close="3", provider="other")])
                self.assertEqual(self.store.capture_watermark(), 2)
                self.assertEqual(self.store.load_series_as_of_version("one", mark + 10)[0].bar.close, 2)
            self.assertEqual(self.store.capture_watermark(), 5)
            self.assertEqual(len(self.store.load_series_as_of_version("one", 5)), 2)
            self.assertEqual(self.store.load_series_as_of_version("other", mark)[0].bar.close, 2)

    def test_clock_regression_and_same_batch_timestamp(self):
        self.store.ingest("one", [candle()])
        self.now = NOW - timedelta(hours=4)
        self.store.ingest("one", [candle(close="3"), candle(day=1)])
        bars = self.store.load_series_as_of_version("one", self.store.capture_watermark())
        self.assertEqual([bar.ingested_at_utc for bar in bars], [NOW + TICK] * 2)
        self.assertEqual(self.store.load_series_as_of_time("one", NOW)[0].bar.close, 2)

    def test_source_metadata_and_incomplete_duplicates_and_interval(self):
        for bars in ([candle(status=BarStatus.INCOMPLETE)], [candle(source="other")],
                     [candle(provider="Test")], [candle(), candle()],
                     [candle(volume_unit="bTC")], [candle(adjustment_type=AdjustmentType.SPLIT_ADJUSTED)],
                     [candle(interval="1h", end_utc=DAY + timedelta(hours=1))]):
            with self.subTest(bars=bars), self.assertRaises(ValueError):
                self.store.ingest("one", bars)
        self.assertEqual(self.store.capture_watermark(), 0)
        self.assertEqual(self.db.execute("""
            SELECT COUNT(*) FROM ingestion_batches WHERE status='failed'
        """).fetchone()[0], 7)

    def test_correction_validates_neighbor_for_local_session(self):
        local = replace(INSTRUMENT, session_close_convention=SessionCloseConvention.LOCAL_EXCHANGE_CLOSE)
        self.register(
            "local", "local", replace(local, instrument_id="local", market="local"))
        first = candle(instrument_id="local", end_utc=DAY + timedelta(hours=12))
        next_bar = candle(instrument_id="local", start_utc=DAY + timedelta(hours=13),
                          end_utc=DAY + timedelta(days=1, hours=12),
                          session_date=(DAY + timedelta(days=1)).date())
        self.store.ingest("local", [first, next_bar])
        with self.assertRaisesRegex(ValueError, "solapan"):
            self.store.ingest("local", [replace(first, end_utc=next_bar.start_utc + TICK)])
        self.assertEqual(self.store.capture_watermark(), 2)

    def test_mid_batch_failure_rolls_back_but_records_attempt_and_provenance(self):
        before = self.store.capture_watermark()
        insert = self.store._insert_bar

        def fail_second(*args):
            if args[3]["bar_start_utc"] == _utc(DAY + timedelta(days=1)):
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM bar_versions").fetchone()[0], 1)
                raise RuntimeError("secret example")
            insert(*args)

        producer = lambda: BatchPayload([candle(), candle(day=1)], NOW, "feed", "f" * 64)
        with patch.object(self.store, "_insert_bar", side_effect=fail_second), self.assertRaises(RuntimeError):
            self.store.ingest("one", producer, batch_id="failed")
        self.assertEqual(self.store.capture_watermark(), before)
        row = self.db.execute("SELECT * FROM ingestion_batches WHERE batch_id='failed'").fetchone()
        self.assertEqual((row["status"], row["rows_received"], row["rows_inserted"], row["error_type"]),
                         ("failed", 2, 0, "RuntimeError"))
        self.assertEqual((row["source_reference"], row["raw_payload_sha256"]), ("feed", "f" * 64))
        self.assertIsNone(row["error_message"])

    def test_empty_batch_and_abandonment(self):
        self.assertEqual(self.store.ingest("one", []).rows_received, 0)
        self.batch("crashed")
        self.store.abandon_batch("crashed")
        with self.assertRaises(ValueError):
            self.store.abandon_batch("crashed")
        self.assertEqual(self.db.execute("""
            SELECT status FROM ingestion_batches WHERE batch_id='crashed'
        """).fetchone()[0], "abandoned")

    def test_backup_restore_and_reject_existing_destination(self):
        self.store.ingest("one", [candle()])
        self.store.ingest("one", [candle(close="3")])
        destination = self.path.with_name("copy.sqlite3")
        self.store.check_integrity()
        self.store.backup(destination)
        with self.assertRaises(FileExistsError):
            self.store.backup(destination)
        with MarketDataStorage(destination) as restored:
            restored.check_integrity()
            for mark in range(3):
                self.assertEqual(restored.load_series_as_of_version("one", mark),
                                 self.store.load_series_as_of_version("one", mark))

    def test_sql_rejects_terminal_insert_replacement_mutation_and_wrong_counts(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("""
                INSERT INTO ingestion_batches(batch_id,series_id,status,started_at_utc,completed_at_utc)
                VALUES ('direct','one','succeeded',?,?)
            """, (_utc(NOW), _utc(NOW)))
        self.batch("pending")
        for field, value in (("batch_id", "new"), ("series_id", "other"),
                             ("started_at_utc", _utc(NOW - TICK))):
            with self.subTest(field=field), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(f"""
                    UPDATE ingestion_batches SET status='succeeded', completed_at_utc=?, {field}=?
                    WHERE batch_id='pending'
                """, (_utc(NOW), value))
        self.db.execute("BEGIN")
        try:
            self.raw_bar("pending")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "counts"):
                self.finish("pending", revised=1)
            for status in ("failed", "abandoned"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "retain bars"):
                    self.finish("pending", status=status)
            self.finish("pending", inserted=1)
            self.db.commit()
        finally:
            self.db.rollback()
        for sql in ("DELETE FROM ingestion_batches", "UPDATE ingestion_batches SET status='failed'",
                    "INSERT OR REPLACE INTO ingestion_batches(batch_id,series_id,status,started_at_utc)"
                    " VALUES ('pending','one','started',?)"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(sql, (_utc(NOW),) if "?" in sql else ())

    def test_sql_defers_batch_foreign_key_and_queries_exclude_pending(self):
        self.batch("pending")
        self.db.execute("BEGIN")
        try:
            self.raw_bar("pending")
            self.assertEqual(self.store.load_series_as_of_version("one", 10), [])
            self.assertEqual(self.store.load_series_as_of_time("one", NOW), [])
            with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
                self.db.commit()
            self.assertEqual(self.store.capture_watermark(), 1)
        finally:
            self.db.rollback()
        self.assertEqual(self.store.capture_watermark(), 0)

    def test_sql_rejects_calendar_and_batch_chronology_errors(self):
        self.batch("pending")
        for bad in ("2025-02-29T00:00:00.000000Z", "2025-01-02T24:00:00.000000Z",
                    "2025-01-02T00:00:60.000000Z", "2025-01-02T00:00:00Z",
                    "2025-01-02T00:00:00.000000Z "):
            with self.subTest(bad=bad), self.assertRaises(sqlite3.IntegrityError):
                self.raw_bar("pending", bar_end_utc=bad)
        for field, value in (("session_date", "2025-02-29"), ("session_date", "20250101"),
                             ("provider_published_at_utc", _utc(DAY))):
            with self.subTest(field=field, value=value), self.assertRaises(sqlite3.IntegrityError):
                self.raw_bar("pending", **{field: value})
        with self.assertRaises(sqlite3.IntegrityError):
            self.finish("pending", completed=NOW - TICK)
        for received in (NOW - TICK, NOW + TICK):
            with self.subTest(received=received), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute("""
                    UPDATE ingestion_batches SET status='succeeded', completed_at_utc=?,
                        received_at_utc=? WHERE batch_id='pending'
                """, (_utc(NOW), _utc(received)))
        self.db.execute("BEGIN")
        try:
            self.raw_bar("pending", when=NOW + TICK)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "completion"):
                self.finish("pending", inserted=1)
        finally:
            self.db.rollback()

    def test_sql_rejects_bad_revision_times_and_backward_watermark(self):
        self.batch("pending", NOW + TICK)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "start"):
            self.raw_bar("pending")
        self.store.ingest("one", [candle()])
        self.db.execute("BEGIN")
        try:
            for kwargs in ({"when": NOW}, {"when": NOW + 2*TICK, "bar_version_id": 0},
                           {"when": NOW + 2*TICK, "revision_no": 3, "supersedes_version_id": 1}):
                with self.subTest(kwargs=kwargs), self.assertRaises(sqlite3.IntegrityError):
                    self.raw_bar("pending", day=1, **kwargs)
            self.raw_bar("pending", day=1, when=NOW + 2*TICK)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "share"):
                self.raw_bar("pending", day=2, when=NOW + 3*TICK)
            self.raw_bar("pending", day=2, when=NOW + 2*TICK)
            for sql in ("UPDATE bar_versions SET revision_no=2", "DELETE FROM bar_versions"):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.db.execute(sql)
            self.finish("pending", completed=NOW + 2*TICK, inserted=2)
            self.db.commit()
        finally:
            self.db.rollback()

    def test_sql_refuses_provenance_rewrite_and_allows_initial_completion(self):
        self.db.execute("""
            INSERT INTO ingestion_batches(batch_id,series_id,status,started_at_utc,
                source_reference, raw_payload_sha256, received_at_utc)
            VALUES ('fixed','one','started',?,'ref',?,?)
        """, (_utc(NOW), "a" * 64, _utc(NOW)))
        for field, value in (("source_reference", "new"), ("raw_payload_sha256", "b" * 64),
                             ("received_at_utc", _utc(NOW + TICK))):
            with self.subTest(field=field), self.assertRaisesRegex(sqlite3.IntegrityError, "provenance"):
                self.db.execute(f"""
                    UPDATE ingestion_batches SET status='succeeded', completed_at_utc=?, {field}=?
                    WHERE batch_id='fixed'
                """, (_utc(NOW + TICK), value))
        self.finish("fixed")
        self.batch("empty")
        self.db.execute("""
            UPDATE ingestion_batches SET status='succeeded', completed_at_utc=?,
                source_reference='new', raw_payload_sha256=?, received_at_utc=?
            WHERE batch_id='empty'
        """, (_utc(NOW), "b" * 64, _utc(NOW)))


    def test_sql_replacement_guards_with_recursive_triggers_disabled(self):
        self.store.ingest("one", [candle()], batch_id="original")
        with closing(sqlite3.connect(self.path)) as raw:
            raw.execute("PRAGMA foreign_keys = ON")
            raw.execute("PRAGMA recursive_triggers = OFF")
            for table in ("assets", "instruments", "data_sources", "series"):
                with self.subTest(table=table), self.assertRaisesRegex(sqlite3.IntegrityError, "replace"):
                    raw.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute("""
                    INSERT OR REPLACE INTO ingestion_batches(batch_id,series_id,status,started_at_utc)
                    VALUES ('original', 'one', 'started', ?)
                """, (_utc(NOW),))
        self.assertEqual(self.store.capture_watermark(), 1)

    def test_sql_rejects_reuse_of_existing_id_and_insertion_into_watermark_gap(self):
        for batch in ("first", "third"):
            self.batch(batch)
        with self.store._transaction("BEGIN IMMEDIATE"):
            self.raw_bar("first", bar_version_id=1)
            self.finish("first", inserted=1)
            self.raw_bar("third", day=1, when=NOW + TICK, bar_version_id=3)
            self.finish("third", completed=NOW + TICK, inserted=1)
        self.batch("try")
        with self.store._transaction("BEGIN IMMEDIATE"):
            for bad_id, message in ((1, "replace"), (2, "watermark")):
                with self.subTest(bar_version_id=bad_id), self.assertRaisesRegex(sqlite3.IntegrityError, message):
                    self.raw_bar("try", day=2, when=NOW + 2*TICK, bar_version_id=bad_id)
        self.assertEqual(len(self.store.load_series_as_of_version("one", 3)), 2)

    def test_schema_refuses_unrelated_or_future_database(self):
        for name, setup in (("future", "PRAGMA user_version=2"),
                            ("unversioned", "CREATE TABLE unrelated(id INTEGER)")):
            path = self.path.with_name(name)
            with closing(sqlite3.connect(path, isolation_level=None)) as raw:
                raw.execute(setup)
            with self.subTest(name=name), self.assertRaises(ValueError):
                MarketDataStorage(path)

    def test_registered_source_and_instrument_match_for_raw_sql(self):
        self.register("other", "secondary", replace(INSTRUMENT, provider="other"))
        self.batch("pending")
        with self.store._transaction("BEGIN IMMEDIATE"):
            with self.assertRaises(sqlite3.IntegrityError):
                self.raw_bar("pending", series_id="other")

    def test_not_yet_closed_market_time_is_rejected(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.ingest("one", [candle(day=10)], batch_id="future")
        self.assertEqual(self.store.capture_watermark(), 0)
        self.assertEqual(self.db.execute("""
            SELECT status FROM ingestion_batches WHERE batch_id='future'
        """).fetchone()[0], "failed")
