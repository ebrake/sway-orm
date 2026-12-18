"""Use the driver's optimized text decoders without losing exceptional values."""

from datetime import UTC, date, datetime, time, timedelta, timezone

import psycopg
import pytest

from sway.core._psycopg import _TEMPORAL_LOADERS


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("date", b"2026-01-02", date(2026, 1, 2)),
        ("time", b"03:04:05.123456", time(3, 4, 5, 123456)),
        ("timestamp", b"2026-01-02 03:04:05", datetime(2026, 1, 2, 3, 4, 5)),
        (
            "timestamptz",
            b"2026-01-02 03:04:05+02",
            datetime(2026, 1, 2, 1, 4, 5, tzinfo=UTC),
        ),
        (
            "timetz",
            b"03:04:05+02:00:01",
            time(3, 4, 5, tzinfo=timezone(timedelta(seconds=7201))),
        ),
        ("date", b"0001-01-02 BC", "0001-01-02 BC"),
        ("timestamp", b"10000-01-02 00:00:00", "10000-01-02 00:00:00"),
        ("timestamptz", b"infinity", "infinity"),
        ("date", b"-infinity", "-infinity"),
        ("time", b"24:00:00", "24:00:00"),
        ("timetz", b"24:00:00+02", "24:00:00+02:00"),
    ],
)
def test_temporal_text_decoder(name, text, expected):
    oid = psycopg.adapters.types[name].oid
    loader = _TEMPORAL_LOADERS[name](oid)
    assert type(vars(loader)["_implementation"]) is psycopg.adapters.get_loader(
        oid, psycopg.pq.Format.TEXT
    )
    assert loader.load(memoryview(text)) == expected
