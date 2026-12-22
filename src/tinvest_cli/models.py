from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .values import dec, dec_str, enum_suffix, parse_ts

# Plural titles for portfolio sections; the order is how sections are listed.
KIND_ORDER = (
    "share",
    "bond",
    "etf",
    "sp",
    "currency",
    "futures",
    "option",
    "commodity",
    "metal",
    "index",
    "dfa",
)
KIND_TITLES = {
    "share": "АКЦИИ",
    "bond": "ОБЛИГАЦИИ",
    "etf": "ФОНДЫ",
    "sp": "СТРУКТУРНЫЕ НОТЫ",
    "currency": "ДЕНЕЖНЫЕ СРЕДСТВА",
    "futures": "ФЬЮЧЕРСЫ",
    "option": "ОПЦИОНЫ",
    "commodity": "ТОВАРЫ",
    "metal": "ДРАГМЕТАЛЛЫ",
    "index": "ИНДЕКСЫ",
    "dfa": "ЦИФРОВЫЕ АКТИВЫ",
}
KIND_LABELS = {
    "share": "акция",
    "bond": "облигация",
    "etf": "фонд",
    "sp": "нота",
    "currency": "валюта",
    "futures": "фьючерс",
    "option": "опцион",
    "commodity": "товар",
    "metal": "драгметалл",
    "index": "индекс",
    "dfa": "цифровой актив",
}
KIND_UNITS = {
    "share": " шт",
    "bond": " шт",
    "etf": " шт",
    "sp": " шт",
    "futures": " контр.",
    "option": " контр.",
    "metal": " г",
}
# Names used in running text ("Структура портфеля").
KIND_NAMES = {
    "share": "Акции",
    "bond": "Облигации",
    "etf": "Фонды",
    "sp": "Структурные ноты",
    "currency": "Денежные средства",
    "futures": "Фьючерсы",
    "option": "Опционы",
    "commodity": "Товары",
    "metal": "Драгметаллы",
    "index": "Индексы",
    "dfa": "Цифровые активы",
}
# Precious metals are quoted like currency pairs (GLDRUB_TOM is so many rubles per a gram), so the API gives them
# the kind ``currency``. Unlike money they are bought at a price: the CLI shows them as an asset of their own kind.
METAL_CODES = ("GLD", "SLV", "PLT", "PLD")
# A currency's FIGI and ticker are its ISO code followed by a pair suffix: USD000UTSTOM, KZTRUB_TOM, USDRUB.
_CASH_RE = re.compile(r"^([A-Z]{3})(?:000UTSTOM|RUB_TOM|RUB)$")
# Portfolio response fields holding the per-class total in the portfolio currency.
TOTAL_KEYS = {
    "share": "totalAmountShares",
    "bond": "totalAmountBonds",
    "etf": "totalAmountEtf",
    "currency": "totalAmountCurrencies",
    "futures": "totalAmountFutures",
    "option": "totalAmountOptions",
    "sp": "totalAmountSp",
}

OWN_PORTFOLIO = "Свой портфель"  # what a portfolio of the user's own is called until it is given a title

_ACCOUNT_TYPES = {
    "tinkoff": "Брокерский",
    "tinkoff_iis": "ИИС",
    "invest_box": "Инвесткопилка",
    "custom": OWN_PORTFOLIO,
}
_ACCOUNT_STATUSES = {"open": "открыт", "closed": "закрыт", "new": "открывается"}
_ACCESS_LEVELS = {"full_access": "полный", "read_only": "чтение", "no_access": "нет доступа"}


def kind_of(data: dict) -> str:
    """Normalized instrument kind: ``share``, ``bond``, ``currency`` ... (both spellings occur)."""
    return enum_suffix(data.get("instrumentKind") or data.get("instrumentType"), "INSTRUMENT_TYPE_")


def kind_title(kind: str) -> str:
    return KIND_TITLES.get(kind, kind.upper())


def currency_code(value: object) -> str:
    """ISO code the way the CLI spells it (``RUB``). The API sends ``rub``; ``""`` when there is no code."""
    return enum_suffix(value, "CURRENCY_").strip().upper()


def cash_code(*texts: object) -> str:
    """ISO code of a currency instrument, read from its FIGI or ticker; ``""`` when they are shaped differently.

    ``USD000UTSTOM`` and ``KZTRUB_TOM`` are money, ``GLDRUB_TOM`` is gold: the code alone does not tell them apart.
    """
    for text in texts:
        if match := _CASH_RE.match(str(text or "").upper()):
            return match[1]
    return ""


def is_metal(position: dict) -> bool:
    """A position the API counts as currency, but which is a precious metal: so many grams, not so many rubles."""
    return kind_of(position) == "currency" and cash_code(position.get("figi"), position.get("ticker")) in METAL_CODES


@dataclass(frozen=True)
class Account:
    id: str
    type: str
    name: str
    status: str
    access: str
    opened_date: datetime | None

    @classmethod
    def from_api(cls, data: dict) -> Account:
        return cls(
            id=str(data.get("id") or ""),
            type=enum_suffix(data.get("type"), "ACCOUNT_TYPE_"),
            name=str(data.get("name") or ""),
            status=enum_suffix(data.get("status"), "ACCOUNT_STATUS_"),
            access=enum_suffix(data.get("accessLevel"), "ACCOUNT_ACCESS_LEVEL_"),
            opened_date=parse_ts(data.get("openedDate")),
        )

    @property
    def type_label(self) -> str:
        return _ACCOUNT_TYPES.get(self.type, self.type.replace("_", " "))

    @property
    def status_label(self) -> str:
        return _ACCOUNT_STATUSES.get(self.status, self.status)

    @property
    def access_label(self) -> str:
        return _ACCESS_LEVELS.get(self.access, self.access)

    @property
    def title(self) -> str:
        return self.name or self.type_label or "Счёт"

    @property
    def usable(self) -> bool:
        return self.status in ("", "open") and self.access != "no_access"


@dataclass(frozen=True)
class Instrument:
    figi: str = ""
    uid: str = ""
    ticker: str = ""
    class_code: str = ""
    name: str = ""
    isin: str = ""
    kind: str = ""
    currency: str = ""
    lot: int | None = None
    exchange: str = ""
    api_trade: bool = False
    for_qual: bool = False
    first_candle: datetime | None = None  # start of daily-candle history
    color: str = ""  # of the icon the T-Investments app shows, as the API names it: "#e31d24"

    @classmethod
    def from_api(cls, data: dict) -> Instrument:
        lot = data.get("lot")
        brand = data.get("brand") if isinstance(data.get("brand"), dict) else {}
        return cls(
            figi=str(data.get("figi") or ""),
            uid=str(data.get("uid") or data.get("instrumentUid") or ""),
            ticker=str(data.get("ticker") or ""),
            class_code=str(data.get("classCode") or ""),
            name=str(data.get("name") or ""),
            isin=str(data.get("isin") or ""),
            kind=kind_of(data),
            currency=currency_code(data.get("currency")),
            lot=int(lot) if isinstance(lot, int) else None,
            exchange=enum_suffix(data.get("realExchange"), "REAL_EXCHANGE_").upper(),
            api_trade=bool(data.get("apiTradeAvailableFlag")),
            for_qual=bool(data.get("forQualInvestorFlag")),
            first_candle=parse_ts(data.get("first1dayCandleDate") or data.get("first1minCandleDate")),
            color=str(brand.get("logoBaseColor") or brand.get("logo_base_color") or "").strip(),
        )

    @property
    def ident(self) -> str:
        """Preferred identifier for API calls."""
        return self.uid or self.figi or self.ticker

    @property
    def lookup(self) -> tuple[str, str]:
        """(identifier, idType) for GetInstrumentBy."""
        return (self.uid, "INSTRUMENT_ID_TYPE_UID") if self.uid else (self.figi, "INSTRUMENT_ID_TYPE_FIGI")

    @property
    def full_ticker(self) -> str:
        return f"{self.ticker}_{self.class_code}" if self.ticker and self.class_code else self.ticker


def shown_kind(instrument: Instrument) -> str:
    """The kind the CLI shows an instrument under: a precious metal is an asset, not money."""
    if instrument.kind == "currency" and cash_code(instrument.ticker, instrument.figi) in METAL_CODES:
        return "metal"
    return instrument.kind


@dataclass
class Purchase:
    """One purchase in the user's own portfolio: so many pieces (or lots) at a price per piece, or without one."""

    symbol: str
    qty: Decimal
    price: Decimal | None = None
    in_lots: bool = False

    def to_dict(self) -> dict:
        item = {"symbol": self.symbol, "lots" if self.in_lots else "qty": f"{self.qty:f}"}
        if self.price is not None:
            item["price"] = f"{self.price:f}"
        return item


@dataclass
class CustomPortfolio:
    """A portfolio the user keeps by hand, as a JSON file in the config directory.

    It names what is held and what was paid for it; the current prices come from the API when it is shown.
    ``name`` is the file's name, typed in commands; ``title`` is what the portfolio is called on the screen.
    """

    name: str
    purchases: tuple[Purchase, ...] = ()
    cash: dict[str, Decimal] = field(default_factory=dict)  # ISO code -> amount
    note: str = ""
    title: str = ""
    path: Path | None = None

    @property
    def heading(self) -> str:
        """What it is called on a par with the broker's accounts: the title, or ``OWN_PORTFOLIO``."""
        return self.title or OWN_PORTFOLIO

    def to_dict(self) -> dict:
        data: dict = {}
        if self.title:
            data["title"] = self.title
        if self.note:
            data["note"] = self.note
        data["cash"] = {code: f"{amount:f}" for code, amount in sorted(self.cash.items())}
        data["positions"] = [purchase.to_dict() for purchase in self.purchases]
        return data


@dataclass(frozen=True)
class Candle:
    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal = Decimal(0)
    complete: bool = True

    @classmethod
    def from_api(cls, data: dict) -> Candle | None:
        moment = parse_ts(data.get("time"))
        prices = [dec(data.get(key)) for key in ("open", "high", "low", "close")]
        if moment is None or any(price is None for price in prices):
            return None
        # protojson omits fields left at their default, so an absent isComplete means false
        return cls(
            time=moment,
            open=prices[0],
            high=prices[1],
            low=prices[2],
            close=prices[3],
            volume=dec_str(data.get("volume")) or Decimal(0),
            complete=data.get("isComplete") is True,
        )

    @property
    def up(self) -> bool:
        return self.close >= self.open
