"""The user's own portfolios: positions the broker's API cannot see, be it another broker or a model portfolio.

A portfolio is a JSON file in the config directory, ``portfolios/<name>.json``, naming what is held and what was
paid for it. The current prices are the API's, taken each time the portfolio is shown (``ti portfolio -a <имя>``).

    {
      "title": "ИИС *1234",
      "note": "Золото в другом банке",
      "cash": {"RUB": "421.91"},
      "positions": [
        {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
        {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9706"},
        {"symbol": "TMON", "lots": "5", "price": "10.05"}
      ]
    }

Every element of ``positions`` is one purchase: ``qty`` pieces or ``lots`` lots, at ``price`` per piece in the
currency of the instrument (or without a price). ``title`` is what the portfolio is called on the screen, in any
language — the way the broker's app calls the account; ``note`` is a remark for oneself. The file can be edited
by hand; ``ti custom`` does the same with checks.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path

from .config import config_dir, write_json
from .errors import CliError
from .models import CustomPortfolio, Purchase

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")
_CODE_RE = re.compile(r"^[A-Z]{3}$")
_SPEC_RE = re.compile(
    r"^(?P<symbol>[^\s:@=]+)"
    r"(?::(?P<qty>\d+(?:\.\d+)?)(?P<unit>лот|lot|л|l)?)?"
    r"(?:@(?P<prices>\d+(?:\.\d+)?(?:,\d+(?:\.\d+)?)*))?$",
    re.I,
)
_CASH_SPEC_RE = re.compile(r"^(?P<code>[a-z]{3})\s*=\s*(?P<amount>\d+(?:[.,]\d+)?)$", re.I)
_FILE_KEYS = ("title", "note", "cash", "positions")
_POSITION_KEYS = ("symbol", "qty", "lots", "price")
TITLE_MAX = 40  # characters of a portfolio's title: it sits in the heading of a table and in the screen's sources

SPEC_HELP = (
    "ТИКЕР:КОЛ-ВО@ЦЕНА — например SBER:10@250.50; ТИКЕР@ЦЕНА[,ЦЕНА…] — по одной штуке на каждую цену "
    "(GLDRUB_TOM@9736,9706); ТИКЕР:КОЛ-ВОл@ЦЕНА — количество в лотах (TMON:5л@10.05); "
    "ТИКЕР:КОЛ-ВО — без цены покупки"
)
CASH_HELP = "ВАЛЮТА=СУММА, например RUB=421.91 (можно несколько раз: --cash RUB=421.91 --cash USD=100)"
_FILE_HELP = '{"cash": {"RUB": "421.91"}, "positions": [{"symbol": "SBER", "qty": "10", "price": "250.50"}]}'


def portfolios_dir() -> Path:
    return config_dir() / "portfolios"


RESERVED = ("all",)  # names that mean something else when a portfolio is asked for


def check_name(name: str) -> str:
    """The name as it names the file: Latin letters, digits, ``-``, ``_``, ``.``.

    A mere number is refused: that is how a broker account is named. So are the reserved words.
    """
    wanted = name.strip().lower()
    if not _NAME_RE.fullmatch(wanted) or wanted.isdigit() or wanted in RESERVED:
        raise CliError(
            f"Недопустимое имя портфеля «{name}»",
            hint="Латинские буквы, цифры, «-», «_», «.»; не только цифры. Например: gold, sber, model-2026",
        )
    return wanted


def path_of(name: str) -> Path:
    return portfolios_dir() / f"{check_name(name)}.json"


def short(path: Path | str | None) -> str:
    """A path for the screen: the home directory is written as ``~``."""
    text = str(path or "")
    home = str(Path.home())
    return "~" + text[len(home) :] if home and text.startswith(home + "/") else text


def _amount(value: object, what: str, where: str, *, zero: bool = False) -> Decimal:
    """A positive number written as a string or a number; zero passes only where ``zero`` says so."""
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            number = Decimal(str(value).strip().replace(",", "."))
        except InvalidOperation:
            number = None
        if number is not None and number.is_finite():
            if number > 0 or (zero and number == 0):
                return number
            raise CliError(f"{where}: {what} должно быть больше нуля («{value}»)")
    raise CliError(f"{where}: {what} — не число («{value}»)", hint='Число без пробелов: 421.91 или "421.91"')


def parse(name: str, data: object, path: Path | None = None) -> CustomPortfolio:
    """The portfolio as its file describes it, with everything questionable reported by its place in the file."""
    where = f"Файл {path}" if path else f"Портфель «{name}»"
    if not isinstance(data, dict):
        raise CliError(f"{where}: ожидается JSON-объект", hint=_FILE_HELP)
    if unknown := sorted(set(data) - set(_FILE_KEYS)):
        raise CliError(f"{where}: неизвестное поле «{unknown[0]}»", hint="Допустимы: " + ", ".join(_FILE_KEYS))
    title = data.get("title", "")
    if not isinstance(title, str):
        raise CliError(f"{where}: «title» должна быть строкой", hint='Например "title": "ИИС *1234"')
    title = title.strip()
    if title and not _one_line(title):
        raise CliError(
            f"{where}: «title» — одна строка не длиннее {TITLE_MAX} знаков («{title}»)",
            hint="Как счёт называется в приложении брокера, например: ИИС *1234",
        )
    note = data.get("note", "")
    if not isinstance(note, str):
        raise CliError(f"{where}: «note» должна быть строкой", hint='Например "note": "золото в другом банке"')

    amounts = data.get("cash", {})
    if not isinstance(amounts, dict):
        raise CliError(f'{where}: «cash» должен быть объектом вида {{"RUB": "421.91"}}', hint=_FILE_HELP)
    cash: dict[str, Decimal] = {}
    for code, amount in amounts.items():
        code = str(code).strip().upper()
        if not _CODE_RE.fullmatch(code):
            raise CliError(f"{where}: непонятный код валюты «{code}»", hint="Три буквы: RUB, USD, EUR")
        cash[code] = _amount(amount, f"Сумма в {code}", where)

    items = data.get("positions", [])
    if not isinstance(items, list):
        raise CliError(f"{where}: «positions» должен быть списком", hint=_FILE_HELP)
    purchases: list[Purchase] = []
    for number, item in enumerate(items, start=1):
        at = f"{where}, позиция {number}"
        if not isinstance(item, dict):
            raise CliError(f"{at}: ожидается объект", hint=_FILE_HELP)
        if unknown := sorted(set(item) - set(_POSITION_KEYS)):
            raise CliError(f"{at}: неизвестное поле «{unknown[0]}»", hint="Допустимы: " + ", ".join(_POSITION_KEYS))
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            raise CliError(f"{at}: не заполнено «symbol»", hint="Тикер, FIGI, UID или ISIN инструмента")
        at = f"{at} («{symbol}»)"
        pieces, lots = "qty" in item, "lots" in item
        if pieces == lots:
            raise CliError(
                f"{at}: нужно одно из двух — qty (штуки) или lots (лоты)",
                hint='Например {"symbol": "SBER", "qty": "10"}',
            )
        purchases.append(
            Purchase(
                symbol=symbol,
                qty=_amount(item["qty" if pieces else "lots"], "Количество", at),
                price=None if item.get("price") is None else _amount(item["price"], "Цена", at, zero=True),
                in_lots=lots,
            )
        )
    return CustomPortfolio(name=name, purchases=tuple(purchases), cash=cash, note=note.strip(), title=title, path=path)


def load(name: str) -> CustomPortfolio:
    """The portfolio by name; a missing or damaged file is an error that names the file."""
    path = path_of(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CliError(f"Свой портфель «{name}» не найден", hint="Список: ti custom list") from None
    except (OSError, ValueError) as exc:
        raise CliError(f"Не удалось прочитать {path}", hint=f"{exc}. Исправьте файл или удалите его") from exc
    return parse(name, data, path)


def scan() -> tuple[list[CustomPortfolio], list[tuple[str, str]]]:
    """Every portfolio in the directory, by name, and the files that would not read: (file, what is wrong)."""
    found: list[CustomPortfolio] = []
    broken: list[tuple[str, str]] = []
    directory = portfolios_dir()
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name.lower()) if directory.is_dir() else []:
        try:
            found.append(load(path.stem))
        except CliError as exc:
            broken.append((path.name, exc.message))
    return found, broken


def find(selector: str | None) -> CustomPortfolio | None:
    """The portfolio a ``-a`` selector names by name; None when the selector is an account's (a number or an id)."""
    wanted = (selector or "").strip().lower()
    if not _NAME_RE.fullmatch(wanted) or wanted.isdigit() or not path_of(wanted).is_file():
        return None
    return load(wanted)


def save(portfolio: CustomPortfolio) -> Path:
    path = path_of(portfolio.name)
    write_json(path, portfolio.to_dict())
    portfolio.path = path
    return path


def delete(name: str) -> Path:
    path = path_of(name)
    try:
        path.unlink()
    except FileNotFoundError:
        raise CliError(f"Свой портфель «{name}» не найден", hint="Список: ti custom list") from None
    return path


def _one_line(text: str) -> bool:
    """One line that fits a table: no longer than ``TITLE_MAX``, with no control character in it."""
    return len(text) <= TITLE_MAX and not any(ord(char) < 32 or ord(char) == 127 for char in text)


def parse_title(text: str) -> str:
    """The title as typed after ``ti custom title <имя>``: one line in any language; empty for none."""
    title = text.strip()
    if not _one_line(title):
        raise CliError(
            f"Некорректное название «{text}»",
            hint=f"Одна строка не длиннее {TITLE_MAX} знаков, любым языком — например: ИИС *1234",
        )
    return title


def _even_share(qty: Decimal, count: int) -> Decimal | None:
    """One of ``count`` equal parts of ``qty``; None when they would not come out even.

    A whole number splits into whole pieces only: three shares do not go round two prices. A fraction, grams of
    gold, may split into a fraction, so long as the part is a decimal that ends: 13.7 does not split three ways.
    """
    part = Fraction(qty) / count
    if part.denominator != 1 and (qty == qty.to_integral_value() or _unending(part.denominator)):
        return None
    return Decimal(part.numerator) / Decimal(part.denominator)


def _unending(denominator: int) -> bool:
    """Whether one ``denominator``-th is a decimal that never ends, like a third."""
    while denominator % 2 == 0:
        denominator //= 2
    while denominator % 5 == 0:
        denominator //= 5
    return denominator != 1


def parse_purchase(text: str) -> list[Purchase]:
    """``ТИКЕР:КОЛ-ВО@ЦЕНА[,ЦЕНА…]``: one purchase per price, so ``ТИКЕР@9736,9706`` is a piece at each of them."""
    match = _SPEC_RE.fullmatch(text.strip())
    if not match:
        raise CliError(f"Не понял «{text}»", hint=SPEC_HELP)
    symbol = match["symbol"]
    qty = Decimal(match["qty"]) if match["qty"] else None
    prices = [Decimal(part) for part in match["prices"].split(",")] if match["prices"] else []
    if qty is None:
        if not prices:
            raise CliError(f"В «{text}» не хватает количества", hint="Например SBER:10@250.50 или SBER:10")
        per_price = Decimal(1)
    else:
        if qty <= 0:
            raise CliError(f"В «{text}» количество должно быть больше нуля", hint=SPEC_HELP)
        if not prices:
            return [Purchase(symbol=symbol, qty=qty, in_lots=bool(match["unit"]))]
        per_price = _even_share(qty, len(prices))
        if per_price is None:
            raise CliError(
                f"В «{text}» {qty} шт не делятся на {len(prices)} цен поровну",
                hint="Несколько покупок — несколькими аргументами: SBER:1@250 SBER:2@260. "
                "Либо одна средняя цена: SBER:3@256.67",
            )
    return [Purchase(symbol=symbol, qty=per_price, price=price, in_lots=bool(match["unit"])) for price in prices]


def parse_cash(text: str) -> tuple[str, Decimal]:
    """``ВАЛЮТА=СУММА``: ``RUB=421.91``."""
    match = _CASH_SPEC_RE.fullmatch(text.strip())
    if not match or Decimal(match["amount"].replace(",", ".")) <= 0:
        raise CliError(f"Не понял «{text}»", hint=CASH_HELP)
    return match["code"].upper(), Decimal(match["amount"].replace(",", "."))


def parse_qty(text: str) -> Decimal:
    """``--qty``: a positive number of pieces (or of the money's units)."""
    try:
        number = Decimal(text.strip().replace(",", "."))
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite() or number <= 0:
        raise CliError(f"Некорректное количество «{text}»", hint="--qty: положительное число, например 1 или 0.5")
    return number


def withdraw(portfolio: CustomPortfolio, target: str, qty: Decimal | None = None) -> CustomPortfolio:
    """Take money or an instrument (all of it, or ``qty`` pieces, the oldest purchases first) out of the portfolio."""
    code = target.strip().upper()
    if code in portfolio.cash:
        if qty is not None and qty > portfolio.cash[code]:
            raise CliError(f"В портфеле «{portfolio.name}» {code} — {portfolio.cash[code]:f}, а убрать просят {qty:f}")
        if qty is not None:
            portfolio.cash[code] -= qty
        if qty is None or not portfolio.cash[code]:
            portfolio.cash.pop(code)
        return portfolio

    wanted = target.strip().lower()
    indexes = [
        number
        for number, purchase in enumerate(portfolio.purchases)
        if purchase.symbol.lower() == wanted or purchase.symbol.lower().startswith(wanted + "_")
    ]
    if not indexes:
        raise CliError(f"В портфеле «{portfolio.name}» нет «{target}»", hint="Что там есть: ti custom list <имя>")
    symbols = sorted({portfolio.purchases[number].symbol for number in indexes})
    if len(symbols) > 1:
        raise CliError(
            f"«{target}» в портфеле «{portfolio.name}» подходит к нескольким позициям",
            hint="Уточните: " + ", ".join(symbols),
        )
    held = sum((portfolio.purchases[number].qty for number in indexes), Decimal(0))
    if qty is not None and qty > held:
        raise CliError(f"В портфеле «{portfolio.name}» {symbols[0]} — {held:f}, а убрать просят {qty:f}")
    kept: list[Purchase] = []
    left = qty
    for number, purchase in enumerate(portfolio.purchases):  # file order: the oldest purchase goes first
        if number not in indexes:
            kept.append(purchase)
        elif left is not None:
            if purchase.qty > left:
                kept.append(replace(purchase, qty=purchase.qty - left))
                left = Decimal(0)
            else:
                left -= purchase.qty
    portfolio.purchases = tuple(kept)
    return portfolio
