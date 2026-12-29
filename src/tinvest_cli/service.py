from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .api import INTERVALS, Interval, TinkoffClient, auto_interval, warmup
from .cache import InstrumentCache
from .custom import find as find_own
from .custom import scan as scan_own
from .errors import AmbiguousInstrument, ApiError, CliError, InstrumentNotFound
from .models import (
    METAL_CODES,
    TOTAL_KEYS,
    Account,
    Candle,
    CustomPortfolio,
    Instrument,
    Purchase,
    cash_code,
    currency_code,
    dec,
    is_metal,
    kind_of,
    shown_kind,
)
from .values import UTC, iso, parse_ts, plural, quantize

_PREVIOUS_SESSIONS = timedelta(days=60)  # how far back the close of the session before the last one is looked for
_FIGI_RE = re.compile(r"^BBG[0-9A-Z]{9}$")
_UID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_TICKER_CLASS_RE = re.compile(r"^(?P<ticker>[^\s_:]+)[_:](?P<cls>\w+)$")
_FX_CANDIDATES = 3
# A ruble rate outside this range means the quote is in some other currency.
_RATE_SANITY = (Decimal("0.001"), Decimal("100000"))
# A last price is a quote only while it is fresh: a deal older than this says nothing about today, whether it is
# the rate of a currency pair or the price of an instrument.
STALE = timedelta(days=14)
# How far back a chart window may look for candles before the board counts as closed.
_MAX_SLIDE = timedelta(days=31)
EVERYTHING = "all"  # the selector that means every account and every own portfolio together

SORT_KEYS = ("value", "ticker", "name", "pnl", "pnl_pct", "weight", "kind")
_UNSET = object()  # "not given" for a field whose None means "unknown"


@dataclass(frozen=True)
class Source:
    """A portfolio that can be shown on its own: a broker's account or the user's own."""

    label: str
    account: Account | None = None
    own: CustomPortfolio | None = None

    @property
    def key(self) -> str:
        return self.own.name if self.own is not None else (self.account.id if self.account else "")


@dataclass
class Chart:
    """Candles of a window, with what is needed to draw them."""

    instrument: Instrument
    candles: list[Candle]  # from the warm-up onward; only those from ``since`` are drawn
    since: datetime
    interval: Interval
    ma_periods: list[int] = field(default_factory=list)
    # How much money one unit of the candles is: a bond is quoted in percent of its nominal, so a hundredth of
    # the nominal; None when the candles are in money themselves
    unit: Decimal | None = None

    @property
    def shown(self) -> list[Candle]:
        return [candle for candle in self.candles if candle.time >= self.since]


@dataclass
class Row:
    """One portfolio position with everything needed to display it."""

    kind: str
    figi: str
    uid: str
    ticker: str
    name: str
    currency: str
    qty: Decimal
    avg_price: Decimal | None
    price: Decimal | None
    value: Decimal | None  # qty × price in the instrument currency; for cash it is the amount itself
    pnl: Decimal | None  # expectedYield as reported by the API, in the portfolio currency
    pnl_pct: Decimal | None
    value_pf: Decimal | None  # value converted into the portfolio currency
    weight: Decimal | None  # share of the portfolio, %
    blocked: Decimal | None  # blocked pieces; None when the lot size is unknown or nothing is blocked
    expires: datetime | None = field(default=None)
    blocked_lots: Decimal | None = field(default=None)
    color: str = ""  # of the instrument's icon in the T-Investments app; empty: the kind's colour is used

    @property
    def label(self) -> str:
        return self.ticker or self.figi or self.uid or "—"

    def to_dict(self) -> dict:
        return {
            "ticker": self.ticker or None,
            "name": self.name or None,
            "type": self.kind,
            "figi": self.figi or None,
            "uid": self.uid or None,
            "currency": self.currency or None,
            "quantity": _num(self.qty),
            "average_price": _num(self.avg_price),
            "price": _num(self.price),
            "value": _num(self.value),
            "value_portfolio_currency": _num(self.value_pf, 2),
            "expected_yield": _num(self.pnl, 2),
            "pnl_pct": _num(self.pnl_pct, 4),
            "weight_pct": _num(self.weight, 4),
            "blocked": _num(self.blocked if self.blocked is not None else self.blocked_lots),
        }


@dataclass
class Portfolio:
    account: Account
    currency: str
    total: Decimal | None
    expected_yield: Decimal | None
    totals: dict[str, Decimal | None]  # per class, in the portfolio currency
    rows: list[Row]
    virtual_rows: list[Row]
    missing_rates: set[str]
    failed_instruments: int = 0
    unpriced: list[str] = field(default_factory=list)  # positions the API quotes no price for
    stale_prices: dict[str, datetime] = field(default_factory=dict)  # position -> the moment of its last deal
    unset_cost: int = 0  # positions without a purchase price: their profit is not known
    source: str = ""  # the file the user's own portfolio was read from
    problems: list[str] = field(default_factory=list)  # what went wrong on the way and was left out
    cost_basis: Any = _UNSET  # only where it cannot be derived from the totals: the user's own portfolio

    @property
    def cash(self) -> list[Row]:
        return [row for row in self.rows if row.kind == "currency"]

    @property
    def securities(self) -> list[Row]:
        return [row for row in self.rows if row.kind != "currency"]

    @property
    def securities_cost(self) -> Decimal | None:
        """Cost basis of the open positions: their value minus the unrealized profit."""
        if self.cost_basis is not _UNSET:
            return self.cost_basis
        if not self.securities:
            return Decimal(0)  # nothing is held: the cost is a known zero, and must not make a sum of it unknown
        cash = self.class_total("currency")
        if self.total is None or self.expected_yield is None or cash is None:
            return None
        cost = self.total - cash - self.expected_yield
        return cost if cost > 0 else None

    @property
    def pnl_pct(self) -> Decimal | None:
        cost = self.securities_cost
        if not cost or self.expected_yield is None:
            return None
        return quantize(self.expected_yield / cost * 100, 4)

    def class_total(self, kind: str) -> Decimal | None:
        if self.totals.get(kind) is not None:
            return self.totals[kind]
        rows = [row for row in self.rows if row.kind == kind]
        if rows and all(row.value_pf is not None for row in rows):
            return sum((row.value_pf for row in rows), Decimal(0))
        return None

    def to_dict(self) -> dict:
        return {
            "account": {"id": self.account.id, "name": self.account.name, "type": self.account.type},
            "currency": self.currency,
            "total_amount": _num(self.total, 2),
            "expected_yield": _num(self.expected_yield, 2),
            "pnl_pct": _num(self.pnl_pct, 4),
            "totals_by_type": {kind: _num(value, 2) for kind, value in self.totals.items()},
            "positions": [row.to_dict() for row in self.rows],
            "virtual_positions": [row.to_dict() for row in self.virtual_rows],
            "missing_fx_rates": sorted(self.missing_rates),
            "unpriced": list(self.unpriced),
            "source": self.source or None,
            "problems": list(self.problems),
        }


def _sum(*values: Decimal | None) -> Decimal | None:
    """The sum, or None when any part is unknown."""
    return None if any(value is None for value in values) else sum(values, Decimal(0))


def _known_total(*values: Decimal | None) -> Decimal | None:
    """The sum of what is known; None when nothing is."""
    known = [value for value in values if value is not None]
    return sum(known, Decimal(0)) if known else None


def blended(paid: Sequence[tuple[Decimal, Decimal | None]], qty: Decimal) -> Decimal | None:
    """The average price of several purchases: no finer than the finest of them, and no coarser than kopecks.

    None when any purchase does not name its price: an average of the known ones would not be honest.
    """
    if not qty or any(price is None for _, price in paid):
        return None
    places = max((2, *(max(0, -price.as_tuple().exponent) for _, price in paid)))
    total = sum((amount * price for amount, price in paid), Decimal(0))
    return (total / qty).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _merged(group: Sequence[Row]) -> Row:
    """One position out of several in one and the same paper, each held in its own portfolio."""
    first, *rest = group
    if not rest:
        return replace(first)  # a copy: the parts stay as they are
    qty = sum((row.qty for row in group), Decimal(0))
    average = blended([(row.qty, row.avg_price) for row in group], qty)
    price = next((row.price for row in group if row.price is not None), None)
    return replace(
        first,
        qty=qty,
        avg_price=average,
        price=price,
        value=_sum(*(row.value for row in group)),
        pnl=_sum(*(row.pnl for row in group)),
        pnl_pct=quantize((price / average - Decimal(1)) * 100, 4) if price is not None and average else None,
        value_pf=_sum(*(row.value_pf for row in group)),
        weight=None,
        blocked=_known_total(*(row.blocked for row in group)),
        expires=None,
        blocked_lots=_known_total(*(row.blocked_lots for row in group)),
    )


def _row_key(row: Row) -> tuple:
    """What makes two positions the same: the currency for money, the instrument for everything else."""
    if row.kind == "currency":
        return ("currency", row.currency)
    return (row.kind, row.uid or row.figi or (row.ticker, row.currency))


def combine(parts: Sequence[Portfolio], currency: str, problems: Sequence[str] = ()) -> Portfolio:
    """Several portfolios as one: what is held everywhere, with the same paper counted once.

    Everything is in one currency, so the figures add up; what is unknown anywhere stays unknown.
    """
    groups: dict[tuple, list[Row]] = defaultdict(list)
    for part in parts:
        for row in part.rows:
            groups[_row_key(row)].append(row)
    rows = [_merged(group) for group in groups.values()]

    totals: dict[str, Decimal | None] = {}
    for kind in dict.fromkeys(row.kind for part in parts for row in part.rows):
        amounts = [part.class_total(kind) for part in parts if any(row.kind == kind for row in part.rows)]
        totals[kind] = None if any(amount is None for amount in amounts) else sum(amounts, Decimal(0))
    total = _sum(*(part.total for part in parts))
    for row in rows:
        row.weight = quantize(row.value_pf / total * 100, 4) if row.value_pf is not None and total else None

    accounts = sum(1 for part in parts if part.account.type != "custom")
    own = len(parts) - accounts
    counted = " и ".join(
        piece
        for count, piece in (
            (accounts, plural(accounts, "счёт", "счёта", "счетов")),
            (own, plural(own, "свой портфель", "своих портфеля", "своих портфелей")),
        )
        if count
    )
    return Portfolio(
        account=Account(
            id=EVERYTHING,
            type="all",
            name="Всё вместе" + (f" ({counted})" if counted else ""),
            status="open",
            access="read_only",
            opened_date=None,
        ),
        currency=currency,
        total=total,
        expected_yield=_sum(*(part.expected_yield for part in parts)),
        totals=totals,
        rows=rows,
        virtual_rows=[replace(row) for part in parts for row in part.virtual_rows],
        missing_rates=set().union(*(part.missing_rates for part in parts)),
        failed_instruments=sum(part.failed_instruments for part in parts),
        unpriced=list(dict.fromkeys(label for part in parts for label in part.unpriced)),
        stale_prices=dict(pair for part in parts for pair in part.stale_prices.items()),
        unset_cost=sum(part.unset_cost for part in parts),
        problems=list(problems),
        cost_basis=_sum(*(part.securities_cost for part in parts)),
    )


def _num(value: Decimal | None, decimals: int | None = None) -> str | None:
    """Exact decimal string for JSON output (floats would lose kopecks)."""
    if value is None:
        return None
    return f"{value if decimals is None else quantize(value, decimals):f}"


@dataclass(frozen=True)
class Quote:
    """An instrument's last price and its move since the session before the last one closed."""

    instrument: Instrument
    price: Decimal | None
    time: datetime | None
    previous_close: Decimal | None = None

    @property
    def change(self) -> Decimal | None:
        if self.price is None or self.previous_close is None:
            return None
        return self.price - self.previous_close

    @property
    def change_pct(self) -> Decimal | None:
        """In percent since the previous close; None without a price or an earlier session to measure against."""
        if self.price is None or not self.previous_close:
            return None
        return quantize((self.price / self.previous_close - Decimal(1)) * 100, 4)

    def to_dict(self) -> dict:
        item = self.instrument
        return {
            "ticker": item.ticker or None,
            "class_code": item.class_code or None,
            "name": item.name or None,
            "type": shown_kind(item),
            "currency": item.currency or None,
            "figi": item.figi or None,
            "uid": item.uid or None,
            "price": _num(self.price),
            "time": iso(self.time) if self.time else None,
            "previous_close": _num(self.previous_close),
            "change": _num(self.change),
            "change_pct": _num(self.change_pct, 4),
        }


def sort_rows(rows: Iterable[Row], key: str, ascending: bool | None = None) -> list[Row]:
    """Sort positions by a column; unknown values always go last. ``value`` means portfolio-currency size.

    Numbers go biggest-first and text goes A→Z unless the direction is given explicitly.
    """
    if key not in SORT_KEYS:
        raise CliError(f"Неизвестная сортировка «{key}»", hint="Доступно: " + ", ".join(SORT_KEYS))

    def value_of(row: Row):
        if key == "value":
            return row.value_pf
        if key == "ticker":
            return row.label.lower()
        if key == "name":
            return row.name.lower()
        return getattr(row, key)

    rows = list(rows)
    known = [row for row in rows if value_of(row) not in (None, "")]
    unknown = [row for row in rows if value_of(row) in (None, "")]
    descending = key not in ("ticker", "name", "kind") if ascending is None else not ascending
    known.sort(key=lambda row: (value_of(row), row.label.lower()), reverse=descending)
    unknown.sort(key=lambda row: row.label.lower())
    return known + unknown


def _match_rank(query: str, instrument: Instrument) -> tuple:
    """How well an instrument answers a free-text query: exact ticker, ISIN, ticker prefix, name start, the rest.

    A tie here means a different paper answers just as well, and only the user can choose.
    """
    text, ticker, name = query.strip().lower(), instrument.ticker.lower(), instrument.name.lower()
    full = f"{ticker}_{instrument.class_code.lower()}"
    if ticker == text or full == text:
        level = 0
    elif instrument.isin.lower() == text:
        level = 1
    elif ticker.startswith(text):
        level = 2
    elif name.startswith(text):
        level = 3
    else:
        level = 4
    return (level, 0 if instrument.kind in ("share", "bond", "etf") else 1, len(ticker), len(name))


# The boards an instrument is meant on by default; everything else is a side trading mode (SPEQ, SMAL, RDL, PTEQ...).
# Checked against the live API: a fund's TQTF board can be closed for months while TQBR keeps trading.
_BOARD_ORDER = ("TQBR", "TQTF", "TQOB", "TQCB", "SPBXM", "SPBRU", "SPBBND", "CETS")


def _listing_rank(instrument: Instrument) -> tuple:
    """Which listing of one and the same paper to show: its main board.

    The API's "available for trading" flag is only a momentary state (a board looks closed on a day off),
    so it cannot decide; it just breaks ties between boards of equal standing.
    """
    board = instrument.class_code.upper()
    if board in _BOARD_ORDER:
        standing = _BOARD_ORDER.index(board)
    else:
        standing = len(_BOARD_ORDER) if board.startswith(("TQ", "SPB")) else len(_BOARD_ORDER) + 1
    return (standing, not instrument.api_trade, instrument.for_qual, board)


def _paper(instrument: Instrument) -> tuple:
    """What stays the same across the boards an instrument is listed on."""
    return (instrument.ticker, instrument.kind, instrument.name)


def same_paper(first: Instrument, second: Instrument) -> bool:
    return _paper(first) == _paper(second)


def paid(portfolio: Portfolio, instrument: Instrument) -> Decimal | None:
    """What a portfolio paid for this very instrument on average; None when it is not held or its price is unknown.

    It is the same listing, not the same paper: another board of a paper is priced in another money.
    """
    for row in portfolio.securities:
        if (row.uid and row.uid == instrument.uid) or (row.figi and row.figi == instrument.figi):
            return row.avg_price
    return None


def _distinct_papers(candidates: Sequence[Instrument]) -> list[Instrument]:
    """One listing per paper: its best one, as the candidates are already sorted."""
    seen: set[tuple] = set()
    papers = []
    for item in candidates:
        if _paper(item) not in seen:
            seen.add(_paper(item))
            papers.append(item)
    return papers


def _money_currency(position: dict, key: str) -> str:
    value = position.get(key)
    return currency_code(value.get("currency")) if isinstance(value, dict) else ""


def _is_money(position: dict) -> bool:
    """A currency position that is money, not a metal, and whose FIGI or ticker names its currency."""
    return (
        kind_of(position) == "currency"
        and not is_metal(position)
        and bool(cash_code(position.get("figi"), position.get("ticker")))
    )


def _position_currency(position: dict, instrument: Instrument | None) -> str:
    """ISO code of the position's money: the currency itself for cash, the quote currency for securities and metals.

    Prices are not converted by the API (a dollar position keeps its dollar price), so the instrument card tells
    the currency of a security. For cash the price fields carry the portfolio currency instead, and the code is
    read from the FIGI. A metal is grams priced in the currency of its pair: rubles.
    """
    code = cash_code(position.get("figi"), position.get("ticker"), instrument.ticker if instrument else None)
    if kind_of(position) == "currency" and code and code not in METAL_CODES:
        return code
    if instrument and instrument.currency:
        return instrument.currency
    return _money_currency(position, "averagePositionPrice") or _money_currency(position, "currentPrice")


def _priced_cash(items: Sequence[tuple[dict, Instrument | None]], pf_currency: str) -> dict[str, Decimal]:
    """The broker's own prices of the money on the account: portfolio currency per one unit."""
    prices: dict[str, Decimal] = {}
    for position, instrument in items:
        price = dec(position.get("currentPrice"))
        if _is_money(position) and price and _money_currency(position, "currentPrice") == pf_currency:
            prices.setdefault(_position_currency(position, instrument), price)
    return prices


def _position_id(position: dict) -> tuple[str, str]:
    """(identifier, idType) accepted by GetInstrumentBy."""
    uid, figi = str(position.get("instrumentUid") or ""), str(position.get("figi") or "")
    if uid:
        return uid, "INSTRUMENT_ID_TYPE_UID"
    return figi, "INSTRUMENT_ID_TYPE_FIGI"


class TinkoffService:
    """Use-cases on top of the raw client: accounts, instrument lookup, portfolio with FX, candles."""

    def __init__(self, client: TinkoffClient, cache: InstrumentCache | None = None, *, workers: int = 8) -> None:
        self.client = client
        self.cache = cache if cache is not None else InstrumentCache(None)
        self.default_account: str | None = None
        self._workers = workers
        self._accounts: list[Account] | None = None
        self._currencies: list[Instrument] | None = None

    # ---- accounts ------------------------------------------------------------------------------

    def accounts(self) -> list[Account]:
        if self._accounts is None:
            self._accounts = [Account.from_api(item) for item in self.client.get_accounts() if isinstance(item, dict)]
        return self._accounts

    def select_account(self, selector: str | None = None) -> Account:
        accounts = self.accounts()
        wanted = selector or self.default_account
        if wanted:
            for number, account in enumerate(accounts, start=1):
                if wanted in (account.id, str(number)):
                    return account
            raise CliError(
                f"Счёт «{wanted}» не найден",
                hint="Список счетов: ti accounts; свои портфели: ti custom list",
            )
        usable = [account for account in accounts if account.usable]
        if len(usable) == 1:
            return usable[0]
        if not usable:
            raise CliError(
                "Нет счетов, доступных этому токену" if accounts else "У токена нет ни одного счёта",
                hint="Проверьте права токена и статус счетов: ti accounts",
            )
        raise CliError(
            "Несколько счетов — укажите, какой показывать",
            hint="ti portfolio -a <номер, id, all или имя своего портфеля> (список: ti accounts). "
            "Чтобы запомнить выбор: ti use <id>",
        )

    def show(self, selector: str | None, currency: str = "RUB") -> Portfolio:
        """The portfolio a ``-a`` selector names: everything together (``all``), the user's own, or an account."""
        wanted = selector or self.default_account
        if wanted == EVERYTHING:
            return self.everything(currency)
        own = find_own(wanted)
        if own is not None:
            return self.custom_portfolio(own, currency)
        return self.portfolio(self.select_account(selector), currency)

    def default_source(self) -> Source | None:
        """The source ``ti use`` chose, as the screen lists them; None for everything together, and for no choice.

        A choice that names nothing any more, a closed account or a deleted portfolio of the user's own, is no
        choice: the screen then opens as if there were none.
        """
        wanted = self.default_account
        if not wanted or wanted == EVERYTHING:
            return None
        try:
            own = find_own(wanted)
            if own is not None:
                return Source(f"{own.heading} · {own.name}", own=own)
            account = self.select_account(wanted)
        except CliError:
            return None
        if not account.usable:
            return None  # a closed account is among the sources of no screen
        return Source(account.name or account.type_label, account=account)

    def sources(self) -> tuple[list[Source], list[str]]:
        """What a portfolio can be shown for: the broker's usable accounts, then the user's own; and damaged files."""
        accounts = [
            Source(account.name or account.type_label, account=account)  # "assets", "ИИС": what the account is called
            for account in self.accounts()
            if account.usable
        ]
        found, broken = scan_own()
        return [*accounts, *(Source(f"{own.heading} · {own.name}", own=own) for own in found)], [
            f"{name}: {problem}" for name, problem in broken
        ]

    def load(self, source: Source, currency: str = "RUB") -> Portfolio:
        if source.own is not None:
            return self.custom_portfolio(source.own, currency)
        if source.account is not None:
            return self.portfolio(source.account, currency)
        raise AssertionError("a source is either an account or the user's own portfolio")

    def everything(self, currency: str = "RUB") -> Portfolio:
        """Every usable account and every portfolio of the user's own, counted as one."""
        sources, problems = self.sources()
        return combine([self.load(source, currency) for source in sources], currency, problems)

    # ---- instruments ----------------------------------------------------------------------------

    def instrument(self, ident: str, id_type: str, class_code: str | None = None) -> Instrument | None:
        """GetInstrumentBy, with the on-disk cache in front of it. None when the API does not know it.

        New entries are only put into the cache; the caller flushes it (worker threads share the cache).
        """
        # a bare ticker is no key here: one ticker sits on several boards, and the card under that name is another's
        cached = self.cache.get(ident) if id_type != "INSTRUMENT_ID_TYPE_TICKER" else None
        if cached is not None:
            return cached
        data = self.client.get_instrument(ident, id_type, class_code)
        if data is None:
            return None
        found = Instrument.from_api(data)
        self.cache.put(found)
        return found

    def search(self, query: str) -> list[Instrument]:
        """FindInstrument, best matches first; a paper listed on several boards shows its main board first."""
        found = [Instrument.from_api(item) for item in self.client.find_instruments(query) if isinstance(item, dict)]
        return sorted(found, key=lambda item: (*_match_rank(query, item), *_listing_rank(item)))

    def resolve(self, query: str) -> Instrument:
        """Turn user input (FIGI, UID, TICKER_CLASS, ticker, ISIN, name fragment) into one instrument.

        A ticker listed on several boards resolves to its main board; only a different paper that matches
        just as well makes the request ambiguous.
        """
        query = query.strip()
        try:
            found = self._lookup(query)
            if found is None:
                candidates = self.search(query)
                if not candidates:
                    raise InstrumentNotFound(query)
                best = candidates[0]
                match = _match_rank(query, best)
                if any(not same_paper(item, best) and _match_rank(query, item) == match for item in candidates[1:]):
                    raise AmbiguousInstrument(query, _distinct_papers(candidates)[:8])
                found = self.instrument(*best.lookup) or best  # search results carry no currency
            return found
        finally:
            self.cache.flush()

    def _lookup(self, query: str) -> Instrument | None:
        """Direct GetInstrumentBy for identifiers that are unambiguous by their shape."""
        if _FIGI_RE.match(query.upper()):
            return self.instrument(query.upper(), "INSTRUMENT_ID_TYPE_FIGI")
        if _UID_RE.match(query.lower()):
            return self.instrument(query.lower(), "INSTRUMENT_ID_TYPE_UID")
        if match := _TICKER_CLASS_RE.match(query):
            ticker, class_code = match["ticker"].upper(), match["cls"].upper()
            # a ticker with an underscore of its own (GLDRUB_TOM) sits in the cache under that whole name
            cached = self.cache.get(query.upper()) or self.cache.get(f"{ticker}_{class_code}")
            # the API wants the bare ticker in ``id``; the class goes into its own field
            return cached or self.instrument(ticker, "INSTRUMENT_ID_TYPE_TICKER", class_code)
        return None

    def resolve_holding(self, query: str, where: str = "") -> Instrument:
        """An instrument to hold in the user's own portfolio: anything the API prices, except money itself.

        ``where`` names the portfolio in the error, when the symbol cannot be resolved or is a currency.
        """
        try:
            instrument = self.resolve(query)
        except CliError as exc:
            exc.hint = " ".join(filter(None, (exc.hint, where)))
            raise
        if instrument.kind == "currency" and shown_kind(instrument) != "metal":
            raise CliError(
                f"«{instrument.ticker or instrument.figi}» — это валюта, а не бумага",
                hint=" ".join(filter(None, ("Деньги в своём портфеле добавляются отдельно: --cash USD=100", where))),
            )
        return instrument

    def short_name(self, instrument: Instrument) -> str:
        """The shortest spelling that still means this board: the bare ticker when it means this board."""
        if not instrument.ticker:
            return instrument.full_ticker
        try:
            same = self.resolve(instrument.ticker)
        except CliError:
            return instrument.full_ticker
        same_key = same.uid or same.figi
        return instrument.ticker if same_key == (instrument.uid or instrument.figi) else instrument.full_ticker

    # ---- market data ----------------------------------------------------------------------------

    def last_prices(self, ids: Iterable[str]) -> dict[str, tuple[Decimal, datetime | None]]:
        """Last price and time by every identifier the response carries (figi, uid)."""
        result: dict[str, tuple[Decimal, datetime | None]] = {}
        wanted = list(dict.fromkeys(ident for ident in ids if ident))
        for item in self.client.get_last_prices(wanted):
            price = dec(item.get("price"))
            if price is None:
                continue
            record = (price, parse_ts(item.get("time")))
            for key in (item.get("figi"), item.get("instrumentUid"), item.get("uid")):
                if key:
                    result[str(key)] = record
        return result

    def previous_close(self, instrument: Instrument) -> Decimal | None:
        """The close of the session before the last one that traded: what a day's move is measured against.

        The API has a close price of its own, but it will not do here: once a session is over, that price is already
        the session's own, and for some instruments it is a day behind.
        """
        try:
            now = datetime.now(UTC)
            days = self.candles(instrument.ident, now - _PREVIOUS_SESSIONS, now, "1d")
        except ApiError:  # a board without candles leaves the move unknown; the price is still shown
            return None
        closes = [candle.close for candle in days if candle.close > 0]  # a zero is bad data, not a price
        return closes[-2] if len(closes) > 1 else None

    def quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        """The last price of every instrument, in the order asked, each with the close of the session before."""
        prices = self.last_prices(instrument.figi or instrument.uid for instrument in instruments)
        with ThreadPoolExecutor(max_workers=self._workers) as pool:
            closes = list(pool.map(self.previous_close, instruments))
        return [
            Quote(instrument, *(prices.get(instrument.figi) or prices.get(instrument.uid) or (None, None)), close)
            for instrument, close in zip(instruments, closes, strict=True)
        ]

    def candles(self, ident: str, start: datetime, end: datetime, interval: str) -> list[Candle]:
        parsed = [
            candle for candle in map(Candle.from_api, self.client.get_candles(ident, start, end, interval)) if candle
        ]
        return sorted(parsed, key=lambda candle: candle.time)

    def chart(
        self,
        instrument: Instrument,
        *,
        period: timedelta | None = None,  # the length of the window ending now; None is the whole history
        start: datetime | None = None,  # an explicit window instead
        end: datetime | None = None,
        interval: str | None = None,  # None: whatever suits the window
        mas: Sequence[int] = (),
        now: datetime | None = None,
    ) -> Chart:
        """The candles of a window, as ``ti chart`` shows them.

        A window of a given length slides back, but at most ``_MAX_SLIDE``, to end at the last candle there is:
        "one day" on a Sunday evening is the whole of Friday's session.
        """
        now = now or datetime.now(UTC)
        end = end or now
        ma_periods = sorted(set(mas))
        if start is None:
            start = (
                (instrument.first_candle or end - timedelta(days=3650)) - timedelta(days=3)
                if period is None
                else end - period
            )
        interval_key = interval or auto_interval(end - start)
        spec = INTERVALS[interval_key]
        ahead = warmup(spec, max(ma_periods, default=0))
        fetched_from: datetime | None = None  # the earliest moment the requests have covered, warm-up included

        def fetch(first: datetime) -> list[Candle]:
            nonlocal fetched_from
            fetched_from = first - ahead if fetched_from is None else min(fetched_from, first - ahead)
            return self.candles(instrument.ident, first - ahead, end, interval_key)

        candles = fetch(start)
        if period is not None:
            # nights, weekends and holidays: slide the window back until it ends at the last candle there is.
            # A board without a single candle for a month is not resting but closed.
            requested = start
            for _ in range(3):
                if candles or requested - (start - period * 3) > _MAX_SLIDE:
                    break
                start -= period * 3
                candles = fetch(start)
            if candles and candles[-1].time < end - spec.delta:  # nothing has traded for a while
                start = candles[-1].time - period
                if start - ahead < fetched_from:
                    candles = fetch(start)
        unit = None
        if instrument.kind == "bond":  # its candles are in percent of the nominal: the card says how much that is
            try:
                terms = self.bond_terms(instrument)
            except ApiError:  # the card would not come: the chart stands without the line of what was paid
                terms = None
            unit = terms[0] / 100 if terms else None
        return Chart(
            instrument=instrument, candles=candles, since=start, interval=spec, ma_periods=ma_periods, unit=unit
        )

    # ---- portfolio ------------------------------------------------------------------------------

    def portfolio(self, account: Account, currency: str = "RUB") -> Portfolio:
        data = self.client.get_portfolio(account.id, currency)
        # the API answers in the requested currency and names it; trust the name over the request
        pf_currency = _money_currency(data, "totalAmountPortfolio") or currency
        # zero-quantity leftovers are not positions: neither shown nor looked up
        positions = [
            item for item in data.get("positions") or [] if isinstance(item, dict) and dec(item.get("quantity"))
        ]
        virtual = [
            item for item in data.get("virtualPositions") or [] if isinstance(item, dict) and dec(item.get("quantity"))
        ]
        try:
            instruments, failed = self._instruments_for(positions + virtual)
            items = [(item, instruments.get(_position_id(item)[0])) for item in positions + virtual]
            rates, missing = self.fx_rates(
                (_position_currency(item, found) for item, found in items),
                pf_currency,
                known=_priced_cash(items, pf_currency),
            )
        finally:
            self.cache.flush()
        total = dec(data.get("totalAmountPortfolio"))
        unpriced: list[str] = []

        def build(item: dict) -> Row:
            # a metal comes as "currency" too: grams, with an average and a price of their own
            kind = "metal" if is_metal(item) else kind_of(item)
            instrument = instruments.get(_position_id(item)[0])
            code = _position_currency(item, instrument)
            qty = dec(item.get("quantity")) or Decimal(0)
            average = dec(item.get("averagePositionPrice"))
            price = dec(item.get("currentPrice"))
            pnl = dec(item.get("expectedYield"))
            if kind == "currency":
                value, pnl_pct = qty, None
            else:
                value = price * qty if price is not None else None
                pnl_pct = (price / average - Decimal(1)) * 100 if price is not None and average else None
            value_pf = value * rates[code] if value is not None and code in rates else None
            weight = value_pf / total * 100 if value_pf is not None and total else None
            blocked_lots = dec(item.get("blockedLots"))
            # the API counts blocked lots; pieces need the lot size, known only when the instrument card was read
            blocked = blocked_lots * instrument.lot if blocked_lots and instrument and instrument.lot else None
            row = Row(
                kind=kind,
                figi=str(item.get("figi") or ""),
                uid=str(item.get("instrumentUid") or ""),
                ticker=(instrument.ticker if instrument else "") or str(item.get("ticker") or ""),
                name=instrument.name if instrument else "",
                color=instrument.color if instrument else "",
                currency=code,
                qty=qty,
                avg_price=average,
                price=price,
                value=value,
                pnl=pnl,
                pnl_pct=quantize(pnl_pct, 4) if pnl_pct is not None else None,
                value_pf=value_pf,
                weight=quantize(weight, 4) if weight is not None else None,
                blocked=blocked,
                expires=parse_ts(item.get("expireDate")),
                blocked_lots=blocked_lots or None,
            )
            if kind != "currency" and price is None:
                unpriced.append(row.label)
            return row

        rows = [build(item) for item in positions]
        totals: dict[str, Decimal | None] = {kind: dec(data.get(key)) for kind, key in TOTAL_KEYS.items()}
        if any(row.kind == "metal" for row in rows):
            # whether the API's figure for "currencies" counts metals is its secret: the money is summed on its own
            totals["currency"] = None
        return Portfolio(
            account=account,
            currency=pf_currency,
            total=total,
            expected_yield=dec(data.get("expectedYield")),
            totals=totals,
            rows=rows,
            virtual_rows=[build(item) for item in virtual],
            missing_rates=missing,
            failed_instruments=failed,
            unpriced=unpriced,
        )

    def _instruments_for(self, positions: Sequence[dict]) -> tuple[dict[str, Instrument], int]:
        """Metadata for every position that needs one (not cash), cached ones first."""
        wanted: dict[str, tuple[str, str]] = {}
        for position in positions:
            ident, id_type = _position_id(position)
            # money needs no card: its FIGI already names the currency
            if ident and not _is_money(position):
                wanted.setdefault(ident, (ident, id_type))
        result: dict[str, Instrument] = {}
        pending: dict[str, tuple[str, str]] = {}
        for ident, spec in wanted.items():
            cached = self.cache.get(ident)
            if cached is not None:
                result[ident] = cached
            else:
                pending[ident] = spec
        if pending:
            with ThreadPoolExecutor(max_workers=self._workers) as pool:
                futures = [(ident, pool.submit(self.instrument, *spec)) for ident, spec in pending.items()]
                for ident, future in futures:
                    try:
                        found = future.result()
                    except ApiError:  # one broken lookup must not hide the whole portfolio
                        continue
                    if found is not None:
                        result[ident] = found
        # positions left without a card, be it an API error or an instrument the API does not know
        return result, len(wanted) - len(result)

    # ---- the user's own portfolio ----------------------------------------------------------------

    def custom_portfolio(self, own: CustomPortfolio, currency: str = "RUB") -> Portfolio:
        """A portfolio the user keeps by hand: what is held and what was paid is theirs, the prices are the API's.

        The profit of a position is its last price minus the purchase price, converted at today's rate. It is summed
        over the positions that have both; the return is that sum over the cost of the very same positions.
        """
        source = str(own.path or "")
        try:
            instruments: dict[str, Instrument] = {}  # by the symbol as it is written
            for purchase in own.purchases:
                if purchase.symbol not in instruments:
                    instruments[purchase.symbol] = self._owned(purchase.symbol, own)
            prices = self.last_prices(instrument.ident for instrument in instruments.values())
            quotes: dict[str, tuple[Decimal, datetime | None]] = {}  # by instrument, however it was spelled
            for instrument in instruments.values():
                if (instrument.uid or instrument.figi) in quotes:
                    continue
                record = prices.get(instrument.figi) or prices.get(instrument.uid)
                if record is not None and (quote := self._quote(instrument, record[0])) is not None:
                    quotes[instrument.uid or instrument.figi] = (quote, record[1])
        finally:
            self.cache.flush()

        grouped: dict[str, list[Purchase]] = defaultdict(list)
        by_key: dict[str, Instrument] = {}
        for purchase in own.purchases:
            instrument = instruments[purchase.symbol]
            key = instrument.uid or instrument.figi
            grouped[key].append(purchase)
            by_key[key] = instrument
        rates, missing = self.fx_rates(
            {instrument.currency for instrument in by_key.values()} | set(own.cash), currency
        )

        now = datetime.now(UTC)
        rows: list[Row] = []
        unpriced: list[str] = []
        stale: dict[str, datetime] = {}
        cost = Decimal(0)
        unset_cost = 0
        for key in sorted(grouped, key=lambda item: (by_key[item].ticker, by_key[item].class_code)):
            instrument = by_key[key]
            purchases = grouped[key]
            amounts = []
            for purchase in purchases:
                if purchase.in_lots and not instrument.lot:
                    raise CliError(
                        f"У {instrument.full_ticker} неизвестен размер лота",
                        hint=f"Укажите штуки (qty), а не лоты — файл {source}",
                    )
                amounts.append(purchase.qty * instrument.lot if purchase.in_lots else purchase.qty)
            qty = sum(amounts, Decimal(0))
            # every purchase goes in, priced or not: one without a price makes the average unknown, not smaller
            average = blended(
                [(amount, purchase.price) for amount, purchase in zip(amounts, purchases, strict=True)], qty
            )
            quote = quotes.get(key)
            price = quote[0] if quote else None
            if quote and quote[1] is not None and now - quote[1] > STALE:
                stale[instrument.ticker] = quote[1]
            if price is None:
                unpriced.append(instrument.ticker)
            code = instrument.currency
            rate = rates.get(code)
            value = price * qty if price is not None else None
            # profit first in the instrument's currency, then in the portfolio's
            profit = (price - average) * qty if price is not None and average is not None else None
            pnl = profit * rate if profit is not None and rate is not None else None
            if average is None:
                unset_cost += 1
            elif pnl is not None:
                cost += average * qty * rate
            rows.append(
                Row(
                    kind=shown_kind(instrument),
                    figi=instrument.figi,
                    uid=instrument.uid,
                    ticker=instrument.ticker,
                    name=instrument.name,
                    color=instrument.color,
                    currency=code,
                    qty=qty,
                    avg_price=average,
                    price=price,
                    value=value,
                    pnl=pnl,
                    pnl_pct=quantize((price / average - Decimal(1)) * 100, 4)
                    if price is not None and average
                    else None,
                    value_pf=value * rate if value is not None and rate is not None else None,
                    weight=None,
                    blocked=None,
                )
            )
        for code, amount in sorted(own.cash.items()):
            rate = rates.get(code)
            rows.append(
                Row(
                    kind="currency",
                    figi="",
                    uid="",
                    ticker="",
                    name="",
                    currency=code,
                    qty=amount,
                    avg_price=None,
                    price=rate,
                    value=amount,
                    pnl=Decimal(0),  # what the money was bought for is not known
                    pnl_pct=None,
                    value_pf=amount * rate if rate is not None else None,
                    weight=None,
                    blocked=None,
                )
            )

        totals: dict[str, Decimal | None] = {}
        for kind in dict.fromkeys(row.kind for row in rows):
            same = [row for row in rows if row.kind == kind]
            totals[kind] = (
                sum((row.value_pf for row in same), Decimal(0))
                if all(row.value_pf is not None for row in same)
                else None
            )
        total = sum(totals.values(), Decimal(0)) if all(value is not None for value in totals.values()) else None
        for row in rows:
            row.weight = quantize(row.value_pf / total * 100, 4) if row.value_pf is not None and total else None
        securities = [row for row in rows if row.kind != "currency"]
        known = [row.pnl for row in securities if row.pnl is not None]
        return Portfolio(
            # the title stands where a broker's account has its name: the headings read «ПОРТФЕЛЬ · <title> · <name>»
            account=Account(
                id=own.name, type="custom", name=own.title, status="open", access="read_only", opened_date=None
            ),
            currency=currency,
            total=total,
            expected_yield=sum(known, Decimal(0)) if known or not securities else None,
            totals=totals,
            rows=rows,
            virtual_rows=[],
            missing_rates=missing,
            unpriced=unpriced,
            stale_prices=stale,
            unset_cost=unset_cost,  # the positions without a purchase price; the profit is summed without them
            source=source,
            cost_basis=cost if known or not securities else None,
        )

    def _owned(self, symbol: str, own: CustomPortfolio) -> Instrument:
        """Resolve a symbol of the user's own portfolio, naming the file when it cannot be resolved."""
        return self.resolve_holding(symbol, f"Свой портфель «{own.name}»" + (f", файл {own.path}" if own.path else ""))

    def _quote(self, instrument: Instrument, last: Decimal) -> Decimal | None:
        """The price of one piece in the instrument's currency, made of the API's last deal."""
        if instrument.kind != "bond":
            return last
        # a bond is quoted in percent of its nominal: a piece is worth that share of the nominal, plus the accrued
        # coupon interest
        terms = self.bond_terms(instrument)
        if terms is None:
            return None
        nominal, accrued = terms
        return nominal * last / 100 + accrued

    def bond_terms(self, instrument: Instrument) -> tuple[Decimal, Decimal] | None:
        """(nominal, accrued coupon interest) of a bond, both for one piece and in its currency."""
        ident, id_type = instrument.lookup
        data = self.client.get_bond(ident, id_type) if ident else None
        nominal = dec((data or {}).get("nominal"))
        if not nominal:
            return None
        return nominal, dec(data.get("aciValue")) or Decimal(0)

    def fx_rates(
        self, codes: Iterable[str], pf_currency: str, known: dict[str, Decimal] | None = None
    ) -> tuple[dict[str, Decimal], set[str]]:
        """How many portfolio-currency units one unit of every code is worth, and the codes left without a rate.

        ``known`` are the broker's own prices (portfolio currency per unit) of the money on the account; they win.
        Everything else comes from exchange pairs, with the ruble as the pivot.
        """
        known = {code: price for code, price in (known or {}).items() if price}
        wanted = {code for code in codes if code and code != pf_currency} | set(known)
        if pf_currency != "RUB":
            wanted.add(pf_currency)
        rates: dict[str, Decimal] = {pf_currency: Decimal(1), **known}
        pairs = self._rub_prices((wanted - set(rates) - {"RUB"}) | ({pf_currency} if pf_currency != "RUB" else set()))
        pivot = pairs.get(pf_currency, Decimal(1))
        for code in sorted(wanted - set(rates)):
            if code == "RUB":
                rates[code] = Decimal(1) / pivot
            elif code in pairs:
                rates[code] = pairs[code] / pivot
        return rates, wanted - set(rates)

    def _rub_prices(self, codes: set[str]) -> dict[str, Decimal]:
        """RUB price of one unit per currency: the last recent deal of its exchange pair."""
        prices: dict[str, Decimal] = {}
        if not codes:
            return prices
        if self._currencies is None:
            self._currencies = [Instrument.from_api(item) for item in self.client.get_currencies()]
        by_code: dict[str, list[Instrument]] = defaultdict(list)
        for instrument in self._currencies:
            code = cash_code(instrument.ticker, instrument.figi)
            if code:
                by_code[code].append(instrument)
        for candidates in by_code.values():
            candidates.sort(key=_currency_rank)
        last = self.last_prices(
            instrument.ident for code in sorted(codes) for instrument in by_code.get(code, [])[:_FX_CANDIDATES]
        )
        now = datetime.now(UTC)
        for code in sorted(codes):
            for instrument in by_code.get(code, [])[:_FX_CANDIDATES]:
                record = last.get(instrument.figi) or last.get(instrument.uid)
                if not record or not _RATE_SANITY[0] <= record[0] <= _RATE_SANITY[1]:
                    continue  # not in rubles → not a rate
                if record[1] is not None and now - record[1] > STALE:
                    break  # the pair has not traded for weeks: its last deal is history, not a rate
                prices[code] = record[0]
                break
        return prices


def _currency_rank(instrument: Instrument) -> tuple:
    """Prefer an exchange-traded pair named after its base currency, available through the API."""
    return (
        0 if instrument.exchange == "MOEX" else 1,
        0 if cash_code(instrument.ticker) else 1,
        0 if instrument.api_trade else 1,
        len(instrument.ticker),
    )
