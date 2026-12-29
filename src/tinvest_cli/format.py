from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .ansi import DIM, RESET, Palette
from .values import MSK, quantize

NBSP = "\u00a0"  # keeps grouped numbers from wrapping
DASH = "—"

CURRENCY_SYMBOLS = {
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
    "GBP": "£",
    "CNY": "¥",
    "JPY": "¥",
    "TRY": "₺",
    "HKD": "HK$",
}
_VOLUME_UNITS = ((Decimal(10**9), "млрд", 2), (Decimal(10**6), "млн", 1), (Decimal(10**3), "тыс", 1))

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def dwidth(text: str) -> int:
    """Rendered width of a string, ignoring ANSI escapes."""
    return sum(_char_width(ch) for ch in plain(text))


def pad(text: str, width: int, align: str = "<") -> str:
    gap = max(0, width - dwidth(text))
    if align == ">":
        return " " * gap + text
    if align == "^":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def truncate(text: str, width: int) -> str:
    if dwidth(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        size = _char_width(ch)
        if used + size > width - 1:
            break
        out.append(ch)
        used += size
    return "".join(out).rstrip() + "…"


def cut(text: str, width: int) -> str:
    """The first ``width`` columns of a line, ending with ``…`` when there was more; colors pass through.

    A screen cannot wrap: a line longer than the terminal would push everything below it one row down.
    """
    if dwidth(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for token in re.split(r"(\x1b\[[0-9;]*m)", text):
        if token.startswith("\x1b"):
            out.append(token)
            continue
        for char in token:
            size = _char_width(char)
            if used + size > width - 1:
                break
            out.append(char)
            used += size
    cut_line = "".join(out).rstrip() + "…"  # unreachable while the line fits: that was answered above
    return cut_line + RESET if "\x1b[" in cut_line else cut_line  # whatever color was open is closed


def fmt_num(value: Decimal | float | int | None, decimals: int | None = None, *, sign: bool = False) -> str:
    """Number with NBSP digit groups and a decimal comma: 1234567.5 -> ``1 234 567,50``."""
    if value is None:
        return DASH
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    if not number.is_finite():
        return DASH
    places = max(0, -number.as_tuple().exponent) if decimals is None else int(decimals)
    digits = f"{quantize(number, places):f}"
    prefix, _, fraction = digits.partition(".")
    negative = prefix.startswith("-")
    if negative:
        prefix = prefix[1:]
    for index in range(len(prefix) - 3, 0, -3):
        prefix = prefix[:index] + NBSP + prefix[index:]
    sign_prefix = "-" if negative else ("+" if sign and number > 0 else "")
    return sign_prefix + prefix + ("," + fraction if fraction else "")


def fmt_money(value: Decimal | None, currency: str = "", decimals: int | None = None, *, sign: bool = False) -> str:
    text = fmt_num(value, 2 if decimals is None else decimals, sign=sign)
    symbol = CURRENCY_SYMBOLS.get(currency, currency)
    return text + NBSP + symbol if symbol and value is not None else text


def fmt_quote(value: Decimal | None, currency: str = "", decimals: int | None = None, *, bond: bool = False) -> str:
    """A quote as the exchange gives it: in money, or in percent of the nominal when the instrument is a bond."""
    if bond and value is not None:
        return fmt_num(value, decimals) + "%"
    return fmt_money(value, currency, decimals)


def price_decimals(*values: Decimal | None) -> int:
    """One precision for a column of prices: 2 digits, more for sub-unit or finer-quoted prices."""
    best = 2
    for value in values:
        if value is None:
            continue
        own = max(0, -value.as_tuple().exponent)
        best = max(best, min(own, 4) if abs(value) >= 1 else max(min(own, 6), 4))
    return best


def fmt_qty(value: Decimal | None) -> str:
    if value is None:
        return DASH
    if value == value.to_integral_value():
        return fmt_num(value, 0)
    return fmt_num(value.normalize())


def fmt_pct(value: Decimal | None, *, sign: bool = True, decimals: int = 2) -> str:
    if value is None:
        return DASH
    return fmt_num(value, decimals, sign=sign) + "%"


def fmt_compact(value: Decimal | None) -> str:
    """Volume-style number: 12 345 678 -> ``12,3 млн``."""
    if value is None:
        return DASH
    for scale, unit, decimals in _VOLUME_UNITS:
        if abs(value) >= scale:
            return fmt_num(value / scale, decimals) + NBSP + unit
    return fmt_num(value, 0)


def fmt_dt(moment, *, time: bool = True) -> str:
    moment = moment.astimezone(MSK) if moment.tzinfo else moment
    text = moment.strftime("%d.%m.%Y %H:%M:%S" if time else "%d.%m.%Y")
    return text + " МСК" if time else text


@dataclass
class Cell:
    text: str
    style: str = ""  # ANSI prefix, "" for the default color


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Cell | str]],
    aligns: str,
    pal: Palette,
    *,
    indent: str = "  ",
    rule: bool = True,
) -> list[str]:
    """Plain-text table; ``aligns`` holds one ``<`` / ``>`` / ``^`` per column."""
    body = [[cell if isinstance(cell, Cell) else Cell(str(cell)) for cell in row] for row in rows]
    widths = [dwidth(header) for header in headers]
    for row in body:
        for index, cell in enumerate(row[: len(headers)]):
            widths[index] = max(widths[index], dwidth(cell.text))

    def render(row: Sequence[Cell], *, header: bool = False) -> str:
        parts = []
        for index, cell in enumerate(row[: len(headers)]):
            styled = pal.wrap(cell.text, DIM) if header else pal.paint(cell.text, cell.style)
            parts.append(pad(styled, widths[index], aligns[index]))  # padding stays outside the escapes
        return indent + "  ".join(parts)

    out = [render([Cell(header) for header in headers], header=True)]
    if rule:
        out.append(pal.wrap(indent + "─" * (sum(widths) + 2 * (len(headers) - 1)), DIM))
    out.extend(render(row) for row in body)
    return out


def bar(fraction: Decimal | float, width: int, pal: Palette, style: str = "") -> str:
    """Filled bar out of ``width`` cells for a 0..1 fraction."""
    filled = round(min(max(float(fraction), 0.0), 1.0) * width)
    return pal.paint("█" * filled + "░" * (width - filled), style)
