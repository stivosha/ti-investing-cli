from decimal import Decimal

from tinvest_cli.ansi import RESET, Palette, colors_enabled
from tinvest_cli.format import (
    Cell,
    bar,
    dwidth,
    fmt_compact,
    fmt_money,
    fmt_num,
    fmt_pct,
    fmt_qty,
    pad,
    plain,
    price_decimals,
    table,
    truncate,
)

NBSP = "\u00a0"


def test_fmt_num_groups_and_rounds():
    assert fmt_num(Decimal("1234567.5")) == f"1{NBSP}234{NBSP}567,5"
    assert fmt_num(Decimal("1234.567"), 2) == f"1{NBSP}234,57"  # half-up
    assert fmt_num(Decimal("-1234.5"), 2) == f"-1{NBSP}234,50"
    assert fmt_num(Decimal("-0.004"), 2) == "0,00"  # no "-0,00"
    assert fmt_num(Decimal("12"), sign=True) == "+12"
    assert fmt_num(Decimal("-12")) == "-12"
    assert fmt_num(999) == "999"
    assert fmt_num(None) == "—"


def test_fmt_money_uses_currency_symbols():
    assert fmt_money(Decimal("1500.5"), "RUB") == f"1{NBSP}500,50{NBSP}₽"
    assert fmt_money(Decimal("20"), "USD") == f"20,00{NBSP}$"
    assert fmt_money(Decimal("20"), "CNY") == f"20,00{NBSP}¥"
    assert fmt_money(Decimal("20"), "KZT") == f"20,00{NBSP}KZT"
    assert fmt_money(Decimal("-5"), "RUB", sign=True) == f"-5,00{NBSP}₽"
    assert fmt_money(None, "RUB") == "—"


def test_price_decimals_and_qty():
    assert price_decimals(Decimal("301.20"), Decimal("10")) == 2
    assert price_decimals(Decimal("0.004512")) == 6
    assert price_decimals(Decimal("123.4567")) == 4
    assert price_decimals(Decimal("123")) == 2
    assert price_decimals(None, None) == 2
    assert fmt_qty(Decimal("150")) == "150"
    assert fmt_qty(Decimal("1.50")) == "1,5"
    assert fmt_qty(Decimal("-0.000100")) == "-0,0001"
    assert fmt_qty(None) == "—"


def test_pct_and_compact():
    assert fmt_pct(Decimal("16.6432")) == "+16,64%"
    assert fmt_pct(Decimal("-1.2")) == "-1,20%"
    assert fmt_pct(Decimal(0), sign=False) == "0,00%"
    assert fmt_pct(None) == "—"
    assert fmt_compact(Decimal(12_345_678)) == f"12,3{NBSP}млн"
    assert fmt_compact(Decimal(1_500_000_000)) == f"1,50{NBSP}млрд"
    assert fmt_compact(Decimal(2500)) == f"2,5{NBSP}тыс"
    assert fmt_compact(Decimal(999)) == "999"


def test_width_helpers():
    assert dwidth("ab") == 2
    assert dwidth(f"\x1b[32mab{RESET}") == 2
    assert dwidth("ёж") == 2  # Cyrillic is narrow
    assert dwidth("日元") == 4  # CJK is wide
    assert plain(f"\x1b[1mx{RESET}") == "x"
    assert pad("7", 4, ">") == "   7"
    assert pad("7", 4, "<") == "7   "
    assert pad("77", 5, "^") == " 77  "
    assert truncate("Обыкновенные акции", 10) == "Обыкновен…"
    assert truncate("short", 10) == "short"
    assert dwidth(truncate("Обыкновенные акции", 10)) == 10


def test_table_aligns_columns_and_marks_colors():
    rows = [["SBER", "45 180,00 ₽", Cell("+6 420,00 ₽", "\x1b[32m")]]
    lines = table(["Тикер", "Стоимость", "P/L"], rows, "<>>", Palette(False))
    # columns are 5, 11 and 11 wide (the longest cell wins), two spaces between them; a header is
    # aligned like its column, so numeric headers sit above the numbers
    assert lines == [
        "  Тикер    Стоимость          P/L",
        "  " + "─" * 31,
        "  SBER   45 180,00 ₽  +6 420,00 ₽",
    ]
    colored = table(["Тикер", "Стоимость", "P/L"], rows, "<>>", Palette(True))
    # alignment spaces stay outside the escapes, so trailing ones can still be trimmed
    assert colored[0] == "  \x1b[2mТикер\x1b[0m    \x1b[2mСтоимость\x1b[0m          \x1b[2mP/L\x1b[0m"
    assert colored[2].endswith("\x1b[32m+6 420,00 ₽\x1b[0m")
    assert dwidth(colored[2]) == dwidth(lines[2])
    assert table(["A"], [["x"]], "<", Palette(False), rule=False) == ["  A", "  x"]


def test_bar():
    assert bar(Decimal("0.5"), 10, Palette(False)) == "█████░░░░░"
    assert bar(Decimal(2), 4, Palette(False)) == "████"
    assert bar(Decimal("-1"), 4, Palette(False)) == "░░░░"
    assert bar(Decimal(1), 2, Palette(True), "\x1b[32m") == "\x1b[32m██\x1b[0m"


def test_palette_off_emits_nothing():
    pal = Palette(False)
    assert pal.green == "" and pal.bold == ""
    assert pal.wrap("x", 32) == "x"
    assert pal.paint("x", pal.red) == "x"
    assert pal.paint("x", "\x1b[31m") == "x"  # colors off wins even over a raw escape sequence


def test_palette_on_and_change_style():
    pal = Palette(True)
    assert pal.wrap("x", 32) == "\x1b[32mx\x1b[0m"
    assert pal.paint("x", pal.red) == f"{pal.red}x{RESET}"
    assert pal.of_change(Decimal(1)) == pal.green
    assert pal.of_change(Decimal("-1")) == pal.red
    assert pal.of_change(Decimal(0)) == "" and pal.of_change(None) == ""


class _Stream:
    def __init__(self, tty: bool) -> None:
        self.is_tty = tty

    def isatty(self) -> bool:
        return self.is_tty


def test_colors_enabled(monkeypatch):
    for name in ("NO_COLOR", "FORCE_COLOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert colors_enabled(_Stream(True)) and not colors_enabled(_Stream(False))
    assert colors_enabled(_Stream(False), "always") and not colors_enabled(_Stream(True), "never")
    monkeypatch.setenv("NO_COLOR", "1")
    assert not colors_enabled(_Stream(True))
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert not colors_enabled(_Stream(True))
