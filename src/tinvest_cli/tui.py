"""The interactive screen: ``ti`` in a terminal, with a tab for the portfolio, one for quotes and one for the
structure of the portfolio.

No library is involved: the alternate screen buffer, the keyboard read raw, and the whole frame redrawn whenever
something changes.
"""

from __future__ import annotations

import codecs
import os
import re
import select
import signal
import sys
import textwrap
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from .ansi import BOLD, DIM, GREEN, RED, REVERSE, Palette
from .errors import ApiError, CliError
from .format import (
    DASH,
    Cell,
    cut,
    dwidth,
    fmt_money,
    fmt_pct,
    fmt_qty,
    fmt_quote,
    price_decimals,
    table,
    truncate,
)
from .icons import icon
from .models import KIND_LABELS, KIND_UNITS, Instrument, shown_kind
from .pie import render_structure
from .service import (
    EVERYTHING,
    Chart,
    Portfolio,
    Row,
    Source,
    TinkoffService,
    combine,
    paid,
    same_paper,
    sort_rows,
)
from .values import UTC, to_msk
from .views import draw_chart, notes

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - Windows has no terminal interface of this kind
    termios = None
    tty = None

TABS = ("Портфель", "Котировки", "Структура")
PERIODS = (
    ("1 день", timedelta(days=1)),
    ("5 дней", timedelta(days=5)),
    ("1 месяц", timedelta(days=30)),
    ("3 месяца", timedelta(days=90)),
    ("6 месяцев", timedelta(days=180)),
    ("1 год", timedelta(days=365)),
    ("вся история", None),
)
DEFAULT_PERIOD = 5
# What the quotes tab lists besides everything that is held: the index, the biggest Russian share, gold, the dollar.
MARKET = ("IMOEX", "SBER", "GLDRUB_TOM", "USD000UTSTOM", "LKOH", "AAPL", "TMON")
CHROME = 4  # screen rows the frame itself takes: the heading, the tabs, the rule under them and the status line
FOUND = 15  # how many instruments a search lists
BACK = ("esc", "enter", "backspace")  # what closes the chart
ICONS_FROM = 60  # narrower than this the icon gives way, as the other columns do


class Keys:
    """Turns what the terminal sends into key names: ``up``, ``enter``, ``esc``, or the character typed."""

    _SEQUENCES = {
        "\x1b[A": "up",
        "\x1b[B": "down",
        "\x1b[C": "right",
        "\x1b[D": "left",
        "\x1b[Z": "backtab",
        "\x1bOA": "up",
        "\x1bOB": "down",
        "\x1bOC": "right",
        "\x1bOD": "left",
    }
    _NAMED = {
        "\r": "enter",
        "\n": "enter",
        "\t": "tab",
        "\x7f": "backspace",
        "\x08": "backspace",
        "\x03": "quit",  # Ctrl-C: the terminal is raw, so no signal comes by itself
        "\x04": "quit",  # Ctrl-D
    }
    # what the terminal sends: a CSI sequence (Escape, "[", parameters, a final byte), an SS3 one (Escape, "O"),
    # an Escape and the key that came in the same read, or one character
    _TOKENS = re.compile(r"\x1b\[[0-9;:<=>?]*[\x40-\x7e]|\x1bO[\x40-\x7e]|\x1b[^\[O\x1b]|[\s\S]")
    _HEAD = re.compile(r"(?:\x1b\[[0-9;:<=>?]*|\x1b\[|\x1bO|\x1b)$")

    def __init__(self) -> None:
        self._pending = ""  # what may be the beginning of an escape sequence

    def push(self, text: str) -> list[str]:
        """The keys read in ``text``; the beginning of an escape sequence waits for what follows it."""
        buffer, self._pending = self._pending + text, ""
        held = self._HEAD.search(buffer)
        if held:
            self._pending, buffer = held[0], buffer[: held.start()]
        return [key for token in self._TOKENS.findall(buffer) for key in self._keys_of(token)]

    def idle(self) -> str | None:
        """Nothing has followed what was read: a lone Escape is an Escape then; a broken sequence is dropped."""
        pending, self._pending = self._pending, ""
        return "esc" if pending == "\x1b" else None

    @classmethod
    def _keys_of(cls, token: str) -> list[str]:
        if token in cls._SEQUENCES:
            return [cls._SEQUENCES[token]]
        if token in cls._NAMED:
            return [cls._NAMED[token]]
        if token.startswith("\x1b"):
            # Escape, with the key that came in the same read; a longer sequence is nobody's key
            if len(token) == 1:
                return ["esc"]
            return ["esc", *cls._keys_of(token[1:])] if len(token) == 2 else []
        return [cls._NAMED.get(token, token)]


class Terminal:
    """Raw keyboard and the alternate screen; whatever happens, the terminal is left as it was found."""

    def __init__(self, inp=None, out=None) -> None:
        self.inp = sys.stdin if inp is None else inp
        self.out = sys.stdout if out is None else out
        self._saved: list | None = None
        self._keys = Keys()
        self._queue: list[str] = []
        self._drawn: list[str] | None = None  # what is on the screen now, to not draw the same again
        self._signals: dict[int, object] = {}
        self._decode = codecs.getincrementaldecoder("utf-8")("replace")

    @property
    def size(self) -> tuple[int, int]:
        try:
            measured = os.get_terminal_size(self.out.fileno())
        except OSError:  # nothing to ask: a usual window
            measured = os.terminal_size((120, 36))
        return max(20, measured.columns), max(10, measured.lines)

    def __enter__(self) -> Terminal:
        if termios is None or not self.inp.isatty() or not self.out.isatty():
            raise CliError(
                "Экрану с вкладками нужен терминал",
                hint="Откройте ti в окне терминала на macOS или Linux. Разовые команды: ti --help",
            )
        self._saved = termios.tcgetattr(self.inp.fileno())
        tty.setraw(self.inp.fileno())
        self.out.write("\x1b[?1049h\x1b[2J\x1b[?25l")  # the alternate buffer, cleared, with no cursor
        self.out.flush()
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH):  # a signal must not leave the screen as is
            self._signals[number] = signal.signal(number, self._on_signal)
        return self

    def __exit__(self, *exc: object) -> None:
        for number, previous in self._signals.items():
            signal.signal(number, previous)
        self._signals = {}
        self._drawn = None
        self.out.write("\x1b[?25h\x1b[?1049l")
        self.out.flush()
        if self._saved is not None:
            termios.tcsetattr(self.inp.fileno(), termios.TCSADRAIN, self._saved)
            self._saved = None

    def _on_signal(self, number: int, frame: object) -> None:
        if number == signal.SIGWINCH:
            self._drawn = None  # the window is of another size now: everything is drawn again
        else:
            raise SystemExit(128 + number)  # out through the `with`: the terminal is put back

    def read_key(self, timeout: float) -> str | None:
        """The next key press, if one comes within ``timeout`` seconds."""
        if self._queue:
            return self._queue.pop(0)
        if not select.select([self.inp], [], [], timeout)[0]:
            return self._keys.idle()
        try:
            raw = os.read(self.inp.fileno(), 4096)
        except OSError:
            raw = b""
        if not raw:
            return "quit"  # the input is closed: nobody can use the screen any more
        self._queue = self._keys.push(self._decode.decode(raw))
        return self._queue.pop(0) if self._queue else None

    def draw(self, lines: Sequence[str]) -> None:
        """The whole frame at once: every row is cleared to its end first, so nothing of the old frame stays."""
        width, height = self.size
        rows = [cut(line, width) for line in lines[:height]]
        rows += [""] * (height - len(rows))
        if rows == self._drawn:  # nothing has changed since the last time: the screen is left alone
            return
        self._drawn = rows
        self.out.write("\x1b[H" + "\r\n".join("\x1b[K" + row for row in rows))
        self.out.flush()


class Scripted:
    """A terminal for tests: the keys are written in advance, every frame is kept, the size never changes."""

    def __init__(self, keys: Sequence[str] = (), size: tuple[int, int] = (120, 36)) -> None:
        self.size = size
        self.frames: list[list[str]] = []
        self._keys = list(keys)

    def read_key(self, timeout: float) -> str | None:
        return self._keys.pop(0) if self._keys else "quit"

    def draw(self, lines: Sequence[str]) -> None:
        width, height = self.size
        self.frames.append([cut(line, width) for line in lines[:height]])


@dataclass
class Item:
    """A line of the quotes list: an instrument, and whether it is held in a portfolio."""

    instrument: Instrument
    held: bool = False


@dataclass
class View:
    """The chart that is open: its instrument, its candles or what is wrong with them, and what was paid for it."""

    instrument: Instrument
    chart: Chart | None = None
    problem: str | None = None
    average: Decimal | None = None  # the average price of the position, drawn as a line; None when nothing is held


def _one_line(left: str, right: str, width: int, pal: Palette, *style: int) -> str:
    """Two texts in one screen row. When both do not fit, the right one is cut to a third of the row, then the left."""
    room = width - min(dwidth(right), max(0, width // 3)) - 2
    if room < 6:
        return pal.wrap(cut(right, width), DIM)
    text = cut(left, room)
    kept = cut(right, width - dwidth(text) - 2)
    return pal.wrap(text, *style) + " " * (width - dwidth(text) - dwidth(kept)) + pal.wrap(kept, DIM)


def _wrapped(text: str, width: int) -> list[str]:
    """A sentence as rows of at most ``width`` columns; a sum with its non-breaking space stays whole."""
    kept = text.replace("\u00a0", "\x00")
    rows = textwrap.wrap(kept, width, break_long_words=False, break_on_hyphens=False)
    return [cut(row.replace("\x00", "\u00a0"), width) for row in rows] or [""]


def _joined(parts: Sequence[str], width: int) -> str:
    """The parts on one line of ``width``; when they do not fit, the last ones are the first to go."""
    while len(parts) > 1 and dwidth("   ".join(parts)) > width:
        parts = parts[:-1]
    return cut("   ".join(parts), width)


def _hints(parts: Sequence[str], leaving: str, width: int, pal: Palette) -> str:
    """What can be pressed, on one line with how to leave: that never gives way."""
    return _one_line(" " + _joined(parts, width - dwidth(leaving) - 4), leaving, width, pal, DIM)


def _decimals(rows: Sequence[Row]) -> dict[str, int]:
    decimals: dict[str, int] = {}
    for row in rows:
        decimals[row.currency] = max(decimals.get(row.currency, 0), price_decimals(row.avg_price, row.price))
    return decimals


def _fitted(
    headers: Sequence[str],
    body: Sequence[list[Cell]],
    names: Sequence[str],
    width: int,
    pal: Palette,
    *,
    name_at: int = 1,
) -> list[str]:
    """A table whose name column, the second one unless ``name_at`` says otherwise, takes the width the rest leave."""
    widths = [max(dwidth(head), max(dwidth(line[index].text) for line in body)) for index, head in enumerate(headers)]
    room = width - 2 - 2 * (len(headers) - 1) - sum(width for index, width in enumerate(widths) if index != name_at) - 2
    for line, name in zip(body, names, strict=True):
        line[name_at] = Cell(truncate(name, max(8, room)), line[name_at - 1].style)
    return table(headers, body, "<" * (name_at + 1) + ">" * (len(headers) - name_at - 1), pal)


class Screen:
    """What the tabs show and what has been pressed. It knows data and lines, nothing about terminals."""

    def __init__(
        self,
        service: TinkoffService,
        terminal: Terminal | Scripted,
        *,
        pal: Palette | None = None,
        currency: str = "RUB",
        clock: Callable[[], datetime] | None = None,
        icons: bool = True,
    ) -> None:
        self.service = service
        self.terminal = terminal
        self.pal = pal if pal is not None else Palette(True)
        self.currency = currency
        self.clock = clock or (lambda: datetime.now(UTC))
        self.icons = icons  # whether every line of an asset starts with its icon; `i` switches it
        self.tab = 0
        self.source = 0  # 0: everything together; then the sources one by one
        self.sources: list[Source] = []
        self.problems: list[str] = []
        self.portfolios: dict[str, Portfolio] = {}  # by the source's key, and EVERYTHING for them all together
        self.items: list[Item] = []
        self.found: list[Item] | None = None  # what the last search found, shown instead of the usual list
        self.query = ""
        self.prices: dict[str, tuple[Decimal, datetime | None]] = {}
        self.cursor = 0
        self.scroll = 0
        self.search: str | None = None  # not None: the search line is open, and this is what has been typed
        self.view: View | None = None
        # how charts are shown; they belong to the screen, not to the one that is open: the period, the line or
        # the candles and the volume chosen once are how every chart opened afterwards is drawn
        self.period = DEFAULT_PERIOD
        self.style = "line"
        self.volume = False
        self.message: str | None = None  # said in the status line until something else happens
        self.error = False
        self.loaded_at: datetime | None = None
        self._market: list[Instrument] | None = None  # the regulars of the quotes list, resolved once
        self._rows: list[Row] = []

    # ---- data ------------------------------------------------------------------------------------

    @property
    def key(self) -> str:
        """The key of the portfolio that is shown: ``all`` or one source's."""
        return EVERYTHING if self.source == 0 or not self.sources else self.sources[self.source - 1].key

    def paint(self) -> None:
        self.terminal.draw(self.frame())

    def reload(self) -> None:
        """Everything the tabs show, read anew from the API."""
        sources, problems = self.service.sources()
        portfolios = {source.key: self.service.load(source, self.currency) for source in sources}
        portfolios[EVERYTHING] = combine(list(portfolios.values()), self.currency, problems)
        self.portfolios, self.sources, self.problems = portfolios, sources, problems
        self.items = self._quotes()
        self.prices = self.service.last_prices(item.instrument.ident for item in self.items)
        self.loaded_at = self.clock()
        self.message, self.error = None, False
        self.service.cache.flush()

    def refresh(self) -> None:
        """Read the data again, saying so on the screen; a failure is said there too, and the old data stays."""
        self.say("Данные читаются заново…")
        self.paint()
        try:
            self.reload()
        except CliError as exc:
            self.say(exc.message, error=True)

    def _quotes(self) -> list[Item]:
        """The quotes list: everything held, then the market's regulars that this token can see."""
        if self._market is None:
            self._market = []
            for ticker in MARKET:
                try:
                    self._market.append(self.service.resolve(ticker))
                except CliError:
                    continue  # not for this token, or gone: the list simply goes without it
        items: list[Item] = []
        seen: set[str] = set()
        for row in sort_rows(self.portfolios[EVERYTHING].securities, "value"):  # the biggest holding first
            instrument = self._card(row)
            if instrument is not None and instrument.ident not in seen:
                seen.add(instrument.ident)
                items.append(Item(instrument, held=True))
        held = [item.instrument for item in items]
        for instrument in self._market:
            # another board of a paper that is held is no news: the held listing stays
            if instrument.ident not in seen and not any(same_paper(instrument, own) for own in held):
                seen.add(instrument.ident)
                items.append(Item(instrument))
        return items

    def _card(self, row: Row) -> Instrument | None:
        """The full card of a held position's instrument; None when the API does not know it."""
        try:
            found = self.service.instrument(row.uid, "INSTRUMENT_ID_TYPE_UID")
            return found or self.service.instrument(row.figi, "INSTRUMENT_ID_TYPE_FIGI")
        except ApiError:
            return None

    def say(self, text: str, *, error: bool = False) -> None:
        self.message, self.error = text, error

    def open_on_default(self) -> None:
        """After the first reading: what was chosen for the commands (``ti use``) is the portfolio shown first."""
        chosen = self.service.default_source()
        if chosen is not None:
            self.source = next(
                (number for number, source in enumerate(self.sources, start=1) if source.key == chosen.key), 0
            )

    def due(self, refresh: timedelta) -> bool:
        """Time to read the data again: not while a chart is open or a search is being typed."""
        quiet = self.view is None and self.search is None
        return quiet and self.loaded_at is not None and self.clock() - self.loaded_at > refresh

    # ---- keys ------------------------------------------------------------------------------------

    def handle(self, key: str) -> bool:
        """One key press. False when the screen must close."""
        if key == "quit":
            return False
        self.message, self.error = None, False  # what was said stays until something is pressed
        if self.search is not None:
            self._type(key)
        elif self.view is not None:
            if not self._in_chart(key):
                return False
        elif key in ("q", "Q"):
            return False
        elif key in ("tab", "right"):
            self.tab, self.cursor, self.scroll = (self.tab + 1) % len(TABS), 0, 0
        elif key in ("backtab", "left"):
            self.tab, self.cursor, self.scroll = (self.tab - 1) % len(TABS), 0, 0
        elif key.isdigit() and int(key) <= len(TABS):
            self.tab, self.cursor, self.scroll = int(key) - 1, 0, 0
        elif key == "r":
            self.refresh()
        elif key == "up":
            self.cursor = max(0, self.cursor - 1)
        elif key == "down":
            listed = self._list()
            if listed:
                self.cursor = min(len(listed) - 1, self.cursor + 1)
        elif key == "enter":
            self.open()
        elif self.tab in (0, 2) and key in ("a", "A"):
            self.source = (self.source + 1) % (len(self.sources) + 1)
            self.cursor = self.scroll = 0
        elif self.tab == 0 and key in ("i", "I"):
            self.icons = not self.icons
            self.say(f"Иконки: {'вкл' if self.icons else 'выкл'}. Запомнить: ti icons {'on' if self.icons else 'off'}")
        elif self.tab == 1 and key == "/":
            self.search = ""
        elif self.tab == 1 and key == "esc":
            self.found, self.cursor, self.query = None, 0, ""
        return True

    def _type(self, key: str) -> None:
        if key == "enter":
            self.query, self.search = self.search.strip(), None
            if self.query:
                self._search(self.query)
        elif key == "esc":
            self.search = None
        elif key == "backspace":
            self.search = self.search[:-1]
        elif len(key) == 1 and key.isprintable():
            self.search += key

    def _search(self, query: str) -> None:
        self.paint()
        try:
            found = self.service.search(query)[:FOUND]
            prices = self.service.last_prices(instrument.ident for instrument in found)
        except CliError as exc:
            self.say(exc.message, error=True)
            return
        self.found = [Item(instrument) for instrument in found]
        self.prices.update(prices)
        self.cursor = self.scroll = 0
        if not found:
            self.say(f"По запросу «{query}» ничего не найдено")

    def _in_chart(self, key: str) -> bool:
        """One key press with a chart open. False when the screen must close."""
        if key in ("q", "Q"):
            return False
        if key in BACK:
            self.view = None
        elif key == "left" and self.period > 0:
            self.period -= 1
            self._load_view()
        elif key == "right" and self.period < len(PERIODS) - 1:
            self.period += 1
            self._load_view()
        elif key == "s":
            self.style = "candles" if self.style == "line" else "line"
        elif key == "v":
            self.volume = not self.volume
        return True

    def _list(self) -> Sequence[Row] | Sequence[Item]:
        """What the arrows run along: the positions of the portfolio, or the quotes; the structure tab has no lines
        to choose."""
        if self.tab == 0:
            return self._positions()
        return self.found if self.found is not None else self.items if self.tab == 1 else []

    def _positions(self) -> list[Row]:
        """The lines of the portfolio tab: what is held, the biggest first, then the money."""
        pf = self.portfolios.get(self.key)
        self._rows = [*sort_rows(pf.securities, "value"), *sort_rows(pf.cash, "value")] if pf else []
        return self._rows

    def open(self) -> None:
        """Open the chart of the chosen line, if the line is an instrument."""
        listed = self._list()
        if not listed or not 0 <= self.cursor < len(listed):
            return
        chosen = listed[self.cursor]
        if isinstance(chosen, Row):
            if chosen.kind == "currency":
                self.say("У денег нет графика")
                return
            instrument = self._card(chosen)
            if instrument is None:
                self.say(f"Нет карточки инструмента {chosen.label}", error=True)
                return
            average = chosen.avg_price  # what this very portfolio paid, blended when everything is shown together
        else:
            instrument = chosen.instrument
            if not instrument.currency:  # a search result is a short card: the full one is read before drawing
                self.paint()
                instrument = self.service.instrument(*instrument.lookup) or instrument
            # the quotes belong to no single portfolio: the line is at what was paid everywhere together, if anything
            everything = self.portfolios.get(EVERYTHING)
            average = paid(everything, instrument) if everything else None
        self.view = View(instrument=instrument, average=average)
        self._load_view()

    def _load_view(self) -> None:
        view = self.view
        assert view is not None
        view.chart = view.problem = None
        self.paint()  # says that the candles are being read: the old chart must not pass for the new period
        try:  # no candles for this window, or a terminal too narrow for the plot: said on the screen, not thrown
            view.chart = self.service.chart(view.instrument, period=PERIODS[self.period][1], now=self.clock())
        except CliError as exc:
            view.problem = " ".join(filter(None, (exc.message, exc.hint)))
        self.service.cache.flush()

    # ---- lines -----------------------------------------------------------------------------------

    def _source_title(self) -> str:
        if self.source == 0 or not self.sources:
            account = self.portfolios[EVERYTHING].account
            return account.name or account.type_label
        return self.sources[self.source - 1].label

    def _position_cells(
        self,
        number: int,
        row: Row,
        money: str,
        decimals: dict[str, int],
        average: bool,
        prices: bool,
        worth: bool,
        share: bool,
        mark: bool,
    ) -> list[Cell]:
        """The cells of one position; a line of money has no prices and no profit."""
        pal = self.pal
        chosen = pal.inverse if number == self.cursor else ""
        is_money = row.kind == "currency"
        cells = [
            *([Cell(icon(row.kind, row.color, pal), chosen)] if mark else []),  # the icon comes first
            Cell(row.currency if is_money else row.label or DASH, pal.bold + chosen),
            Cell("", chosen),
            Cell(
                fmt_money(row.qty, row.currency) if is_money else fmt_qty(row.qty) + KIND_UNITS.get(row.kind, ""),
                chosen,
            ),
        ]
        if average:
            cells.append(
                Cell(
                    DASH if is_money else fmt_money(row.avg_price, row.currency, decimals.get(row.currency, 2)),
                    chosen,
                )
            )
        if prices:
            cells.append(
                Cell(DASH if is_money else fmt_money(row.price, row.currency, decimals.get(row.currency, 2)), chosen)
            )
        if worth:
            cells.append(Cell(fmt_money(row.value_pf, money), chosen))
        cells.append(Cell(DASH if is_money else fmt_money(row.pnl, money, sign=True), pal.of_change(row.pnl) + chosen))
        cells.append(Cell(DASH if is_money else fmt_pct(row.pnl_pct), pal.of_change(row.pnl_pct) + chosen))
        if share:
            cells.append(Cell(fmt_pct(row.weight, sign=False), chosen))
        return cells

    def _portfolio_lines(self, pf: Portfolio, width: int) -> tuple[list[str], int]:
        """The positions with their profit, the biggest first; and the line of the chosen one."""
        pal, money = self.pal, pf.currency
        self._positions()
        self.cursor = min(self.cursor, max(0, len(self._rows) - 1))
        profit = pal.paint(
            f"Прибыль {fmt_money(pf.expected_yield, money, sign=True)} ({fmt_pct(pf.pnl_pct)})",
            pal.of_change(pf.expected_yield),
        )
        summary = _joined(
            (
                profit,
                f"Стоимость {fmt_money(pf.total, money)}",
                f"Себестоимость {fmt_money(pf.securities_cost, money)}",
                f"Деньги {fmt_money(pf.class_total('currency'), money)}",
            ),
            width,
        )
        if not self._rows:
            return [summary, "", "  Позиций нет."], 2
        # narrower than 76 columns: what a position is worth gives way to its profit, the point of the tab
        average, prices, worth, share = width >= 104, width >= 88, width >= 76, width >= 122
        mark = self.icons and width >= ICONS_FROM
        decimals = _decimals(self._rows)
        body = [
            self._position_cells(number, row, money, decimals, average, prices, worth, share, mark)
            for number, row in enumerate(self._rows)
        ]
        headers = (
            ([""] if mark else [])
            + ["Тикер", "Название", "Кол-во"]
            + (["Средняя"] if average else [])
            + (["Цена"] if prices else [])
            + (["Стоимость"] if worth else [])
            + ["P/L", "P/L %"]
            + (["Доля"] if share else [])
        )
        names = ["деньги" if row.kind == "currency" else row.name for row in self._rows]
        lines = [summary, "", *_fitted(headers, body, names, width, pal, name_at=1 + mark), *notes(pf, pal)]
        return lines, 4 + self.cursor  # past the summary, the empty line, the heading and the rule

    def _quotes_lines(self, width: int) -> tuple[list[str], int]:
        """The quotes list, or what the search found; and the line of the chosen one."""
        pal = self.pal
        listed = self.found if self.found is not None else self.items
        self.cursor = min(self.cursor, max(0, len(listed) - 1))
        head = [f"  Найдено по запросу «{self.query}»: {len(listed)}", ""] if self.found is not None else []
        if not listed:
            return [*head, "  Инструментов нет."], len(head)
        kind, when = width >= 100, width >= 84
        tickers = Counter(item.instrument.ticker for item in listed)
        body = []
        for number, item in enumerate(listed):
            instrument = item.instrument
            chosen = pal.inverse if number == self.cursor else ""
            price, moment = self.prices.get(instrument.figi) or self.prices.get(instrument.uid) or (None, None)
            # one paper is listed on several boards under one ticker: the board tells the lines apart
            named = instrument.full_ticker if tickers[instrument.ticker] > 1 else instrument.ticker
            cells = [
                Cell(("● " if item.held else "  ") + (named or instrument.figi or DASH), pal.bold + chosen),
                Cell("", chosen),
            ]
            if kind:
                cells.append(Cell(KIND_LABELS.get(shown_kind(instrument), instrument.kind), chosen))
            cells.append(Cell(fmt_quote(price, instrument.currency, bond=instrument.kind == "bond"), chosen))
            if when:
                cells.append(Cell(to_msk(moment).strftime("%d.%m.%y %H:%M") if moment else DASH, chosen))
            body.append(cells)
        headers = ["Тикер", "Название"] + (["Тип"] if kind else []) + ["Цена"] + (["Время (МСК)"] if when else [])
        lines = [*head, *_fitted(headers, body, [item.instrument.name for item in listed], width, pal)]
        return lines, len(head) + 2 + self.cursor  # past the headings and the rule

    def _chart_lines(self, view: View, width: int, room: int) -> list[str]:
        pal, now = self.pal, self.clock()
        name = cut(pal.wrap(f"{view.instrument.full_ticker} · {view.instrument.name}", BOLD), width)

        def said(text: str) -> list[str]:  # the instrument is still named: it is known without its candles
            return [name, "", *("  " + row for row in _wrapped(text, max(10, width - 2)))]

        if view.problem:
            return said(pal.wrap(view.problem, RED))
        if view.chart is None:
            return said("График загружается…")

        def draw(plot: int) -> list[str]:  # one string per row: a heading that broke in two is two rows
            drawn = draw_chart(
                view.chart, pal, width, plot, style=self.style, volume=self.volume, now=now, average=view.average
            )
            return [piece for line in drawn for piece in line.split("\n")]

        try:
            overhead = len(draw(6)) - 6  # the heading, the axis, a remark about a quiet board: not the plot
            return draw(max(6, room - overhead))[:room]
        except CliError as exc:  # a terminal too narrow for the plot: said on the screen, and gone when it is wider
            return said(pal.wrap(" ".join(filter(None, (exc.message, exc.hint))), RED))

    def _tabs(self, width: int) -> str:
        """The row of tabs; in a narrow terminal the hint about Tab goes first, then the gaps shrink."""
        pal = self.pal
        cells = [
            pal.wrap(pal.wrap(f" {number} {name} ", BOLD), REVERSE)
            if number - 1 == self.tab
            else pal.wrap(f" {number} {name} ", DIM)
            for number, name in enumerate(TABS, start=1)
        ]
        hint = pal.wrap("    Tab — переключить", DIM)
        for gap in ("    ", "  ", " "):
            row = "  " + gap.join(cells)
            if dwidth(row) + dwidth(hint) <= width:
                return row + hint
        return row

    def _status(self, width: int) -> str:
        """The last row: what can be pressed here, or what has just happened; how to leave is always named."""
        pal = self.pal
        if self.search is not None:
            return _one_line(f" Поиск: {self.search}▏", "Enter найти · Esc отмена", width, pal)
        if self.message:
            return _one_line(" " + self.message, "q выход", width, pal, RED if self.error else GREEN)
        if self.view is not None:
            shown = "линия" if self.style == "candles" else "свечи"
            parts = [
                f"← → период: {PERIODS[self.period][0]}",
                f"s {shown}",
                f"v объём: {'вкл' if self.volume else 'выкл'}",
            ]
            leaving = "Esc назад   q выход"
        elif self.tab == 0:
            parts = ["↑↓ строка", "Enter график", "Tab вкладка", "a другой портфель", "i иконки", "r обновить"]
            leaving = "q выход"
        elif self.tab == 2:
            parts = ["Tab вкладка", "a другой портфель", "r обновить"]
            leaving = "q выход"
        else:
            parts = ["↑↓ выбор", "Enter график", "/ поиск", "Tab вкладка", "r обновить"]
            leaving = "q выход"
        return _hints(parts, leaving, width, pal)

    def frame(self) -> list[str]:
        """The whole screen: one string per row, as many rows as the terminal has."""
        width, height = self.terminal.size
        pal, now = self.pal, self.clock()
        room = max(1, height - CHROME)
        self.source = min(self.source, len(self.sources))
        if self.view is not None:
            title = "ГРАФИК"  # the chart names its instrument right under the tabs
            content, chosen = self._chart_lines(self.view, width, room), 0
        elif self.tab == 0:
            pf = self.portfolios.get(self.key) or combine([], self.currency)
            title = f"ПОРТФЕЛЬ · {self._source_title()}"
            content, chosen = self._portfolio_lines(pf, width)
        elif self.tab == 2:
            # the same portfolio as the first tab shows, the one `a` has chosen, cut into classes of asset
            pf = self.portfolios.get(self.key) or combine([], self.currency)
            title = f"СТРУКТУРА · {self._source_title()}"
            content, chosen = render_structure(pf, pal, width, room), 0
        else:
            title = "КОТИРОВКИ"
            content, chosen = self._quotes_lines(width)
        top = max(0, min(self.scroll, len(content) - room))
        if chosen < top:
            top = chosen
        elif chosen >= top + room:
            top = max(0, chosen - room + 1)
        self.scroll = top
        stamp = to_msk(now).strftime("%d.%m.%Y %H:%M МСК")
        fresh = f"обновлено {to_msk(self.loaded_at):%H:%M:%S}" if self.loaded_at is not None else ""
        money = self.tab in (0, 2) and self.view is None
        right = f"{'в ' + self.currency + ' · ' if money else ''}{stamp}" + (f" · {fresh}" if fresh else "")
        if fresh and dwidth(title) + dwidth(right) + 2 > width:  # narrow: when the data was read matters more than now
            right = f"{'в ' + self.currency + ' · ' if money else ''}{fresh}"
        lines = [_one_line(title, right, width, pal, BOLD), self._tabs(width), pal.wrap("─" * width, DIM)]
        lines += content[top : top + room]
        lines += [""] * (height - 1 - len(lines))
        return [*lines[: height - 1], self._status(width)]


def run(
    service: TinkoffService,
    terminal: Terminal | Scripted,
    *,
    pal: Palette | None = None,
    currency: str = "RUB",
    refresh: timedelta = timedelta(seconds=60),
    clock: Callable[[], datetime] | None = None,
    icons: bool = True,
) -> int:
    """The life of the screen: read the data, then answer the keys until it is time to go."""
    screen = Screen(service, terminal, pal=pal, currency=currency, clock=clock, icons=icons)
    screen.reload()  # a failure here leaves the screen at once and is reported like any other command's
    screen.open_on_default()  # the portfolio `ti use` chose is shown first, in place of everything together
    while True:
        terminal.draw(screen.frame())
        key = terminal.read_key(0.5)
        if key is None:  # nothing has been pressed for half a second
            if screen.due(refresh):
                screen.refresh()
            continue
        if not screen.handle(key):
            return 0
