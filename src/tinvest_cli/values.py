from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc

try:
    MSK = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:  # system without tz database
    MSK = timezone(timedelta(hours=3), "MSK")

# protobuf JSON timestamps: RFC 3339 with up to nine fractional digits
_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})T(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d{1,9}))?(?P<tz>Z|[+-]\d{2}:?\d{2})?$"
)


def enum_suffix(value: object, prefix: str) -> str:
    """``ACCOUNT_TYPE_TINKOFF_IIS`` -> ``tinkoff_iis``; a plain value passes through lowercased."""
    if not isinstance(value, str) or not value:
        return ""
    return value[len(prefix) :].lower() if value.startswith(prefix) else value.lower()


def parse_ts(value: object) -> datetime | None:
    """Parse an API timestamp into an aware UTC datetime; None when absent or malformed."""
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    match = _TS_RE.match(value.strip())
    if not match:
        return None
    frac = (match["frac"] or "")[:6].ljust(6, "0")
    tz = match["tz"] or "+00:00"
    if tz == "Z":
        tz = "+00:00"
    elif ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    try:
        parsed = datetime.fromisoformat(f"{match['date']}T{match['time']}.{frac}{tz}")
    except ValueError:
        return None
    return parsed.astimezone(UTC)


def iso(moment: datetime) -> str:
    """Format a datetime as the UTC RFC 3339 string the API expects."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_msk(moment: datetime) -> datetime:
    """Moscow time: the exchange clock users read quotes in."""
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(MSK)


def dec(value: object) -> Decimal | None:
    """MoneyValue / Quotation ``{units, nano}`` -> Decimal. Zero-valued fields may be omitted."""
    if not isinstance(value, dict):
        return None
    units = value.get("units") or 0
    nano = value.get("nano") or 0
    try:
        result = Decimal(str(units)) + Decimal(int(nano)).scaleb(-9)
    except (InvalidOperation, ValueError, TypeError):
        return None
    # trim the nine digits scaleb leaves behind ("150.000000000"), without exponent notation
    result = result.normalize()
    if result.as_tuple().exponent > 0:
        result = result.quantize(Decimal(1))
    return result if result else Decimal(0)  # drops the "-0" sign


def dec_str(value: object) -> Decimal | None:
    """int64 passed as a string (quantities, volumes) -> Decimal."""
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def quantize(value: Decimal, decimals: int) -> Decimal:
    result = value.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return abs(result) if result == 0 else result  # no "-0,00"


def plural(count: int, one: str, few: str, many: str) -> str:
    """A Russian count with the ending it needs: ``1 счёт``, ``2 счёта``, ``5 счетов``."""
    if count % 10 == 1 and count % 100 != 11:
        word = one
    elif count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        word = few
    else:
        word = many
    return f"{count} {word}"
