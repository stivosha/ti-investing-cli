from datetime import datetime, timedelta, timezone
from decimal import Decimal

from tinvest_cli.values import dec, dec_str, enum_suffix, iso, parse_ts, quantize, to_msk

UTC = timezone.utc


def test_dec_combines_units_and_nano():
    assert dec({"units": "114", "nano": 250000000, "currency": "RUB"}) == Decimal("114.25")
    assert dec({"units": "-200", "nano": -200000000, "currency": "USD"}) == Decimal("-200.2")
    assert dec({"units": "-0", "nano": -10000000}) == Decimal("-0.01")


def test_dec_tolerates_omitted_fields():
    assert dec({"units": "5"}) == Decimal(5)
    assert dec({"nano": 500000000}) == Decimal("0.5")
    assert dec({}) == 0
    assert dec(None) is None
    assert dec("oops") is None
    assert dec({"units": "abc", "nano": 0}) is None


def test_dec_str_and_quantize():
    assert dec_str("1234567890123456789") == Decimal(1234567890123456789)
    assert dec_str("") is None and dec_str(None) is None
    assert quantize(Decimal("-0.001"), 2) == Decimal("0.00")
    assert quantize(Decimal("2.345"), 2) == Decimal("2.35")  # half-up


def test_parse_ts():
    assert parse_ts("2026-12-05T10:00:00Z") == datetime(2026, 12, 5, 10, tzinfo=UTC)
    assert parse_ts("2026-12-05T10:00:00.123456789Z") == datetime(2026, 12, 5, 10, 0, 0, 123456, tzinfo=UTC)
    assert parse_ts("2026-12-05T14:00:00+03:00") == datetime(2026, 12, 5, 11, tzinfo=UTC)
    assert parse_ts("2026-12-05") is None
    assert parse_ts(None) is None
    assert parse_ts("garbage") is None
    naive = datetime(2026, 12, 5, 10)
    assert parse_ts(naive) == naive.replace(tzinfo=UTC)


def test_iso_and_msk():
    moment = datetime(2026, 12, 5, 10, tzinfo=UTC)
    assert iso(moment) == "2026-12-05T10:00:00Z"
    assert iso(datetime(2026, 12, 5, 13, tzinfo=to_msk(moment).tzinfo)) == "2026-12-05T10:00:00Z"
    assert to_msk(moment).hour == 13
    assert to_msk(moment).utcoffset() == timedelta(hours=3)


def test_enum_suffix():
    assert enum_suffix("ACCOUNT_TYPE_TINKOFF_IIS", "ACCOUNT_TYPE_") == "tinkoff_iis"
    assert enum_suffix("share", "INSTRUMENT_TYPE_") == "share"
    assert enum_suffix(None, "X_") == ""
