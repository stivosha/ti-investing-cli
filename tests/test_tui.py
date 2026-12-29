"""The screen with the tabs: keys as the terminal sends them, lines that fit, the tabs themselves, a real terminal."""

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tinvest_cli import custom, tui
from tinvest_cli.ansi import ANY_COLOUR, RESET, Palette
from tinvest_cli.errors import CliError
from tinvest_cli.format import cut, dwidth, plain
from tinvest_cli.service import TinkoffService, blended, combine

from . import data

UTC = timezone.utc
NBSP, RUB = "\u00a0", "\u00a0₽"
GOLD = [{"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"}, {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9706"}]


@pytest.fixture
def alone(tmp_path, monkeypatch) -> None:
    """The tests must not see the portfolios of the user's own that are on this machine."""
    monkeypatch.setenv("TINVEST_CONFIG_DIR", str(tmp_path / "config"))


def add_gold() -> None:
    custom.save(custom.parse("gold", {"cash": {"RUB": "421.91"}, "positions": GOLD}))


def session(service: TinkoffService, keys, size=(120, 30)) -> list[list[str]]:
    terminal = tui.Scripted(keys, size=size)
    tui.run(service, terminal, pal=Palette(False))
    return terminal.frames


def text(frame: list[str]) -> str:
    return plain("\n".join(frame))


# ---- keys and lines -------------------------------------------------------------------------------


def test_keys_as_the_terminal_sends_them():
    keys = tui.Keys()
    assert keys.push("\x1b[A\x1b[B\x1b[C\x1b[D") == ["up", "down", "right", "left"]
    assert keys.push("\t\x1b[Z\r\n\x7f\x08\x03\x04") == [
        "tab",
        "backtab",
        "enter",
        "enter",
        "backspace",
        "backspace",
        "quit",
        "quit",
    ]
    assert keys.push("/газq") == ["/", "г", "а", "з", "q"]  # a search is typed in Russian, and "q" is a letter in it
    assert keys.push("\x1b[1;5A\x1b[15~\x1bOP") == []  # sequences nobody asked for are dropped, whole
    # Escape pressed right before another key, or pasted together with it: both are read
    assert keys.push("\x1b/sber") == ["esc", "/", "s", "b", "e", "r"]
    assert keys.push("\x1b\x1b[A\x1b\r") == ["esc", "up", "esc", "enter"]


def test_an_escape_sequence_split_in_two_and_a_lone_escape():
    keys = tui.Keys()
    assert keys.push("\x1b") == []  # it may be the beginning of an arrow: wait for what follows
    assert keys.push("[A") == ["up"]
    assert keys.push("\x1b") == [] and keys.idle() == "esc"  # nothing followed: it was the Escape key itself
    assert keys.push("\x1b[1;") == [] and keys.idle() is None  # a broken sequence is dropped
    assert keys.push("a") == ["a"]


def test_lines_are_cut_to_the_screen_and_keep_their_colors():
    assert cut("short", 20) == "short"
    long = "длинная строка, которая не влезает в терминал"
    assert cut(long, 12).endswith("…") and dwidth(cut(long, 12)) <= 12
    piece = cut("\x1b[32mзелёный текст\x1b[0m и ещё", 9)
    assert piece.startswith("\x1b[32m") and piece.endswith("…" + RESET) and dwidth(piece) <= 9
    wide = cut(" wide 汉字 text ", 7)
    assert wide.endswith("…") and dwidth(wide) <= 7


# ---- what the tabs show --------------------------------------------------------------------------


def test_the_first_tab_shows_everything_held_with_its_profit(service, alone):
    add_gold()
    frames = session(service, ["a", "a", "a", "a"])
    first = text(frames[0])
    assert "ПОРТФЕЛЬ · Всё вместе (2 счёта и 1 свой портфель)" in first
    assert f"Прибыль +64{NBSP}675,25{RUB} (+17,50%)" in first  # the broker's two accounts and the gold together
    assert f"Стоимость 562{NBSP}530,33{RUB}" in first and f"Себестоимость 369{NBSP}642,50{RUB}" in first
    assert "AAPL" in first and "Apple" in first and "GLDRUB_TOM" in first and "Золото" in first
    assert "170 шт" in first and f"257,41{RUB}" in first  # Sberbank from two accounts, counted once
    assert f"+561,00{RUB}" in first and f"13{NBSP}767,58{RUB}" in first  # the gold's profit, the rubles of three places
    assert "↑↓ строка   Enter график   Tab вкладка   a другой портфель   i иконки   r обновить" in first
    assert "q выход" in first
    assert all(len(frame) == 30 for frame in frames)

    assert "ПОРТФЕЛЬ · Брокерский счёт" in text(frames[1])  # `a` walks the sources: each account, each own portfolio
    assert "ПОРТФЕЛЬ · ИИС" in text(frames[2])
    gold = text(frames[3])
    assert "ПОРТФЕЛЬ · Свой портфель · gold" in gold and f"20{NBSP}424,91{RUB}" in gold
    assert "ПОРТФЕЛЬ · Всё вместе" in text(frames[4])  # and back to everything together


def test_quotes_list_what_is_held_first_and_enter_opens_the_chart(service, fake, alone):
    add_gold()
    fake.instruments.append(
        data.instrument("BBG00INDEX01", data._uid(51), "IMOEX", "TQBR", "Индекс МосБиржи", "index", "RUB")
    )
    frames = session(service, ["tab", "down", "down", "down", "enter", "esc"])
    quotes = text(frames[1])
    assert "КОТИРОВКИ" in quotes and "Индекс МосБиржи" in quotes  # a regular of the market, after what is held
    assert quotes.index("● AAPL") < quotes.index("● GLDRUB_TOM") < quotes.index("IMOEX")
    assert quotes.count("TMON") == 1  # another board of a paper that is held is no news
    chart = text(frames[6])
    assert chart.startswith("ГРАФИК") and "GLDRUB_TOM_CETS · Золото" in chart and "дневные свечи" in chart
    assert "← → период: 1 год" in chart and "Esc назад" in chart
    assert "КОТИРОВКИ" in text(frames[7])  # Escape closes the chart, and nothing more


def test_the_chart_answers_the_keys(service, alone):
    frames = session(service, ["down", "enter", "esc", "up", "enter", "left", "left", "right", "s", "v"])
    loading = [text(frame) for frame in frames if "График загружается…" in text(frame)]
    assert len(loading) == 5 and "LKOH_TQBR · Лукойл" in loading[0]  # at every opening and every other period
    assert "AAPL_SPBXM · Apple" in loading[1]  # the instrument stays named while its candles are being read
    shown = [text(frame) for frame in frames if "График загружается…" not in text(frame)]
    assert "LKOH_TQBR · Лукойл" in shown[2]  # the arrows ran down the list: the second position
    assert "ПОРТФЕЛЬ" in shown[3] and "AAPL_SPBXM · Apple" in shown[5] and "период: 1 год" in shown[5]  # and up again
    assert "период: 6 месяцев" in shown[6] and "период: 3 месяца" in shown[7]
    assert "период: 6 месяцев" in shown[8]
    assert "s линия" in shown[9]  # the candles are on now, so the key offers the line
    assert "объём: вкл" in shown[10] and "объём · макс." in shown[10]


def test_the_period_the_candles_and_the_volume_stay_with_the_next_chart(service, alone):
    """Chosen for one chart, they are how the next one opens: they belong to the screen, not to the chart."""
    line = session(service, ["enter", "left", "v"])[-1]  # Apple: six months, the line, with the volume
    frames = session(service, ["down", "enter", "left", "s", "v", "esc", "up", "enter"])
    lukoil = text(frames[7])  # the list, the opening, three keys: Lukoil with the candles and the volume
    assert "период: 6 месяцев" in lukoil and "s линия" in lukoil and "объём · макс." in lukoil
    apple = frames[-1]
    assert "AAPL_SPBXM · Apple" in text(apple) and "период: 6 месяцев" in text(apple) and "объём: вкл" in text(apple)
    assert apple[3:-1] != line[3:-1]  # the candles are drawn, not only offered
    again = session(service, ["enter", "left", "v", "s"])[-1]  # the same picture, reached its own way
    assert apple[3:-1] == again[3:-1]


def test_the_chart_shows_what_was_paid_for_the_position(service, alone):
    """A dashed line at the average price: the position's own on the portfolio tab, everything's together elsewhere."""

    def chart(keys) -> str:
        return text(session(service, keys)[-1])

    def legend(number: str, unit: str = "₽") -> str:
        return "┄ средняя " + number.replace(" ", NBSP) + NBSP + unit

    assert legend("7 120,50") in chart(["down", "enter"])  # Lukoil of the first account, as everything together
    assert legend("257,41") in chart(["down", "down", "enter"])  # Sberbank of two accounts, blended by quantity
    assert legend("182,40", "$") in chart(["a", "enter"])  # the broker's account on its own: Apple
    assert legend("250,00") in chart(["a", "a", "enter"])  # and the IIS: its own Sberbank
    # the quotes belong to no single portfolio: what was paid everywhere together, and nothing for what is not held
    assert legend("7 120,50") in chart(["tab", "down", "enter"])
    empty = chart(["tab"] + ["down"] * 5 + ["enter"])
    assert "GLDRUB_TOM_CETS · Золото" in empty and "средняя" not in empty
    typed = ["tab", "/", "л", "у", "к", "о", "й", "л", "enter", "enter"]
    assert legend("7 120,50") in chart(typed)  # found through a search
    add_gold()
    assert legend("9 721,00") in chart(["tab", "down", "down", "down", "enter"])  # the gold of the own portfolio
    # a purchase without a price makes the average of the paper unknown: no line, rather than a wrong one
    custom.save(custom.parse("free", {"positions": [{"symbol": "SBER", "qty": "5"}]}))
    assert "средняя" not in chart(["down", "down", "enter"])


def test_the_icon_comes_first_in_the_line_and_i_switches_the_icons_off(service, alone):
    add_gold()
    first = "\n".join(session(service, [])[0])
    assert re.search(r"▲\s+GLDRUB_TOM\s+Золото\s+2 г\s", first)  # a metal is a triangle, first in its line
    assert re.search(r"●\s+AAPL\s+Apple", first) and re.search(r"◆\s+RUB\s+деньги", first)  # a share, the money
    off, on = session(service, ["i", "i"])[1:]
    assert "Иконки: выкл. Запомнить: ti icons off" in text(off)
    assert re.search(r"GLDRUB_TOM\s+Золото\s+2 г\s", text(off)) and "▲" not in text(off)
    assert "Иконки: вкл. Запомнить: ti icons on" in text(on) and re.search(r"▲\s+GLDRUB_TOM\s+Золото\s+2 г", text(on))

    terminal = tui.Scripted([], size=(120, 30))  # what `ti icons off` remembered is what the screen starts with
    tui.run(service, terminal, pal=Palette(True, colors=ANY_COLOUR), icons=False)
    assert re.search(r"GLDRUB_TOM\s+Золото\s+2 г", text(terminal.frames[0]))

    terminal = tui.Scripted([], size=(120, 30))
    tui.run(service, terminal, pal=Palette(True, colors=ANY_COLOUR))
    gold = next(line for line in terminal.frames[0] if "GLDRUB_TOM" in line)
    assert "\x1b[38;2;190;155;92m▲\x1b[0m" in gold  # in the colour of the icon of gold
    assert gold.index("▲") < gold.index("GLDRUB_TOM")  # and first in the line


def test_the_screen_opens_on_the_portfolio_chosen_by_use(service, alone):
    add_gold()  # the sources are then the broker's account, the IIS and the own portfolio, in this order
    for chosen, title, after_a in (
        ("gold", "ПОРТФЕЛЬ · Свой портфель · gold", "ПОРТФЕЛЬ · Всё вместе"),
        ("2", "ПОРТФЕЛЬ · ИИС", "ПОРТФЕЛЬ · Свой портфель · gold"),
    ):
        service.default_account = chosen
        first, second = session(service, ["a"])
        assert title in text(first) and "Всё вместе" not in text(first)  # what `ti use` chose, not everything
        assert after_a in text(second)  # `a` goes on from there to the next one, as from anywhere else
    for none in ("all", "4033333333", "no-such-thing"):  # everything together, a closed account, a name that is gone
        service.default_account = none
        assert "ПОРТФЕЛЬ · Всё вместе" in text(session(service, [])[0]), none

    named = custom.load("gold")
    named.title = "ИИС *1234"
    custom.save(named)
    service.default_account = "gold"
    assert "ПОРТФЕЛЬ · ИИС *1234 · gold" in text(session(service, [])[0])  # where an account has its name
    named.title = "я" * custom.TITLE_MAX  # as long as a title may be: no line grows past the screen's edge
    custom.save(named)
    for size in ((32, 30), (80, 30)):
        frame = session(service, [], size=size)[0]
        assert all(dwidth(line) <= size[0] for line in frame), size


def test_the_structure_tab_shows_the_portfolio_as_a_pie(service, alone):
    add_gold()
    first, structure, account, iis, own, back = session(service, ["3", "a", "a", "a", "tab"])
    assert "ПОРТФЕЛЬ · Всё вместе" in text(first)  # the screen still opens on the portfolio
    shown = text(structure)
    assert "СТРУКТУРА · Всё вместе (2 счёта и 1 свой портфель)" in shown and "в RUB" in shown
    for name in ("Акции", "Облигации", "Драгметаллы", "Денежные средства"):  # every class with what it is worth
        assert re.search(rf"{name}\s+[\d\s,.]+₽\s+\d+,\d\d%", shown), name  # with its NBSPs
    assert "⣿" in shown and "Итого" in shown  # the circle
    assert "Tab вкладка   a другой портфель   r обновить" in shown and "q выход" in shown
    # `a` goes round the sources here as on the first tab: everything together, each account, then the own portfolio
    assert "СТРУКТУРА · Брокерский счёт" in text(account) and "СТРУКТУРА · ИИС" in text(iis)
    assert "СТРУКТУРА · Свой портфель · gold" in text(own)
    assert "Драгметаллы" in text(own) and "Акции" not in text(own)
    assert "ПОРТФЕЛЬ · Свой портфель · gold" in text(back)  # and the choice stays when Tab comes back

    # 1, 2, 3, Tab, → and ← go round all three tabs
    for keys, title in (
        (["2"], "КОТИРОВКИ"),
        (["3"], "СТРУКТУРА"),
        (["3", "1"], "ПОРТФЕЛЬ"),
        (["2", "right"], "СТРУКТУРА"),  # → goes on to the next tab
        (["3", "left"], "КОТИРОВКИ"),  # ← back to the one before
        (["3", "tab"], "ПОРТФЕЛЬ"),  # Tab goes round: the third tab is followed by the first
    ):
        assert title in text(session(service, keys)[-1]), keys


@pytest.mark.parametrize("size", ((32, 10), (40, 10), (60, 12), (64, 14), (80, 20), (100, 24), (200, 60)))
def test_the_structure_tab_fits_the_terminal(service, alone, size):
    frames = session(service, ["3", "a", "a", "a", "a", "tab", "backtab"], size=size)
    assert all(len(frame) == size[1] for frame in frames)
    assert all(dwidth(line) <= size[0] for frame in frames for line in frame)
    assert all("q выход" in text(frame) for frame in frames[1:])  # how to leave is named at every width
    assert all("3" in frame[1] for frame in frames[1:])  # the third tab is on the tabs row, however narrow
    for frame in (frames[1], frames[4], frames[-1]):  # opened, then through every source, then back with ←
        assert "СТРУКТУРА" in text(frame) and any(name in text(frame) for name in ("Акции", "Драгметаллы"))
    assert "ПОРТФЕЛЬ" in text(frames[-2]) and "КОТИРОВКИ" not in text(frames[-2])  # Tab from the third tab: the first


def test_money_has_no_chart(service, alone):
    frames = session(service, ["down"] * 5 + ["enter"])  # five securities, then the money
    assert "У денег нет графика" in text(frames[6])


def test_q_closes_from_everywhere_but_is_a_letter_in_a_search(service, alone):
    assert len(session(service, ["q"])) == 1  # the portfolio tab
    assert len(session(service, ["tab", "Q"])) == 2  # the quotes tab
    assert len(session(service, ["enter", "q"])) == 3  # a chart: the list, the loading, the chart itself
    frames = session(service, ["tab", "/", "q", "q", "esc", "q"])
    assert "Поиск: qq▏" in text(frames[4]) and len(frames) == 6  # typed, not pressed: then it closes the screen


def test_search_finds_an_instrument_and_enter_opens_its_chart(service, alone):
    frames = session(service, ["tab", "/", "г", "а", "з", "enter", "enter", "esc", "esc"])
    texts = [text(frame) for frame in frames]
    assert "Поиск: газ▏" in texts[5] and "Enter найти · Esc отмена" in texts[5]
    found = [number for number, shown in enumerate(texts) if "Найдено по запросу «газ»" in shown]
    chart = [number for number, shown in enumerate(texts) if "GAZP_TQBR · Газпром" in shown]
    results = [line for line in texts[found[0]].split("\n") if "GAZP" in line]
    assert [line.split()[0] for line in results] == ["GAZP_TQBR", "GAZP_SPBXM"]  # one paper, two boards: named
    assert "закр" in texts[chart[-1]]  # named while its candles are being read, then drawn
    assert found[0] < chart[0] and chart[-1] < found[-1] < len(texts) - 1  # back from the chart: the results are there
    assert "Найдено по запросу" not in texts[-1]  # and Escape returns to the usual list


def test_a_search_that_finds_nothing_and_one_that_is_abandoned(service, alone):
    frames = session(service, ["tab", "/", "z", "z", "z", "enter", "/", "a", "esc"])
    nothing = text(frames[7])
    assert "По запросу «zzz» ничего не найдено" in nothing and "Инструментов нет." in nothing
    assert "Поиск: a▏" in text(frames[9])
    assert "Поиск" not in text(frames[10]) and "Инструментов нет." in text(frames[10])  # the list is left as it was


def test_a_failed_refresh_keeps_the_old_data_and_says_what_happened(service, fake, alone):
    terminal = tui.Scripted([])
    screen = tui.Screen(service, terminal, pal=Palette(False))
    screen.reload()
    fake.failures = [(503, {"code": 14, "message": ""})] * 3  # the client's own retries included
    screen.handle("r")
    said = text(terminal.frames[-1])
    assert "Данные читаются заново…" in said and "AAPL" in said  # on the screen while the data is being read
    last = text(screen.frame())
    assert "Сервис временно недоступен" in last and "AAPL" in last and screen.view is None
    fake.failures = []
    screen.handle("r")
    assert "Сервис временно недоступен" not in text(screen.frame())  # and the next refresh that works forgets it


def test_when_nothing_can_be_loaded_the_screen_leaves_at_once(service, fake, alone):
    fake.failures = [(401, {"code": 16, "message": "bad token", "description": "40003"})]
    with pytest.raises(CliError):
        tui.run(service, tui.Scripted([]), pal=Palette(False))


@pytest.mark.parametrize("size", ((32, 10), (40, 10), (60, 12), (64, 14), (80, 20), (100, 24), (200, 60)))
def test_every_frame_fits_the_terminal(service, alone, size):
    frames = session(service, ["down", "tab", "down", "enter", "s", "v", "esc", "a"], size=size)
    assert len(frames) == 10  # among them the row that says the chart is being loaded, and the last one after `a`
    assert all(len(frame) == size[1] for frame in frames)
    assert all(dwidth(line) <= size[0] for frame in frames for line in frame)
    assert "q выход" in text(frames[-1])  # how to leave is named at every width
    if size[0] == 32:  # no plot fits in so narrow a terminal: said on the screen, not thrown
        assert all("колонок" in text(frame) and "q выход" in text(frame) for frame in frames[5:8])
    else:
        assert all("Esc назад" in text(frame) and "q выход" in text(frame) for frame in frames[5:8])


def test_the_data_is_read_again_in_time_unless_something_is_open(service, alone):
    class Clock:
        now = datetime(2026, 12, 6, 12, tzinfo=UTC)

        def __call__(self) -> datetime:
            return self.now

    clock = Clock()
    screen = tui.Screen(service, tui.Scripted([]), pal=Palette(False), clock=clock)
    screen.reload()
    assert not screen.due(timedelta(minutes=1))
    clock.now += timedelta(minutes=2)
    assert screen.due(timedelta(minutes=1))
    screen.search = ""  # a search is being typed: the list under it must not change
    assert not screen.due(timedelta(minutes=1))
    screen.search = None
    screen.handle("down")
    screen.handle("enter")  # a chart is open
    assert screen.view is not None and screen.due(timedelta(minutes=1)) is False
    screen.handle("esc")
    assert screen.view is None and screen.due(timedelta(minutes=1))


def test_colors_mark_the_chosen_line_and_the_active_tab(service, alone):
    terminal = tui.Scripted(["down", "tab"], size=(120, 30))
    tui.run(service, terminal, pal=Palette(True))

    def marked(frame: list[str]) -> list[str]:
        return [line for line in frame if "\x1b[7m" in line]

    first, second, third = terminal.frames
    assert [len(marked(frame)) for frame in terminal.frames] == [
        2,
        2,
        2,
    ]  # the chosen line and the active tab: nothing else
    assert "AAPL" in next(line for line in marked(first) if "Портфель" not in line)
    assert "LKOH" in next(line for line in marked(second) if "Портфель" not in line)  # the arrow moved the mark down
    assert "AAPL" in next(
        line for line in marked(third) if "Портфель" not in line
    )  # in the quotes: what is held comes first
    tabs = next(line for line in first if "1 Портфель" in line and "2 Котировки" in line)
    assert "\x1b[7m\x1b[1m 1 Портфель " in tabs and "\x1b[7m 2 Котировки" not in tabs
    tabs = next(line for line in third if "1 Портфель" in line and "2 Котировки" in line)
    assert "\x1b[7m\x1b[1m 2 Котировки " in tabs and "\x1b[7m\x1b[1m 1 Портфель" not in tabs


# ---- everything together -------------------------------------------------------------------------


def test_combine_counts_every_paper_once(service):
    broker = service.portfolio(service.select_account("4011111111"))
    iis = service.portfolio(service.select_account("4022222222"))
    both = combine([broker, iis], "RUB")
    sber = next(row for row in both.rows if row.ticker == "SBER")
    assert sber.qty == 170 and sber.avg_price == Decimal("257.41") and sber.pnl == 6620
    assert sber.value_pf == Decimal("50380.00") and sber.pnl_pct == Decimal("17.0118")  # against the average price
    assert sber.blocked == 10  # blocked in one account, free in the other
    rub = next(row for row in both.cash if row.currency == "RUB")
    assert rub.qty == Decimal("13345.67") and rub.value_pf == Decimal("13345.67")
    assert both.total == data.TOTAL + 6200 and both.expected_yield == data.EXPECTED_YIELD + 200
    assert both.securities_cost == Decimal("350200.50") and both.missing_rates == set()
    assert both.account.id == "all" and both.account.title == "Всё вместе (2 счёта)"

    own = service.custom_portfolio(
        custom.parse("more", {"cash": {"RUB": "100"}, "positions": [{"symbol": "SBER", "qty": "10", "price": "300"}]})
    )
    everything = combine([broker, iis, own], "RUB")
    sber = next(row for row in everything.rows if row.ticker == "SBER")
    assert sber.qty == 180 and sber.avg_price == Decimal("259.78")  # (150×258.40 + 20×250 + 10×300) / 180
    rub = next(row for row in everything.cash if row.currency == "RUB")
    assert rub.qty == Decimal("13445.67")  # the broker's rubles and the user's own, one sum
    assert everything.account.title == "Всё вместе (2 счёта и 1 свой портфель)"


def test_what_is_unknown_anywhere_stays_unknown(service):
    priced = service.portfolio(service.select_account("4011111111"))
    lost = service.custom_portfolio(custom.parse("eur", {"cash": {"EUR": "5"}, "positions": []}))
    both = combine([priced, lost], "RUB")
    euro = [row for row in both.cash if row.currency == "EUR"]
    assert len(euro) == 1 and euro[0].qty == Decimal(355) and euro[0].value_pf is None
    # the broker's euro is priced by the broker, five euro of the user's own are not: the sum of the class is unknown
    assert both.missing_rates == {"EUR"} and both.totals["currency"] is None


def test_combine_of_nothing_is_an_empty_portfolio():
    empty = combine([], "RUB")
    assert empty.rows == [] and empty.total == 0 and empty.expected_yield == 0
    assert empty.account.title == "Всё вместе"


def test_blended_average_is_no_finer_than_its_prices():
    third = blended([(1, Decimal("250")), (2, Decimal("260"))], 3)
    assert third == Decimal("256.67") and -third.as_tuple().exponent == 2  # (250 + 2 × 260) / 3, in kopecks
    assert blended([(1, Decimal("257.5")), (1, Decimal("250"))], 2) == Decimal("253.75")
    assert blended([(1, Decimal("250")), (1, Decimal("260"))], 2) == Decimal("255.00")  # never coarser than kopecks
    assert blended([(1, Decimal("0.1234"))], 1) == Decimal("0.1234")
    assert blended([(1, Decimal("9736")), (1, Decimal("9707"))], 2) == Decimal("9721.50")  # the odd kopeck is kept
    assert blended([(1, None), (1, Decimal("5"))], 2) is None
    assert blended([(1, Decimal("5"))], 0) is None


# ---- the commands ---------------------------------------------------------------------------------


def test_everything_together_from_the_command_line(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM:1@9736", "--cash", "RUB=100")
    capsys.readouterr()
    assert env.run("portfolio", "-a", "all") == 0
    out = capsys.readouterr().out
    assert "ПОРТФЕЛЬ · Всё вместе (2 счёта и 1 свой портфель) · all" in out
    assert "170 шт" in out and f"257,41{RUB}" in out and f"552{NBSP}206,92{RUB}" in out  # the classes' sums, added
    assert f"+64{NBSP}379,75{RUB}" in out and "Старый счёт" not in out  # the closed account is not counted

    assert env.run("portfolio", "-a", "all", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"] == {"id": "all", "name": "Всё вместе (2 счёта и 1 свой портфель)", "type": "all"}
    assert len(payload["positions"]) == 10 and payload["problems"] == []  # six securities, four currencies

    assert env.run("use", "all") == 0
    assert "всё вместе" in capsys.readouterr().out
    assert env.run("portfolio") == 0 and "Всё вместе" in capsys.readouterr().out

    (env.home / "config" / "portfolios" / "broken.json").write_text("{oops", encoding="utf-8")
    assert env.run("portfolio", "-a", "all") == 0
    out = capsys.readouterr().out
    assert "Пропущено: broken.json:" in out and "GLDRUB_TOM" in out  # said, and the rest is still shown
    assert env.run("custom", "add", "all", "SBER:1@5") == 1
    assert "Недопустимое имя" in capsys.readouterr().err  # "all" means everything together


def test_screen_needs_a_terminal(env, capsys):
    assert env.run("ui") == 1
    err = capsys.readouterr().err
    assert "нужен терминал" in err and "ti --help" in err


# ---- a real terminal ------------------------------------------------------------------------------


def in_a_pty(
    argv: list[str], waited_for: bytes, *typed: bytes, signal_to_send: int | None = None
) -> tuple[int, bytes, bool]:
    """Run a command in a pseudo-terminal, type into it or send it a signal.

    Tells the exit code, what was drawn, and whether the terminal was put back as it was found.
    """
    master, slave = pty.openpty()
    name = os.ttyname(slave)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
    before = termios.tcgetattr(slave)
    process = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)  # the parent speaks through the master side only
    seen = b""
    deadline = time.monotonic() + 60

    def read_some() -> bytes:
        ready, _, _ = select.select([master], [], [], 1)
        if not ready:
            return b""
        try:
            return os.read(master, 65536)
        except OSError:  # the other end is closed: nothing more will come
            return b""

    try:
        while time.monotonic() < deadline and waited_for not in seen and process.poll() is None:
            seen += read_some()
        for key in typed:
            os.write(master, key)
            time.sleep(0.4)
        if signal_to_send is not None:
            process.send_signal(signal_to_send)
        while time.monotonic() < deadline and process.poll() is None:
            chunk = read_some()
            seen += chunk
            if not chunk:
                time.sleep(0.05)
        code = process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    with open(name, "rb") as reopened:  # the slave end, as the terminal was left
        restored = termios.tcgetattr(reopened) == before
    os.close(master)
    return code, seen, restored


@pytest.mark.parametrize("last_key", [b"q", b"\x03"], ids=["q", "ctrl-c"])
def test_the_real_terminal_is_drawn_and_put_back(env, monkeypatch, last_key):
    monkeypatch.setenv("TERM", "xterm-256color")
    argv = [sys.executable, "-m", "tinvest_cli", "ui", "--base-url", env.url]
    code, seen, restored = in_a_pty(argv, "q выход".encode(), last_key)
    assert code == 0 and restored
    assert b"\x1b[?1049h" in seen and b"\x1b[?1049l" in seen  # the alternate buffer was entered, and left
    assert "ПОРТФЕЛЬ · Всё вместе".encode() in seen and b"Traceback" not in seen


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_signal_closes_the_screen_and_puts_the_terminal_back(env, monkeypatch, number):
    monkeypatch.setenv("TERM", "xterm-256color")
    argv = [sys.executable, "-m", "tinvest_cli", "ui", "--base-url", env.url]
    code, seen, restored = in_a_pty(argv, "q выход".encode(), signal_to_send=number)
    assert code == 128 + number and restored  # as a shell tells a killed command, but after leaving the screen
    assert b"\x1b[?1049l" in seen and b"Traceback" not in seen


def test_ti_alone_opens_the_screen_and_tab_moves_to_the_quotes(env, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TINVEST_BASE_URL", env.url)
    code, seen, restored = in_a_pty([sys.executable, "-m", "tinvest_cli"], "q выход".encode(), b"\t", b"q")
    assert code == 0 and restored
    assert "КОТИРОВКИ".encode() in seen  # the second tab, after Tab


def test_the_real_screen_opens_on_the_portfolio_chosen_by_use(env, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("TINVEST_BASE_URL", env.url)
    env.run("custom", "add", "gold", "GLDRUB_TOM:2@9736")
    env.run("use", "gold")
    code, seen, restored = in_a_pty([sys.executable, "-m", "tinvest_cli"], "q выход".encode(), b"q")
    assert code == 0 and restored
    assert "ПОРТФЕЛЬ · Свой портфель · gold".encode() in seen and b"Traceback" not in seen


def test_escape_typed_together_with_the_next_key_is_not_lost(env, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    argv = [sys.executable, "-m", "tinvest_cli", "ui", "--base-url", env.url]
    # Escape, the search key and two letters in one write: what a paste, or a fast hand, sends
    code, seen, restored = in_a_pty(argv, "q выход".encode(), b"\t", b"\x1b/\xd1\x81\xd0\xb1", b"\x1b", b"q")
    assert code == 0 and restored
    assert "Поиск: сб▏".encode() in seen


def test_a_bonds_chart_shows_what_was_paid_for_it_and_its_quotes_are_in_percent(service, fake, alone):
    fake.candles = data.daily_candles("98.6", "99.1")  # every instrument near a hundred: the level of a bond
    screen = tui.Screen(service, tui.Scripted([]))  # only to learn on which line the bond is
    screen.reload()
    row = next(number for number, line in enumerate(screen._positions()) if line.ticker == "SU26207RMFS4")
    assert re.search(r"SU26207RMFS4.*облигация\s+99,196%", text(session(service, ["tab"])[1]))  # quoted in percent
    chart = text(session(service, ["down"] * row + ["enter"])[-1])
    assert "SU26207RMFS4_TQOB · ОФЗ 26207" in chart and "закр 99,10%" in chart and "мин 98,60%" in chart
    assert f"┄ средняя 987,50{NBSP}₽" in chart and "графика)" not in chart  # what was paid for the five bonds
    assert re.search(r"^ *98,75 ┤", chart, re.M)  # the line among the candles, at 98,75 percent of the nominal
