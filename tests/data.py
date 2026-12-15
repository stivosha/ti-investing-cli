"""Fixtures shaped like live API responses: protojson (zero-valued fields may be absent), lower-case ISO codes."""

import math
import random
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from tinvest_cli.values import dec

USD_RATE = Decimal("80.5")  # the last deal of the USD/RUB pair
EUR_RATE = Decimal("90.10")  # the broker's own price of the euro on the account: the API has no euro pair
KZT_RATE = Decimal("0.16")  # 5 000 tenge = 800 rubles, as in the portfolio totals
SESSION = timedelta(minutes=520)  # the main MOEX session, 10:00–18:40 Moscow = 07:00–15:40 UTC
UTC = timezone.utc


def quote(value) -> dict:
    """Decimal -> Quotation body ``{units, nano}``."""
    number = Decimal(value)
    units = int(number)
    nano = int((number - units) * 10**9)
    return {"units": str(units), "nano": nano}


def money(value, currency: str) -> dict:
    return {**quote(value), "currency": currency.lower()}


def instrument(figi, uid, ticker, cls, name, kind, currency, **extra) -> dict:
    """An instrument card. ``currency`` is how the API sends it (``rub``): the currency the instrument is priced in."""
    api_trade = extra.pop("api_trade", True)
    return {
        "figi": figi,
        "ticker": ticker,
        "classCode": cls,
        "isin": extra.pop("isin", ""),
        "lot": extra.pop("lot", 1),
        "currency": currency.lower(),
        "name": name,
        "exchange": extra.pop("exchange", "moex_mrng_evng_e_wknd_dlr"),
        "instrumentType": kind,
        "tradingStatus": (
            "SECURITY_TRADING_STATUS_NORMAL_TRADING"
            if api_trade
            else "SECURITY_TRADING_STATUS_NOT_AVAILABLE_FOR_TRADING"
        ),
        "apiTradeAvailableFlag": api_trade,
        "forQualInvestorFlag": extra.pop("for_qual", False),
        "realExchange": "REAL_EXCHANGE_MOEX",
        "first1dayCandleDate": "2015-01-05T07:00:00Z",
        "uid": uid,
        **extra,
    }


def _uid(index: int) -> str:
    return f"{index:08d}-0000-4000-8000-{index:012d}"


def ago(**delta) -> datetime:
    """A moment so much before now: the fixtures' quotes must stay fresh whenever the tests run."""
    return datetime.now(UTC) - timedelta(**delta)


def daily_candles(*closes: str) -> list[dict]:
    """Flat daily candles, the last of them today's; each session opens and closes on the price given for it."""
    today = datetime.now(UTC).date()
    return [
        {
            **{key: quote(close) for key in ("open", "high", "low", "close")},
            "volume": "100",
            "time": f"{today - timedelta(days=len(closes) - 1 - index)}T00:00:00Z",
            "isComplete": True,
        }
        for index, close in enumerate(closes)
    ]


# The colour of the icon the T-Investments app shows, as the live API names it in a card: Lukoil is red,
# Apple and gold are as the API has them too
def brand(colour: str) -> dict:
    return {"logoName": "logo.png", "logoBaseColor": colour, "textColor": "#ffffff"}


SBER = instrument(
    "BBG004730N88", _uid(1), "SBER", "TQBR", "Сбербанк", "share", "RUB", isin="RU0009029540", brand=brand("#309c0b")
)
LKOH = instrument("BBG004731354", _uid(2), "LKOH", "TQBR", "Лукойл", "share", "RUB", brand=brand("#e31d24"))
AAPL = instrument("BBG00AAAAAA1", _uid(3), "AAPL", "SPBXM", "Apple", "share", "USD", brand=brand("#000000"))
BOND = instrument("BBG00BBBBBB1", _uid(4), "SU26207RMFS4", "TQOB", "ОФЗ 26207", "bond", "RUB")
ETF = instrument("BBG00CCCCCC1", _uid(5), "TMON", "TQTF", "Фонд Т-Банк Денежный", "etf", "RUB", lot=1000)
# A fund is listed on several boards too, as the live API shows; its TQTF board can be closed while TQBR trades.
ETF_TQBR = instrument("BBG00CCCCCC2", _uid(23), "TMON", "TQBR", "Фонд Т-Банк Денежный", "etf", "RUB", lot=1000)
SBER_PREF = instrument("BBG004731598", _uid(6), "SBERP", "TQBR", "Сбербанк (прив.)", "share", "RUB")
# The same ticker on side boards, as the live API lists it: listed before the main one.
SBER_SPEQ = instrument("BBG004730SQ1", _uid(21), "SBER", "SPEQ", "Сбербанк", "share", "RUB", api_trade=False)
SBER_SMAL = instrument("BBG004730SM1", _uid(22), "SBER", "SMAL", "Сбербанк", "share", "RUB", api_trade=False)
# One paper on two exchanges, both tradable (in different currencies): the main board is shown, nothing to ask.
GAZP_TQBR = instrument("BBG00GAZP001", _uid(7), "GAZP", "TQBR", "Газпром", "share", "RUB", lot=10)
GAZP_SPB = instrument("BBG00GAZP002", _uid(8), "GAZP", "SPBXM", "Газпром", "share", "USD")
# Two different papers behind one ticker that match equally well: only the user can tell them apart.
DUAL_BOND = instrument("BBG00TWOPAP1", _uid(41), "DUAL", "TQCB", "Двойной", "bond", "RUB")
DUAL_SHARE = instrument("BBG00TWOPAP2", _uid(42), "DUAL", "TQBR", "Двойной", "share", "RUB")
# A precious metal, exactly as the live API lists it: among the currency pairs, rubles per a gram, lot of one gram.
GOLD = instrument(
    "BBG000VJ5YR4",
    _uid(15),
    "GLDRUB_TOM",
    "CETS",
    "Золото",
    "currency",
    "RUB",
    exchange="FX_MTL",
    brand=brand("#be9b5c"),
)
INSTRUMENTS = [
    SBER_SPEQ,
    SBER_SMAL,
    ETF_TQBR,
    SBER,
    LKOH,
    AAPL,
    BOND,
    ETF,
    SBER_PREF,
    GAZP_TQBR,
    GAZP_SPB,
    DUAL_BOND,
    DUAL_SHARE,
    GOLD,
]
# Not on any account by default: a security in a currency that has no exchange pair any more.
EUR_BOND = instrument("BBG00EEEEEE1", _uid(31), "RU000A0000E1", "TQOB", "Еврооблигация", "bond", "EUR")
# An instrument the API knows but quotes no price for (BondBy is not served for it either).
PRICELESS = instrument("BBG00PPPPPP1", _uid(32), "NOPRICE", "TQBR", "Без котировок", "share", "RUB", api_trade=False)
# What BondBy adds to a bond's card: the nominal and the accrued coupon interest. Bonds are quoted in percent.
BOND_TERMS = {BOND["figi"]: {"nominal": money("1000", "RUB"), "aciValue": money("27.91", "RUB")}}

# The currency list holds exchange pairs. Its ``currency`` is the quote currency; the base one opens the ticker.
USD_PAIR = instrument(
    "BBG0013HGFT4", _uid(11), "USD000UTSTOM", "CETS", "Доллар США", "currency", "RUB", lot=1000, exchange="moex_close"
)
USD_PAIR_CLOSED = instrument(
    "BBG0013HGFT9",
    _uid(12),
    "USD000UTSTOM",
    "CETS",
    "Доллар США (выходной)",
    "currency",
    "RUB",
    lot=1000,
    api_trade=False,
)
CNY_PAIR = instrument("BBG0013HRTL0", _uid(13), "CNYRUB_TOM", "CETS", "Китайский юань", "currency", "RUB", lot=1000)
STALE_PAIR = instrument(
    "BBG0013J11P1", _uid(14), "TJSRUB_TOM", "CETS", "Таджикский сомони", "currency", "RUB", lot=10000
)
CURRENCIES = [CNY_PAIR, USD_PAIR_CLOSED, STALE_PAIR, USD_PAIR, GOLD]


def _price(inst, value, moment: datetime) -> dict:
    return {
        "figi": inst["figi"],
        "ticker": inst["ticker"],
        "classCode": inst["classCode"],
        "instrumentUid": inst["uid"],
        "price": quote(value),
        "time": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lastPriceType": "LAST_PRICE_EXCHANGE",
    }


LAST_PRICES = [
    _price(SBER, "301.20", ago(days=1)),
    _price(LKOH, "6980", ago(days=1)),
    _price(AAPL, "231.10", ago(days=1)),
    _price(GAZP_TQBR, "260", ago(days=1)),
    _price(GAZP_SPB, "3.25", ago(days=1)),
    _price(USD_PAIR, "80.5", ago(days=2)),
    _price(CNY_PAIR, "11.2", ago(days=1, hours=3)),
    _price(STALE_PAIR, "84.3", ago(days=400)),  # the last deal was long ago: not a rate any more
    _price(GOLD, "10001.50", ago(days=2)),  # the metal, two days old when watched on a day off
    _price(BOND, "99.196", ago(days=1)),  # a bond is quoted in percent of its nominal
    {"figi": "EUR000UTSTOM", "instrumentUid": "", "lastPriceType": "LAST_PRICE_UNSPECIFIED"},  # a price never asked for
]

ACCOUNTS = [
    {
        "id": "4011111111",
        "type": "ACCOUNT_TYPE_TINKOFF",
        "name": "Брокерский счёт",
        "status": "ACCOUNT_STATUS_OPEN",
        "accessLevel": "ACCOUNT_ACCESS_LEVEL_FULL_ACCESS",
        "openedDate": "2020-04-01T10:00:00Z",
        "closedDate": "1970-01-01T00:00:00Z",
    },
    {
        "id": "4022222222",
        "type": "ACCOUNT_TYPE_TINKOFF_IIS",
        "name": "ИИС",
        "status": "ACCOUNT_STATUS_OPEN",
        "accessLevel": "ACCOUNT_ACCESS_LEVEL_READ_ONLY",
        "closedDate": "1970-01-01T00:00:00Z",
    },
    {
        "id": "4033333333",
        "type": "ACCOUNT_TYPE_TINKOFF",
        "name": "Старый счёт",
        "status": "ACCOUNT_STATUS_CLOSED",
        "accessLevel": "ACCOUNT_ACCESS_LEVEL_NO_ACCESS",
        "closedDate": "2021-06-30T00:00:00Z",
    },
]
INVEST_BOX = {  # "Инвесткопилка": the account type the live API reports for it
    "id": "2041000001",
    "type": "ACCOUNT_TYPE_INVEST_BOX",
    "name": "Инвесткопилка",
    "status": "ACCOUNT_STATUS_OPEN",
    "accessLevel": "ACCOUNT_ACCESS_LEVEL_READ_ONLY",
}


def _shift(uid: str, by: int) -> str:
    """Another unique id derived from an instrument's uid (for ``positionUid``)."""
    return _uid(int(uid[:8]) + by)


def position(inst, qty, average, price, pnl, blocked_lots=None, **extra) -> dict:
    lots = Decimal(qty) / inst["lot"]
    return {
        "figi": inst["figi"],
        "ticker": inst["ticker"],
        "classCode": inst["classCode"],
        "instrumentUid": inst["uid"],
        "positionUid": _shift(inst["uid"], 500),
        "instrumentType": inst["instrumentType"],
        "quantity": quote(qty),
        "quantityLots": quote(lots),
        "averagePositionPrice": money(average, inst["currency"]),
        "averagePositionPriceFifo": money(average, inst["currency"]),
        "averagePositionPricePt": {"units": "0", "nano": 0},
        "currentPrice": money(price, inst["currency"]),
        "expectedYield": quote(pnl),
        "expectedYieldFifo": quote(pnl),
        "blocked": bool(blocked_lots),
        "blockedLots": quote(blocked_lots) if blocked_lots else {"units": "0", "nano": 0},
        "varMargin": {"currency": "", "units": "0", "nano": 0},
        **extra,
    }


_CASH_UID = {"RUB": 101, "USD": 102, "EUR": 103, "KZT": 104}


def cash(code, amount, price=None, average=None) -> dict:
    """Money on the account: its FIGI is the currency itself, and the broker prices it in the portfolio currency."""
    figi = f"{code}000UTSTOM"
    profit = (Decimal(price) - Decimal(average)) * Decimal(amount) if price is not None and average else None
    return {
        "figi": figi,
        "ticker": figi,
        "classCode": "CETS",
        "instrumentUid": _uid(_CASH_UID[code]),
        "positionUid": _uid(_CASH_UID[code] + 500),
        "instrumentType": "currency",
        "quantity": quote(amount),
        "quantityLots": quote(amount),
        "averagePositionPrice": money(average if average is not None else 1, "RUB"),
        "currentPrice": money(price, "RUB") if price is not None else {},
        "expectedYield": quote(str(profit)) if profit is not None else {},
        "averagePositionPricePt": {"units": "0", "nano": 0},
        "blocked": False,
        "blockedLots": {"units": "0", "nano": 0},
    }


def metal(inst, qty, average, price, pnl) -> dict:
    """A precious metal on a broker account: filed under currency by the API, but priced per gram like an asset.

    Shaped after the metal's card and the live currency list: no account holding a metal could be read.
    """
    return {
        "figi": inst["figi"],
        "ticker": inst["ticker"],
        "classCode": inst["classCode"],
        "instrumentUid": inst["uid"],
        "positionUid": _shift(inst["uid"], 500),
        "instrumentType": "currency",
        "quantity": quote(qty),
        "quantityLots": quote(qty),
        "averagePositionPrice": money(average, "RUB"),
        "averagePositionPriceFifo": money(average, "RUB"),
        "currentPrice": money(price, "RUB"),
        "expectedYield": quote(pnl),
        "expectedYieldFifo": quote(pnl),
        "blocked": False,
        "blockedLots": {"units": "0", "nano": 0},
    }


POSITIONS = [
    position(SBER, "150", "258.40", "301.20", "6420", blocked_lots="10"),
    position(LKOH, "10", "7120.50", "6980", "-1405"),
    position(AAPL, "15", "182.40", "231.10", "58805.25"),
    position(BOND, "5", "987.50", "992.30", "24"),
    position(ETF, "1000", "10.05", "10.12", "70"),
    cash("RUB", "12345.67", price="1", average="1"),
    cash("USD", "1020", price="80.5", average="80.5"),
    cash("EUR", "350", price="90.10", average="90.10"),
    cash("KZT", "5000", price="0.16", average="0.16"),
    {**position(SBER_PREF, "3", "250", "260", "30"), "quantity": quote("0")},  # skipped
]
VIRTUAL = [
    {
        **position(LKOH, "2", "7000", "6980", "-40"),
        "expireDate": "2026-12-09T00:00:00Z",
    }
]
# 394 033.25 shares + 4 961.50 bonds + 10 120 funds + 126 790.67 money (12 345.67 + 82 110 + 31 535 + 800)
TOTAL = Decimal("535905.42")
EXPECTED_YIELD = Decimal("63914.25")
PORTFOLIOS = {
    "4011111111": {
        "accountId": "4011111111",
        "totalAmountShares": money("394033.25", "RUB"),
        "totalAmountBonds": money("4961.50", "RUB"),
        "totalAmountEtf": money("10120", "RUB"),
        "totalAmountFutures": money("0", "RUB"),
        "totalAmountOptions": money("0", "RUB"),
        "totalAmountSp": money("0", "RUB"),
        "totalAmountCurrencies": money("126790.67", "RUB"),
        "totalAmountPortfolio": money("535905.42", "RUB"),
        "expectedYield": quote("63914.25"),
        "dailyYield": money("0", "RUB"),
        "positions": POSITIONS,
        "virtualPositions": VIRTUAL,
    },
    "4022222222": {
        "accountId": "4022222222",
        "totalAmountShares": money("5200", "RUB"),
        "totalAmountPortfolio": money("6200", "RUB"),
        "expectedYield": quote("200"),
        "positions": [position(SBER, "20", "250", "260", "200"), cash("RUB", "1000", price="1", average="1")],
    },
}


def make_candles(start=date(2015, 1, 5), end: date | None = None, seed=7) -> list[dict]:
    """Deterministic geometric random walk of daily candles on business days, stamped at midnight UTC like the API."""
    rng = random.Random(seed)
    price = Decimal("100")
    candles = []
    day = start
    end = end or date.today() + timedelta(days=400)
    while day <= end:
        if day.weekday() < 5:
            open_ = price
            close = open_ * (Decimal(1) + Decimal(str(round(rng.gauss(0, 0.015), 4))))
            wick = abs(Decimal(str(round(rng.gauss(0, 0.004), 4)))) * open_
            price = close
            candles.append(
                {
                    "open": quote(f"{open_:.2f}"),
                    "high": quote(f"{max(open_, close) + wick:.2f}"),
                    "low": quote(f"{min(open_, close) - wick:.2f}"),
                    "close": quote(f"{close:.2f}"),
                    "volume": str(rng.randint(10_000_000, 90_000_000)),
                    "time": f"{day.isoformat()}T00:00:00Z",
                    "isComplete": True,
                    "candleSource": "CANDLE_SOURCE_EXCHANGE",
                }
            )
        day += timedelta(days=1)
    return candles


def intraday_candles(day: dict, step: timedelta) -> list[dict]:
    """One daily candle cut into bars of ``step`` covering the main session; the last bar closes on the day's close."""
    count = max(1, -(-SESSION // step))
    rng = random.Random(day["time"][:10])
    open_, close = dec(day["open"]), dec(day["close"])
    high, low = dec(day["high"]), dec(day["low"])
    amplitude = (high - low) * Decimal("0.2")
    phase, waves = rng.uniform(0, 2 * math.pi), rng.uniform(1.5, 3)
    closes = []
    for index in range(count):
        share = Decimal(index + 1) / count
        wiggle = amplitude * Decimal(str(math.sin(phase + 2 * math.pi * waves * float(share))))
        closes.append(min(high, max(low, open_ + (close - open_) * share + wiggle)))
    closes[-1] = close
    total = int(day["volume"])
    weights = [1 + 2 * abs(2 * (index + 0.5) / count - 1) for index in range(count)]  # busiest at the open and close
    morning = datetime.combine(date.fromisoformat(day["time"][:10]), time(7, 0), tzinfo=UTC)
    bars = []
    previous = open_
    for index, closing in enumerate(closes):
        wick = amplitude * Decimal(str(abs(rng.gauss(0, 0.2))))
        bars.append(
            {
                "open": quote(f"{previous:.2f}"),
                "high": quote(f"{min(high, max(previous, closing) + wick):.2f}"),
                "low": quote(f"{max(low, min(previous, closing) - wick):.2f}"),
                "close": quote(f"{closing:.2f}"),
                "volume": str(total * weights[index] / sum(weights)),
                "time": (morning + step * index).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "isComplete": True,
                "candleSource": "CANDLE_SOURCE_EXCHANGE",
            }
        )
        previous = closing
    return bars
