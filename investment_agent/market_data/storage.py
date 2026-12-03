"""SQLite storage for immutable OHLCV history and repeatable reads."""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from .models import (
    AdjustmentType, AssetClass, BarStatus, Instrument, OHLCVBar,
    SessionCloseConvention, _require_text, _require_utc_datetime, validate_bar_sequence,
)


SCHEMA_VERSION = 1
HASH_VERSION = 1
DEFAULT_DATABASE = Path("data/market_data.sqlite3")

_SCHEMA = """
CREATE TABLE assets (
    asset_id TEXT COLLATE BINARY NOT NULL PRIMARY KEY
        CHECK (length(asset_id) > 0 AND asset_id = trim(asset_id)),
    asset_class TEXT NOT NULL CHECK (
        asset_class IN ('cryptocurrency', 'equity', 'etf', 'index', 'solana_token')
    )
);

CREATE TABLE instruments (
    instrument_id TEXT COLLATE BINARY NOT NULL PRIMARY KEY
        CHECK (length(instrument_id) > 0 AND instrument_id = trim(instrument_id)),
    asset_id TEXT COLLATE BINARY NOT NULL
        REFERENCES assets(asset_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    market TEXT COLLATE BINARY NOT NULL
        CHECK (length(market) > 0 AND market = trim(market)),
    quote_currency TEXT COLLATE BINARY NOT NULL
        CHECK (
            length(quote_currency) BETWEEN 2 AND 16
            AND quote_currency = upper(quote_currency)
            AND quote_currency = trim(quote_currency)
        ),
    trading_calendar TEXT COLLATE BINARY NOT NULL
        CHECK (length(trading_calendar) > 0 AND trading_calendar = trim(trading_calendar)),
    timezone TEXT COLLATE BINARY NOT NULL
        CHECK (length(timezone) > 0 AND timezone = trim(timezone)),
    session_close_convention TEXT NOT NULL CHECK (
        session_close_convention IN (
            'utc_interval_boundary', 'local_exchange_close'
        )
    ),
    UNIQUE (asset_id, market, quote_currency)
);

CREATE TABLE data_sources (
    source_id TEXT COLLATE BINARY NOT NULL PRIMARY KEY
        CHECK (length(source_id) > 0 AND source_id = trim(source_id)),
    instrument_id TEXT COLLATE BINARY NOT NULL
        REFERENCES instruments(instrument_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    provider TEXT COLLATE BINARY NOT NULL
        CHECK (length(provider) > 0 AND provider = trim(provider)),
    provider_symbol TEXT COLLATE BINARY NOT NULL
        CHECK (length(provider_symbol) > 0 AND provider_symbol = trim(provider_symbol)),
    source_name TEXT COLLATE BINARY NOT NULL
        CHECK (length(source_name) > 0 AND source_name = trim(source_name)),
    UNIQUE (instrument_id, provider, provider_symbol, source_name)
);

CREATE TABLE series (
    series_id TEXT COLLATE BINARY NOT NULL PRIMARY KEY
        CHECK (length(series_id) > 0 AND series_id = trim(series_id)),
    source_id TEXT COLLATE BINARY NOT NULL
        REFERENCES data_sources(source_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    interval TEXT NOT NULL CHECK (interval IN ('1m', '1h', '1d')),
    adjustment_type TEXT NOT NULL CHECK (
        adjustment_type IN (
            'raw', 'split_adjusted', 'split_and_dividend_adjusted',
            'total_return_adjusted'
        )
    ),
    volume_unit TEXT COLLATE BINARY
        CHECK (volume_unit IS NULL OR
               (length(volume_unit) > 0 AND volume_unit = trim(volume_unit)))
);

CREATE UNIQUE INDEX uq_series_definition
    ON series(source_id, interval, adjustment_type, COALESCE(volume_unit, ''));

CREATE TABLE ingestion_batches (
    batch_id TEXT COLLATE BINARY NOT NULL PRIMARY KEY
        CHECK (length(batch_id) > 0 AND batch_id = trim(batch_id)),
    series_id TEXT COLLATE BINARY NOT NULL
        REFERENCES series(series_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (
        status IN ('started', 'succeeded', 'failed', 'abandoned')
    ),
    started_at_utc TEXT NOT NULL CHECK (
        length(started_at_utc) = 27
        AND substr(started_at_utc, 1, 4) <> '0000'
        AND date(substr(started_at_utc, 1, 10), '+0 days') IS substr(started_at_utc, 1, 10)
        AND substr(started_at_utc, 12, 2) <= '23'
        AND substr(started_at_utc, 15, 2) <= '59'
        AND substr(started_at_utc, 18, 2) <= '59'
        AND started_at_utc GLOB
            '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    received_at_utc TEXT CHECK (
        received_at_utc IS NULL OR (
            length(received_at_utc) = 27
            AND substr(received_at_utc, 1, 4) <> '0000'
            AND date(substr(received_at_utc, 1, 10), '+0 days') IS substr(received_at_utc, 1, 10)
            AND substr(received_at_utc, 12, 2) <= '23'
            AND substr(received_at_utc, 15, 2) <= '59'
            AND substr(received_at_utc, 18, 2) <= '59'
            AND received_at_utc GLOB
                '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
        )
    ),
    completed_at_utc TEXT CHECK (
        completed_at_utc IS NULL OR (
            length(completed_at_utc) = 27
            AND substr(completed_at_utc, 1, 4) <> '0000'
            AND date(substr(completed_at_utc, 1, 10), '+0 days') IS substr(completed_at_utc, 1, 10)
            AND substr(completed_at_utc, 12, 2) <= '23'
            AND substr(completed_at_utc, 15, 2) <= '59'
            AND substr(completed_at_utc, 18, 2) <= '59'
            AND completed_at_utc GLOB
                '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
        )
    ),
    source_reference TEXT COLLATE BINARY
        CHECK (source_reference IS NULL OR
               (length(source_reference) > 0 AND source_reference = trim(source_reference))),
    raw_payload_sha256 TEXT CHECK (
        raw_payload_sha256 IS NULL OR
        (length(raw_payload_sha256) = 64
         AND raw_payload_sha256 NOT GLOB '*[^0-9a-f]*')
    ),
    rows_received INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rows_received) = 'integer' AND rows_received >= 0),
    rows_inserted INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rows_inserted) = 'integer' AND rows_inserted >= 0),
    rows_revised INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rows_revised) = 'integer' AND rows_revised >= 0),
    rows_unchanged INTEGER NOT NULL DEFAULT 0 CHECK (typeof(rows_unchanged) = 'integer' AND rows_unchanged >= 0),
    error_type TEXT
        CHECK (error_type IS NULL OR
               (length(error_type) > 0 AND error_type = trim(error_type))),
    error_message TEXT,
    CHECK (rows_inserted + rows_revised + rows_unchanged <= rows_received),
    CHECK (
        status <> 'succeeded'
        OR rows_inserted + rows_revised + rows_unchanged = rows_received
    ),
    CHECK (
        status NOT IN ('failed', 'abandoned')
        OR (rows_inserted = 0 AND rows_revised = 0 AND rows_unchanged = 0)
    ),
    CHECK (
        (status = 'started'
         AND completed_at_utc IS NULL
         AND error_type IS NULL
         AND error_message IS NULL)
        OR
        (status = 'succeeded'
         AND completed_at_utc IS NOT NULL
         AND error_type IS NULL
         AND error_message IS NULL)
        OR
        (status IN ('failed', 'abandoned')
         AND completed_at_utc IS NOT NULL
         AND error_type IS NOT NULL)
    ),
    CHECK (received_at_utc IS NULL OR received_at_utc >= started_at_utc),
    CHECK (completed_at_utc IS NULL OR completed_at_utc >= started_at_utc),
    CHECK (completed_at_utc IS NULL OR received_at_utc IS NULL
           OR completed_at_utc >= received_at_utc),
    UNIQUE (batch_id, status)
);

CREATE TABLE bar_versions (
    bar_version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id TEXT COLLATE BINARY NOT NULL
        REFERENCES series(series_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    bar_start_utc TEXT NOT NULL CHECK (
        length(bar_start_utc) = 27
        AND substr(bar_start_utc, 1, 4) <> '0000'
        AND date(substr(bar_start_utc, 1, 10), '+0 days') IS substr(bar_start_utc, 1, 10)
        AND substr(bar_start_utc, 12, 2) <= '23'
        AND substr(bar_start_utc, 15, 2) <= '59'
        AND substr(bar_start_utc, 18, 2) <= '59'
        AND bar_start_utc GLOB
            '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    bar_end_utc TEXT NOT NULL CHECK (
        length(bar_end_utc) = 27
        AND substr(bar_end_utc, 1, 4) <> '0000'
        AND date(substr(bar_end_utc, 1, 10), '+0 days') IS substr(bar_end_utc, 1, 10)
        AND substr(bar_end_utc, 12, 2) <= '23'
        AND substr(bar_end_utc, 15, 2) <= '59'
        AND substr(bar_end_utc, 18, 2) <= '59'
        AND bar_end_utc GLOB
            '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    session_date TEXT CHECK (
        session_date IS NULL OR (
            length(session_date) = 10
            AND substr(session_date, 1, 4) <> '0000'
            AND date(session_date, '+0 days') IS session_date
            AND session_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
        )
    ),
    open_price TEXT NOT NULL CHECK ((typeof(open_price) = 'text' AND length(open_price) > 0)),
    high_price TEXT NOT NULL CHECK ((typeof(high_price) = 'text' AND length(high_price) > 0)),
    low_price TEXT NOT NULL CHECK ((typeof(low_price) = 'text' AND length(low_price) > 0)),
    close_price TEXT NOT NULL CHECK ((typeof(close_price) = 'text' AND length(close_price) > 0)),
    volume TEXT CHECK (volume IS NULL OR (typeof(volume) = 'text' AND length(volume) > 0)),
    status TEXT NOT NULL CHECK (status = 'closed'),
    provider_published_at_utc TEXT CHECK (
        provider_published_at_utc IS NULL OR (
            length(provider_published_at_utc) = 27
            AND substr(provider_published_at_utc, 1, 4) <> '0000'
            AND date(substr(provider_published_at_utc, 1, 10), '+0 days') IS substr(provider_published_at_utc, 1, 10)
            AND substr(provider_published_at_utc, 12, 2) <= '23'
            AND substr(provider_published_at_utc, 15, 2) <= '59'
            AND substr(provider_published_at_utc, 18, 2) <= '59'
            AND provider_published_at_utc GLOB
                '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
        )
    ),
    ingested_at_utc TEXT NOT NULL CHECK (
        length(ingested_at_utc) = 27
        AND substr(ingested_at_utc, 1, 4) <> '0000'
        AND date(substr(ingested_at_utc, 1, 10), '+0 days') IS substr(ingested_at_utc, 1, 10)
        AND substr(ingested_at_utc, 12, 2) <= '23'
        AND substr(ingested_at_utc, 15, 2) <= '59'
        AND substr(ingested_at_utc, 18, 2) <= '59'
        AND ingested_at_utc GLOB
            '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9].[0-9][0-9][0-9][0-9][0-9][0-9]Z'
    ),
    hash_version INTEGER NOT NULL CHECK (typeof(hash_version) = 'integer' AND hash_version > 0),
    payload_sha256 TEXT NOT NULL CHECK (
        length(payload_sha256) = 64
        AND payload_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    revision_no INTEGER NOT NULL CHECK (typeof(revision_no) = 'integer' AND revision_no >= 1),
    supersedes_version_id INTEGER UNIQUE
        REFERENCES bar_versions(bar_version_id) ON UPDATE RESTRICT ON DELETE RESTRICT,
    ingestion_batch_id TEXT COLLATE BINARY NOT NULL
        CHECK (length(ingestion_batch_id) > 0 AND ingestion_batch_id = trim(ingestion_batch_id)),
    batch_commit_state TEXT NOT NULL DEFAULT 'succeeded'
        CHECK (batch_commit_state = 'succeeded'),
    CHECK (bar_start_utc < bar_end_utc),
    CHECK (bar_end_utc <= ingested_at_utc),
    CHECK (provider_published_at_utc IS NULL OR bar_end_utc <= provider_published_at_utc),
    CHECK (
        (revision_no = 1 AND supersedes_version_id IS NULL)
        OR (revision_no > 1 AND supersedes_version_id IS NOT NULL)
    ),
    UNIQUE (series_id, bar_start_utc, revision_no),
    UNIQUE (ingestion_batch_id, series_id, bar_start_utc),
    FOREIGN KEY (ingestion_batch_id, batch_commit_state)
        REFERENCES ingestion_batches(batch_id, status)
        ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX ix_bars_series_start_ingested_order
    ON bar_versions(series_id, bar_start_utc, ingested_at_utc, bar_version_id DESC);

CREATE INDEX ix_bars_series_ingested
    ON bar_versions(series_id, ingested_at_utc, bar_start_utc);

CREATE INDEX ix_batches_series_started
    ON ingestion_batches(series_id, started_at_utc);

CREATE TRIGGER assets_must_be_immutable_update
BEFORE UPDATE ON assets
BEGIN
    SELECT RAISE(ABORT, 'asset identities are immutable');
END;

CREATE TRIGGER assets_must_be_immutable_delete
BEFORE DELETE ON assets
BEGIN
    SELECT RAISE(ABORT, 'asset identities are immutable');
END;

CREATE TRIGGER instruments_must_be_immutable_update
BEFORE UPDATE ON instruments
BEGIN
    SELECT RAISE(ABORT, 'instrument identities are immutable');
END;

CREATE TRIGGER instruments_must_be_immutable_delete
BEFORE DELETE ON instruments
BEGIN
    SELECT RAISE(ABORT, 'instrument identities are immutable');
END;

CREATE TRIGGER data_sources_must_be_immutable_update
BEFORE UPDATE ON data_sources
BEGIN
    SELECT RAISE(ABORT, 'data source identities are immutable');
END;

CREATE TRIGGER data_sources_must_be_immutable_delete
BEFORE DELETE ON data_sources
BEGIN
    SELECT RAISE(ABORT, 'data source identities are immutable');
END;

CREATE TRIGGER series_must_be_immutable_update
BEFORE UPDATE ON series
BEGIN
    SELECT RAISE(ABORT, 'series identities are immutable');
END;

CREATE TRIGGER series_must_be_immutable_delete
BEFORE DELETE ON series
BEGIN
    SELECT RAISE(ABORT, 'series identities are immutable');
END;

CREATE TRIGGER ingestion_batches_must_start
BEFORE INSERT ON ingestion_batches
WHEN NEW.status <> 'started'
BEGIN
    SELECT RAISE(ABORT, 'ingestion batches must start in started state');
END;

CREATE TRIGGER bar_versions_check_revision_chain
BEFORE INSERT ON bar_versions
WHEN
    (NEW.revision_no = 1 AND (
        NEW.supersedes_version_id IS NOT NULL
        OR EXISTS (
            SELECT 1 FROM bar_versions old
            WHERE old.series_id = NEW.series_id
              AND old.bar_start_utc = NEW.bar_start_utc
        )
    ))
    OR
    (NEW.revision_no > 1 AND NOT EXISTS (
        SELECT 1 FROM bar_versions previous
        WHERE previous.bar_version_id = NEW.supersedes_version_id
          AND previous.series_id = NEW.series_id
          AND previous.bar_start_utc = NEW.bar_start_utc
          AND previous.revision_no = NEW.revision_no - 1
    ))
BEGIN
    SELECT RAISE(ABORT, 'invalid bar revision chain');
END;

CREATE TRIGGER bar_versions_validate_ingest_time
BEFORE INSERT ON bar_versions
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM ingestion_batches batch
        WHERE batch.batch_id = NEW.ingestion_batch_id
          AND batch.series_id = NEW.series_id
          AND batch.status = 'started'
          AND NEW.ingested_at_utc >= batch.started_at_utc
    )
    THEN RAISE(ABORT, 'ingestion time precedes its batch start') END;

    SELECT CASE WHEN NEW.revision_no > 1 AND EXISTS (
        SELECT 1 FROM bar_versions predecessor
        WHERE predecessor.bar_version_id = NEW.supersedes_version_id
          AND NEW.ingested_at_utc < predecessor.ingested_at_utc
    )
    THEN RAISE(ABORT, 'revision ingestion time precedes its predecessor') END;

    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM bar_versions same_batch
        WHERE same_batch.ingestion_batch_id = NEW.ingestion_batch_id
          AND same_batch.ingested_at_utc <> NEW.ingested_at_utc
    )
    THEN RAISE(ABORT, 'all bars in a batch must share one ingestion time') END;

    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM bar_versions previous
        WHERE previous.series_id = NEW.series_id
          AND previous.ingestion_batch_id <> NEW.ingestion_batch_id
          AND previous.ingested_at_utc >= NEW.ingested_at_utc
    )
    THEN RAISE(ABORT, 'ingestion time must advance beyond prior batches in the series') END;
END;

CREATE TRIGGER bar_versions_advance_id
AFTER INSERT ON bar_versions
WHEN NEW.bar_version_id <= 0 OR EXISTS (
    SELECT 1 FROM bar_versions WHERE bar_version_id > NEW.bar_version_id
)
BEGIN
    SELECT RAISE(ABORT, 'bar version id must advance the global watermark');
END;

CREATE TRIGGER bar_versions_no_update
BEFORE UPDATE ON bar_versions
BEGIN
    SELECT RAISE(ABORT, 'bar versions are immutable');
END;

CREATE TRIGGER bar_versions_no_delete
BEFORE DELETE ON bar_versions
BEGIN
    SELECT RAISE(ABORT, 'bar versions are immutable');
END;

CREATE TRIGGER ingestion_batches_terminal_once
BEFORE UPDATE ON ingestion_batches
WHEN OLD.status <> 'started' OR NEW.status = 'started'
BEGIN
    SELECT RAISE(ABORT, 'ingestion batch is already terminal');
END;

CREATE TRIGGER ingestion_batches_validate_finalization
BEFORE UPDATE ON ingestion_batches
WHEN OLD.status = 'started'
 AND NEW.status IN ('succeeded', 'failed', 'abandoned')
BEGIN
    SELECT CASE WHEN
        NEW.batch_id IS NOT OLD.batch_id
        OR NEW.series_id IS NOT OLD.series_id
        OR NEW.started_at_utc IS NOT OLD.started_at_utc
    THEN RAISE(ABORT, 'batch identity and start time are immutable') END;

    SELECT CASE WHEN
        (OLD.source_reference IS NOT NULL
         AND NEW.source_reference IS NOT OLD.source_reference)
        OR (OLD.raw_payload_sha256 IS NOT NULL
            AND NEW.raw_payload_sha256 IS NOT OLD.raw_payload_sha256)
        OR (OLD.received_at_utc IS NOT NULL
            AND NEW.received_at_utc IS NOT OLD.received_at_utc)
    THEN RAISE(ABORT, 'batch provenance cannot be rewritten') END;

    SELECT CASE WHEN NEW.status IN ('failed', 'abandoned') AND EXISTS (
        SELECT 1 FROM bar_versions bar
        WHERE bar.ingestion_batch_id = OLD.batch_id
    )
    THEN RAISE(ABORT, 'failed or abandoned batches cannot retain bars') END;

    SELECT CASE WHEN NEW.status = 'succeeded' AND EXISTS (
        SELECT 1 FROM bar_versions bar
        WHERE bar.ingestion_batch_id = OLD.batch_id
          AND bar.ingested_at_utc > NEW.completed_at_utc
    )
    THEN RAISE(ABORT, 'batch completion precedes logical ingestion') END;

    SELECT CASE WHEN NEW.status = 'succeeded' AND (
        NEW.rows_inserted <> (
            SELECT COUNT(*) FROM bar_versions
            WHERE ingestion_batch_id = OLD.batch_id AND revision_no = 1
        )
        OR NEW.rows_revised <> (
            SELECT COUNT(*) FROM bar_versions
            WHERE ingestion_batch_id = OLD.batch_id AND revision_no > 1
        )
    )
    THEN RAISE(ABORT, 'successful batch counts must match inserted and revised versions') END;
END;

CREATE TRIGGER ingestion_batches_no_delete
BEFORE DELETE ON ingestion_batches
BEGIN
    SELECT RAISE(ABORT, 'ingestion batches are append-only');
END;

CREATE TRIGGER assets_reject_replacement
BEFORE INSERT ON assets
WHEN EXISTS (
    SELECT 1 FROM assets
    WHERE asset_id = NEW.asset_id
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing assets row');
END;

CREATE TRIGGER instruments_reject_replacement
BEFORE INSERT ON instruments
WHEN EXISTS (
    SELECT 1 FROM instruments
    WHERE instrument_id = NEW.instrument_id OR
          (asset_id = NEW.asset_id AND market = NEW.market
           AND quote_currency = NEW.quote_currency)
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing instruments row');
END;

CREATE TRIGGER data_sources_reject_replacement
BEFORE INSERT ON data_sources
WHEN EXISTS (
    SELECT 1 FROM data_sources
    WHERE source_id = NEW.source_id OR
          (instrument_id = NEW.instrument_id AND provider = NEW.provider
           AND provider_symbol = NEW.provider_symbol AND source_name = NEW.source_name)
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing data_sources row');
END;

CREATE TRIGGER series_reject_replacement
BEFORE INSERT ON series
WHEN EXISTS (
    SELECT 1 FROM series
    WHERE series_id = NEW.series_id OR
          (source_id = NEW.source_id AND interval = NEW.interval
           AND adjustment_type = NEW.adjustment_type AND volume_unit IS NEW.volume_unit)
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing series row');
END;

CREATE TRIGGER ingestion_batches_reject_replacement
BEFORE INSERT ON ingestion_batches
WHEN EXISTS (
    SELECT 1 FROM ingestion_batches
    WHERE batch_id = NEW.batch_id
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing ingestion_batches row');
END;

CREATE TRIGGER bar_versions_reject_replacement
BEFORE INSERT ON bar_versions
WHEN EXISTS (
    SELECT 1 FROM bar_versions
    WHERE bar_version_id = NEW.bar_version_id OR
          supersedes_version_id = NEW.supersedes_version_id OR
          (series_id = NEW.series_id AND bar_start_utc = NEW.bar_start_utc
           AND (revision_no = NEW.revision_no OR ingestion_batch_id = NEW.ingestion_batch_id))
)
BEGIN
    SELECT RAISE(ABORT, 'cannot replace an existing bar_versions row');
END;
"""

_SERIES = """
SELECT s.*, d.provider, d.provider_symbol, d.source_name, i.*, a.asset_class
FROM series s JOIN data_sources d USING (source_id)
JOIN instruments i ON i.instrument_id = d.instrument_id JOIN assets a USING (asset_id)
WHERE s.series_id = ?
"""

_AS_OF = """
WITH eligible AS (
    SELECT b.* FROM bar_versions b JOIN ingestion_batches batch
      ON batch.batch_id = b.ingestion_batch_id
    WHERE b.series_id = :series_id AND batch.status = 'succeeded' AND {cutoff}
), ranked AS (
    SELECT eligible.*, ROW_NUMBER() OVER (
        PARTITION BY bar_start_utc ORDER BY bar_version_id DESC
    ) AS revision_rank FROM eligible
)
SELECT * FROM ranked WHERE revision_rank = 1 ORDER BY bar_start_utc
"""
_BY_VERSION = _AS_OF.format(cutoff="b.bar_version_id <= :cutoff")
_BY_TIME = _AS_OF.format(cutoff="""b.ingested_at_utc <= :cutoff AND
    batch.completed_at_utc <= :cutoff AND
    b.bar_end_utc <= :cutoff AND
    b.bar_version_id <= :max_bar_version_id AND
    (b.provider_published_at_utc IS NULL OR b.provider_published_at_utc <= :cutoff)""")


def canonical_decimal(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Se requiere un Decimal finito.")
    sign, digits, exponent = value.as_tuple()
    coefficient = "".join(map(str, digits)).lstrip("0")
    if not coefficient:
        return "0"
    adjusted = exponent + len(coefficient) - 1
    coefficient = coefficient.rstrip("0")
    fraction = "." + coefficient[1:] if len(coefficient) > 1 else ""
    return f"{'-' if sign else ''}{coefficient[0]}{fraction}e{adjusted:+d}"


def _utc(value: datetime) -> str:
    _require_utc_datetime(value, "UTC")
    return value.isoformat(timespec="microseconds").removesuffix("+00:00") + "Z"


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    if _utc(parsed) != value:
        raise ValueError("Formato UTC no canónico.")
    return parsed


def _parse_date(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Formato de fecha no canónico.")
    return parsed


def _payload(series_id: str, bar: OHLCVBar) -> dict:
    return {
        "format": "bar-payload-v1",
        "series_id": series_id,
        "interval": bar.interval,
        "adjustment_type": bar.adjustment_type.value,
        "volume_unit": bar.volume_unit,
        "bar_start_utc": _utc(bar.start_utc),
        "bar_end_utc": _utc(bar.end_utc),
        "session_date": bar.session_date.isoformat() if bar.session_date else None,
        "open_price": canonical_decimal(bar.open),
        "high_price": canonical_decimal(bar.high),
        "low_price": canonical_decimal(bar.low),
        "close_price": canonical_decimal(bar.close),
        "volume": canonical_decimal(bar.volume) if bar.volume is not None else None,
        "status": bar.status.value,
        "provider_published_at_utc": _utc(bar.available_at_utc) if bar.available_at_utc else None,
    }


def _payload_hash(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BatchPayload:
    bars: Iterable[OHLCVBar]
    received_at_utc: datetime | None = None
    source_reference: str | None = None
    raw_payload_sha256: str | None = None


@dataclass(frozen=True)
class BatchResult:
    batch_id: str
    rows_received: int
    rows_inserted: int
    rows_revised: int
    rows_unchanged: int


@dataclass(frozen=True)
class StoredBar:
    bar: OHLCVBar
    bar_version_id: int
    revision_no: int
    supersedes_version_id: int | None
    ingestion_batch_id: str
    ingested_at_utc: datetime
    hash_version: int
    payload_sha256: str


def _reconstruct(series: sqlite3.Row, row: sqlite3.Row) -> StoredBar:
    bar = OHLCVBar(
        instrument_id=series["instrument_id"], interval=series["interval"],
        start_utc=_parse_utc(row["bar_start_utc"]), end_utc=_parse_utc(row["bar_end_utc"]),
        session_date=_parse_date(row["session_date"]) if row["session_date"] else None,
        open=Decimal(row["open_price"]), high=Decimal(row["high_price"]),
        low=Decimal(row["low_price"]), close=Decimal(row["close_price"]),
        volume=Decimal(row["volume"]) if row["volume"] is not None else None,
        volume_unit=series["volume_unit"], status=BarStatus(row["status"]),
        adjustment_type=AdjustmentType(series["adjustment_type"]),
        provider=series["provider"], source=series["source_name"],
        available_at_utc=(
            _parse_utc(row["provider_published_at_utc"])
            if row["provider_published_at_utc"] else None
        ),
    )
    return StoredBar(bar, row["bar_version_id"], row["revision_no"],
                     row["supersedes_version_id"], row["ingestion_batch_id"],
                     _parse_utc(row["ingested_at_utc"]), row["hash_version"],
                     row["payload_sha256"])


class MarketDataStorage:
    """One local connection per instance. Use as a context manager."""

    def __init__(
        self, path: str | Path = DEFAULT_DATABASE, *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._clock = clock
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA recursive_triggers = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            with self._transaction("BEGIN IMMEDIATE"):
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if self._db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                        raise ValueError("La base existente carece de versión de esquema.")
                    statement = ""
                    for line in _SCHEMA.splitlines(keepends=True):
                        statement += line
                        if sqlite3.complete_statement(statement):
                            self._db.execute(statement)
                            statement = ""
                    self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise ValueError(f"Versión de esquema no admitida: {version}.")
            self._db.execute("PRAGMA journal_mode = WAL")
        except BaseException:
            self._db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._db.close()

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[None]:
        self._db.execute(begin)
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def _register(self, table: str, values: tuple) -> None:
        placeholders = ", ".join("?" for _ in values)
        # All table/column names come from the schema, never from callers.
        key = {"assets": "asset_id", "instruments": "instrument_id",
               "data_sources": "source_id", "series": "series_id"}[table]
        row = self._db.execute(f"SELECT * FROM {table} WHERE {key} = ?", (values[0],)).fetchone()
        if row is None:
            self._db.execute(f"INSERT INTO {table} VALUES ({placeholders})", values)
        elif tuple(row) != values:
            raise ValueError(f"Identidad incompatible en {table}.")

    def register_series(
        self, series_id: str, source_id: str, instrument: Instrument, *,
        source: str, interval: str, adjustment_type: AdjustmentType,
        volume_unit: str | None = None,
    ) -> None:
        for field, value in (("series_id", series_id), ("source_id", source_id), ("source", source)):
            _require_text(value, field)
        if volume_unit is not None:
            _require_text(volume_unit, "volume_unit")
        asset_id = instrument.asset_id or instrument.instrument_id
        with self._transaction("BEGIN IMMEDIATE"):
            self._register("assets", (asset_id, instrument.asset_class.value))
            self._register("instruments", (
                instrument.instrument_id, asset_id, instrument.market, instrument.quote_currency,
                instrument.trading_calendar, instrument.timezone, instrument.session_close_convention.value,
            ))
            self._register("data_sources", (source_id, instrument.instrument_id, instrument.provider,
                                            instrument.provider_symbol, source))
            self._register("series", (series_id, source_id, interval, adjustment_type.value, volume_unit))

    def _series(self, series_id: str) -> sqlite3.Row:
        series = self._db.execute(_SERIES, (series_id,)).fetchone()
        if series is None:
            raise KeyError(series_id)
        return series

    def capture_watermark(self) -> int:
        return self._db.execute("SELECT COALESCE(MAX(bar_version_id), 0) FROM bar_versions").fetchone()[0]

    @contextmanager
    def snapshot(self) -> Iterator[int]:
        """Capture a global inclusive watermark and pin the read snapshot until exit."""
        with self._transaction("BEGIN"):
            yield self.capture_watermark()

    def load_series_as_of_version(self, series_id: str, max_bar_version_id: int) -> list[StoredBar]:
        if type(max_bar_version_id) is not int or not 0 <= max_bar_version_id <= 2**63 - 1:
            raise ValueError("El watermark debe ser un entero no negativo de SQLite.")
        return self._load(series_id, _BY_VERSION, max_bar_version_id)

    def load_series_as_of_time(
        self, series_id: str, cutoff_utc: datetime, *,
        max_bar_version_id: int = 2**63 - 1,
    ) -> list[StoredBar]:
        if type(max_bar_version_id) is not int or not 0 <= max_bar_version_id <= 2**63 - 1:
            raise ValueError("El watermark debe ser un entero no negativo de SQLite.")
        return self._load(series_id, _BY_TIME, _utc(cutoff_utc), max_bar_version_id)

    def _load(
        self, series_id: str, query: str, cutoff: str | int,
        max_bar_version_id: int = 2**63 - 1,
    ) -> list[StoredBar]:
        series = self._series(series_id)
        return [_reconstruct(series, row) for row in self._db.execute(
            query, {"series_id": series_id, "cutoff": cutoff,
                    "max_bar_version_id": max_bar_version_id}
        )]

    def _finish(
        self, batch_id: str, status: str, completed: str, provenance: tuple,
        counts: tuple, error_type: str | None = None,
    ) -> None:
        result = self._db.execute("""
            UPDATE ingestion_batches SET status = ?, completed_at_utc = ?,
                received_at_utc = ?, source_reference = ?, raw_payload_sha256 = ?,
                rows_received = ?, rows_inserted = ?, rows_revised = ?, rows_unchanged = ?,
                error_type = ?
            WHERE batch_id = ? AND status = 'started'
        """, (status, completed, *provenance, *counts, error_type, batch_id))
        if result.rowcount != 1:
            raise ValueError("El lote no se encuentra en estado started.")

    def ingest(
        self, series_id: str, bars: Iterable[OHLCVBar] | Callable[[], BatchPayload],
        *, batch_id: str | None = None,
    ) -> BatchResult:
        """Record an attempt before evaluating the iterable or calling the producer."""
        batch_id = uuid4().hex if batch_id is None else batch_id
        _require_text(batch_id, "batch_id")
        started = _utc(self._clock())
        with self._transaction("BEGIN IMMEDIATE"):
            self._db.execute("""
                INSERT INTO ingestion_batches(batch_id, series_id, status, started_at_utc)
                VALUES (?, ?, 'started', ?)
            """, (batch_id, series_id, started))
        received = None
        reference = None
        raw_hash = None
        incoming = []
        try:
            batch = bars() if callable(bars) else BatchPayload(bars)
            if batch.received_at_utc is not None:
                timestamp = _utc(batch.received_at_utc)
                if timestamp < started:
                    raise ValueError("La recepción precede al inicio del lote.")
                received = timestamp
            if batch.source_reference is not None:
                _require_text(batch.source_reference, "source_reference")
                reference = batch.source_reference
            if batch.raw_payload_sha256 is not None:
                digest = batch.raw_payload_sha256
                if not isinstance(digest, str) or len(digest) != 64 or set(digest) - set("0123456789abcdef"):
                    raise ValueError("SHA-256 de origen inválido.")
                raw_hash = digest
            incoming.extend(batch.bars)
            with self._transaction("BEGIN IMMEDIATE"):
                changes = self._prepare_changes(series_id, incoming)
                last = self._db.execute("""
                    SELECT MAX(ingested_at_utc) FROM bar_versions WHERE series_id = ?
                """, (series_id,)).fetchone()[0]
                observed = _utc(self._clock())
                ingested = max(observed, started)
                if changes and last is not None:
                    ingested = max(ingested, _utc(_parse_utc(last) + timedelta(microseconds=1)))
                revised = 0
                for payload, digest, predecessor in changes:
                    self._insert_bar(series_id, batch_id, ingested, payload, digest, predecessor)
                    revised += predecessor is not None
                counts = (len(incoming), len(changes) - revised, revised, len(incoming) - len(changes))
                completed = max(ingested, received or started, _utc(self._clock()))
                self._finish(batch_id, "succeeded", completed,
                             (received, reference, raw_hash), counts)
        except Exception as error:
            try:
                with self._transaction("BEGIN IMMEDIATE"):
                    self._finish(batch_id, "failed", max(started, received or started, _utc(self._clock())),
                                 (received, reference, raw_hash), (len(incoming), 0, 0, 0),
                                 type(error).__name__)
            except Exception as recording_error:
                error.add_note(f"No se pudo registrar el fallo del lote {batch_id}: "
                               f"{type(recording_error).__name__}.")
            raise
        return BatchResult(batch_id, *counts)

    def _prepare_changes(self, series_id: str, incoming: list[OHLCVBar]) -> list[tuple]:
        series = self._series(series_id)
        instrument = Instrument(
            series["instrument_id"], AssetClass(series["asset_class"]), series["market"],
            series["provider"], series["provider_symbol"], series["quote_currency"],
            series["trading_calendar"], series["timezone"],
            SessionCloseConvention(series["session_close_convention"]), series["asset_id"],
        )
        current = {item.bar.start_utc: item for item in
                   self.load_series_as_of_version(series_id, self.capture_watermark())}
        candidate = {key: item.bar for key, item in current.items()}
        changes = []
        seen = set()
        for bar in incoming:
            if bar.status is not BarStatus.CLOSED:
                raise ValueError("Solo se almacenan velas cerradas.")
            if (bar.provider, bar.source, bar.interval, bar.adjustment_type.value, bar.volume_unit) != (
                series["provider"], series["source_name"], series["interval"],
                series["adjustment_type"], series["volume_unit"],
            ):
                raise ValueError("Los metadatos de la vela no coinciden con la serie.")
            if bar.start_utc in seen:
                raise ValueError("Inicio de vela duplicado en el lote.")
            seen.add(bar.start_utc)
            candidate[bar.start_utc] = bar
            payload = _payload(series_id, bar)
            digest = _payload_hash(payload)
            previous = current.get(bar.start_utc)
            if previous is not None and previous.hash_version != HASH_VERSION:
                raise ValueError("Formato de hash histórico incompatible.")
            if previous is None or previous.payload_sha256 != digest:
                changes.append((payload, digest, previous))
        validate_bar_sequence(instrument, [candidate[key] for key in sorted(candidate)])
        return changes

    def _insert_bar(self, series_id, batch_id, ingested, payload, digest, previous):
        self._db.execute("""
            INSERT INTO bar_versions (
                series_id, ingestion_batch_id, ingested_at_utc, bar_start_utc, bar_end_utc,
                session_date, open_price, high_price, low_price, close_price, volume,
                status, provider_published_at_utc, hash_version, payload_sha256,
                revision_no, supersedes_version_id
            ) VALUES (
                :series_id, :batch_id, :ingested, :bar_start_utc, :bar_end_utc,
                :session_date, :open_price, :high_price, :low_price, :close_price, :volume,
                :status, :provider_published_at_utc, :version, :digest, :revision, :previous
            )
        """, dict(payload, series_id=series_id, batch_id=batch_id, ingested=ingested,
                  version=HASH_VERSION, digest=digest,
                  revision=previous.revision_no + 1 if previous else 1,
                  previous=previous.bar_version_id if previous else None))

    def abandon_batch(self, batch_id: str) -> None:
        """Recover a known interrupted attempt after confirming its writer has stopped."""
        with self._transaction("BEGIN IMMEDIATE"):
            result = self._db.execute("""
                UPDATE ingestion_batches SET status = 'abandoned', error_type = 'Interrupted',
                    completed_at_utc = MAX(?, started_at_utc, COALESCE(received_at_utc, started_at_utc))
                WHERE batch_id = ? AND status = 'started'
            """, (_utc(self._clock()), batch_id))
            if result.rowcount != 1:
                raise ValueError("El lote no se encuentra en estado started.")

    def check_integrity(self) -> None:
        if [row[0] for row in self._db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise sqlite3.DatabaseError("Falló integrity_check.")
        if self._db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.DatabaseError("Falló foreign_key_check.")

    def backup(self, destination: str | Path) -> None:
        """Create a new, checked SQLite copy. Existing files are never overwritten."""
        path = Path(destination)
        if self._db.in_transaction:
            raise ValueError("Cierra la transacción antes de copiar la base.")
        with path.open("xb"):
            pass
        try:
            target = sqlite3.connect(path)
            try:
                self._db.backup(target)
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise sqlite3.DatabaseError("Falló integrity_check en la copia.")
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise sqlite3.DatabaseError("Falló foreign_key_check en la copia.")
            finally:
                target.close()
        except BaseException:
            path.unlink()
            raise
