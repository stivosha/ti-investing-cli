import re
from decimal import Decimal

import pytest

from tinvest_cli import custom
from tinvest_cli.ansi import ANY_COLOUR, Palette
from tinvest_cli.format import NBSP, dwidth, plain
from tinvest_cli.service import TinkoffService
from tinvest_cli.views import render_pnl, render_portfolio


@pytest.fixture
def portfolio(client) -> object:
    service = TinkoffService(client)
    return service.portfolio(service.select_account("4011111111"))


@pytest.fixture
def own(client) -> object:
    """The user's own portfolio: two grams of gold bought at two prices, and some rubles."""
    spec = custom.parse(
        "gold",
        {
            "cash": {"RUB": "421.91"},
            "positions": [
                {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
                {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9706"},
            ],
        },
    )
    return TinkoffService(client).custom_portfolio(spec)


@pytest.mark.parametrize("width", (80, 96, 100, 112, 150))
@pytest.mark.parametrize("render", (render_portfolio, render_pnl))
def test_own_portfolio_fits_the_terminal(own, width, render):
    lines = render(own, Palette(False), width)
    assert max(dwidth(line) for line in lines) <= width


@pytest.mark.parametrize("width", (80, 96, 100, 112, 150))
@pytest.mark.parametrize("render", (render_portfolio, render_pnl))
@pytest.mark.parametrize("colors", (False, True))
def test_tables_fit_the_terminal(portfolio, width, render, colors):
    lines = render(portfolio, Palette(colors), width)
    widest = max(dwidth(line) for line in lines)
    assert widest <= width, (width, widest)
    if colors:
        assert all("\x1b[" not in plain(line) for line in lines)


@pytest.mark.parametrize("icons", (True, False))
@pytest.mark.parametrize("width", (80, 90, 92, 93, 105, 112))
def test_the_portfolio_fits_with_and_without_icons(portfolio, width, icons):
    lines = render_portfolio(portfolio, Palette(True, colors=ANY_COLOUR), width, icons=icons)
    widest = max(dwidth(line) for line in lines)
    assert widest <= width, (width, icons, widest)


def test_the_icon_comes_first_in_the_line_in_the_colour_of_the_instruments_icon(portfolio, own):
    true = Palette(True, colors=ANY_COLOUR)
    text = "\n".join(render_portfolio(portfolio, true, 112))
    lukoil = r"^\s+\x1b\[38;2;227;29;36m●\x1b\[0m\s+\x1b\[1mLKOH\x1b\[0m\s+Лукойл\s+10 шт"  # red, first in the line
    assert re.search(lukoil, text, re.M)
    bond = r"^\s+\x1b\[38;2;143;122;214m■\x1b\[0m\s+\x1b\[1mSU26207RMFS4\x1b\[0m\s+ОФЗ 26207\s+5 шт"
    assert re.search(bond, text, re.M)  # a bond has no icon: its square is drawn in the colour of its kind
    gold = "\n".join(render_portfolio(own, true, 112))
    triangle = r"^\s+\x1b\[38;2;190;155;92m▲\x1b\[0m\s+\x1b\[1mGLDRUB_TOM\x1b\[0m\s+Золото\s+2 г\s"
    assert re.search(triangle, gold, re.M)  # the gold triangle comes first
    rub = r"^\s+\x1b\[38;2;197;203;211m◆\x1b\[0m\s+\x1b\[1mRUB\x1b\[0m\s+"  # the money: a diamond of its kind
    assert re.search(rub + f"421,91{NBSP}₽", gold, re.M)
    # measured in columns: the totals line leaves a cell for the icon, as every position does
    position = next(line for line in gold.splitlines() if "GLDRUB_TOM" in line)
    total = next(line for line in gold.splitlines() if plain(line).strip().startswith("Итого"))
    worth = f"20{NBSP}003,00{NBSP}₽"
    assert dwidth(position[: position.index(worth)]) == dwidth(total[: total.index(worth)])


def test_without_icons_or_in_a_narrow_terminal_there_is_no_icon_column(portfolio):
    for width, icons in ((112, False), (79, True)):
        text = "\n".join(render_portfolio(portfolio, Palette(True, colors=ANY_COLOUR), width, icons=icons))
        assert "●" not in text and "■" not in text and "38;2;" not in text
        assert re.search(r"LKOH\x1b\[0m\s+Лукойл\s+10 шт", text)


def test_narrow_terminal_hides_columns_and_says_so(portfolio):
    wide = "\n".join(render_portfolio(portfolio, Palette(False), 150))
    medium = "\n".join(render_portfolio(portfolio, Palette(False), 96))
    narrow = "\n".join(render_portfolio(portfolio, Palette(False), 80))
    assert "В валюте" in wide and "Средняя" in wide
    assert "В валюте" not in medium and "Средняя" in medium
    assert "Средняя" not in narrow
    assert "скрыто: стоимость в валюте инструмента" in medium
    assert "скрыто: стоимость в валюте инструмента" in narrow or "скрыто: средняя цена" in narrow
    # what stays is the same information: the ruble value and the share of the portfolio
    for text in (wide, medium, narrow):
        assert f"279{NBSP}053,25{NBSP}₽" in text and "52,07%" in text
    assert f"3{NBSP}466,50{NBSP}$" in wide  # the native-currency value is the first to go

    pnl_wide = "\n".join(render_pnl(portfolio, Palette(False), 112))
    pnl_narrow = "\n".join(render_pnl(portfolio, Palette(False), 80))
    assert "Средняя" in pnl_wide and "Средняя" not in pnl_narrow
    assert f"+58{NBSP}805,25{NBSP}₽" in pnl_narrow and "скрыто: средняя и текущая цена" in pnl_narrow


def test_locked_lots_are_a_footnote_and_values_stay_exact(portfolio):
    text = "\n".join(render_portfolio(portfolio, Palette(False), 150))
    assert "150 шт*" in text and "SBER: заблокировано 10 шт" in text
    assert f"ИТОГО 535{NBSP}905,42{NBSP}₽" in text and "+18,52%" in text


def test_pnl_summary_is_always_complete(portfolio):
    for colors in (False, True):
        text = "\n".join(render_pnl(portfolio, Palette(colors), 112))
        headline = next(line for line in text.splitlines() if "Нереализованная прибыль" in line)
        assert plain(headline).rstrip().endswith(f"+63{NBSP}914,25{NBSP}₽  +18,52%")
    portfolio.expected_yield = Decimal("-5")
    assert "-5,00" in "\n".join(render_pnl(portfolio, Palette(False), 112))
