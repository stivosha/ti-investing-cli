from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from .ansi import BOLD, CYAN, DIM, MAGENTA, YELLOW, Palette
from .api import interval_label
from .chart import floor_of, moving_average, price_bounds, render_chart
from .custom import short
from .format import (
    DASH,
    Cell,
    bar,
    dwidth,
    fmt_money,
    fmt_num,
    fmt_pct,
    fmt_qty,
    fmt_quote,
    price_decimals,
    table,
    truncate,
)
from .icons import icon
from .models import (
    KIND_LABELS,
    KIND_NAMES,
    KIND_ORDER,
    KIND_UNITS,
    Account,
    Candle,
    CustomPortfolio,
    Instrument,
    kind_title,
    shown_kind,
)
from .service import STALE, Chart, Portfolio, Quote, Row, sort_rows
from .values import MSK, UTC, to_msk

MAX_NAME = 30
_MA_COLORS = (YELLOW, MAGENTA, CYAN)


def _heading(left: str, right: str, width: int, pal: Palette) -> str:
    gap = width - dwidth(left) - dwidth(right)
    if gap < 3:  # too narrow for both on one line
        return pal.wrap(left, BOLD) + "\n  " + pal.wrap(right, DIM)
    return pal.wrap(left, BOLD) + " " * gap + pal.wrap(right, DIM)


def _name_width(width: int, reserved: int) -> int:
    """Width of the "Название" column: it takes whatever is left after ``reserved`` columns."""
    return max(10, min(MAX_NAME, width - reserved))


def _stamp() -> str:
    return datetime.now(UTC).astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК")


def _grouped(rows: Sequence[Row]) -> list[tuple[str, list[Row]]]:
    groups: dict[str, list[Row]] = {}
    for row in rows:
        groups.setdefault(row.kind, []).append(row)
    known = [kind for kind in KIND_ORDER if kind in groups]
    rest = sorted(kind for kind in groups if kind not in KIND_ORDER)
    return [(kind, groups[kind]) for kind in known + rest]


def _share(part: Decimal | None, whole: Decimal | None) -> Decimal | None:
    return part / whole * 100 if part is not None and whole else None


def _price_decimals(rows: Sequence[Row]) -> dict[str, int]:
    decimals: dict[str, int] = {}
    for row in rows:
        decimals[row.currency] = max(decimals.get(row.currency, 0), price_decimals(row.avg_price, row.price))
    return decimals


# ---- accounts ------------------------------------------------------------------------------------


def render_accounts(accounts: Sequence[Account], pal: Palette) -> list[str]:
    rows = []
    for number, account in enumerate(accounts, start=1):
        style = "" if account.usable else pal.dim
        rows.append(
            [
                Cell(str(number), style),
                Cell(account.id, style),
                Cell(account.type_label, style),
                Cell(account.status_label, style),
                Cell(account.name, style),
                Cell(account.access_label, style),
            ]
        )
    return [pal.wrap("СЧЕТА", BOLD)] + table(["#", "ID", "Тип", "Статус", "Название", "Доступ"], rows, ">><<<<", pal)


def accounts_to_json(accounts: Sequence[Account]) -> list[dict]:
    return [
        {
            "id": account.id,
            "name": account.name,
            "type": account.type,
            "status": account.status,
            "access_level": account.access,
            "opened_date": account.opened_date.isoformat() if account.opened_date else None,
        }
        for account in accounts
    ]


def custom_to_json(spec: CustomPortfolio) -> dict:
    """The user's own portfolio next to the accounts: everything ``-a`` accepts is in one list."""
    return {
        "id": spec.name,
        "name": spec.title,  # where a broker's account has its name
        "type": "custom",
        "note": spec.note,
        "cash": {code: f"{amount:f}" for code, amount in sorted(spec.cash.items())},
        "positions": [purchase.to_dict() for purchase in spec.purchases],
    }


def render_custom_index(
    portfolios: Sequence[CustomPortfolio], broken: Sequence[tuple[str, str]], pal: Palette
) -> list[str]:
    out = [pal.wrap("СВОИ ПОРТФЕЛИ", BOLD) + pal.wrap("   ti portfolio -a <имя>; добавить: ti custom add", DIM)]
    rows = [
        [
            Cell(spec.name, pal.bold),
            Cell(spec.title or DASH),
            Cell(str(len(spec.purchases))),
            Cell(", ".join(f"{code} {fmt_num(amount, 2)}" for code, amount in sorted(spec.cash.items())) or DASH),
            Cell(truncate(spec.note, 40)),
        ]
        for spec in portfolios
    ]
    out += table(["Имя", "Название", "Позиций", "Деньги", "Заметка"], rows, "<<<<<<", pal)
    for name, problem in broken:
        out.append(pal.wrap(f"  {name}: не читается — {problem}", DIM))
    return out


def render_custom(spec: CustomPortfolio, pal: Palette, width: int) -> list[str]:
    """What the file says, without asking the API: the purchases and the money as they were entered."""
    out = [
        _heading(f"СВОЙ ПОРТФЕЛЬ «{spec.name}»", short(spec.path), width, pal),
        "",
    ]
    if spec.purchases:
        rows = [
            [
                Cell(purchase.symbol, pal.bold),
                Cell(fmt_qty(purchase.qty) + (" лот." if purchase.in_lots else "")),
                Cell(fmt_num(purchase.price) if purchase.price is not None else DASH),
            ]
            for purchase in spec.purchases
        ]
        out += table(["Тикер", "Кол-во", "Цена покупки"], rows, "<>>", pal)
    if spec.cash:
        out.append(
            "  Деньги: " + ", ".join(f"{code} {fmt_num(amount, 2)}" for code, amount in sorted(spec.cash.items()))
        )
    if not spec.purchases and not spec.cash:
        out.append("Позиций нет.")
    if spec.title:
        out.append("  Название: " + spec.title)
    if spec.note:
        out.append("  Заметка: " + spec.note)
    out.append(pal.wrap(f"Показать: ti portfolio -a {spec.name}", DIM))
    return out


# ---- portfolio -----------------------------------------------------------------------------------


def _positions_table(kind: str, rows: Sequence[Row], pf: Portfolio, pal: Palette, width: int, icons: bool) -> list[str]:
    unit = KIND_UNITS.get(kind, "")
    # Columns give way as the terminal narrows: the native-currency value, then the average price.
    has_foreign = any(row.currency and row.currency != pf.currency for row in rows)
    lost = 3 if icons else 0  # what the icon's column takes from the name: a cell and a separator on each side
    foreign = has_foreign and width >= 105
    average = width >= 90 + lost
    ticker_w = max(5, *(len(row.label) for row in rows))
    name_w = _name_width(width, 51 + ticker_w + 13 * average + 13 * foreign + lost)
    headers = ([""] if icons else []) + ["Тикер", "Название", "Кол-во"] + (["Средняя"] if average else [])
    headers += ["Цена", "Стоимость"]
    headers += ["В валюте"] if foreign else []
    headers += ["Доля"]
    aligns = ("<" if icons else "") + "<<>" + (">" if average else "") + ">>" + (">" if foreign else "") + ">"
    decimals = _price_decimals(rows)
    body = []
    for row in rows:
        price_cells = [Cell(fmt_money(row.price, row.currency, decimals.get(row.currency, 2)))]
        cells = [
            *([Cell(icon(kind, row.color, pal))] if icons else []),  # the icon comes first in the line
            Cell(row.label, pal.bold),
            Cell(truncate(row.name, name_w)),
            Cell(fmt_qty(row.qty) + unit + ("*" if row.blocked is not None or row.blocked_lots is not None else "")),
        ]
        if average:
            cells.append(Cell(fmt_money(row.avg_price, row.currency, decimals.get(row.currency, 2))))
        cells += price_cells + [Cell(fmt_money(row.value_pf, pf.currency))]
        if foreign:
            cells.append(Cell(fmt_money(row.value, row.currency) if row.currency != pf.currency else DASH))
        cells.append(Cell(fmt_pct(row.weight, sign=False)))
        body.append(cells)
    total = pf.class_total(kind)
    body.append(
        ([Cell("")] if icons else [])
        + [Cell("Итого", pal.bold)]
        + [Cell("")] * (3 + average)
        + [Cell(fmt_money(total, pf.currency), pal.bold)]
        + ([Cell("")] if foreign else [])
        + [Cell(fmt_pct(_share(total, pf.total), sign=False), pal.bold)]
    )
    lines = table(headers, body, aligns, pal)
    for row in rows:  # locked lots are a footnote rather than a wide cell
        if row.blocked is not None:
            note = f"{row.label}: заблокировано {fmt_qty(row.blocked)}{unit}"
        elif row.blocked_lots is not None:
            note = f"{row.label}: заблокировано {fmt_qty(row.blocked_lots)} лот."  # the lot size is unknown
        else:
            continue
        lines.append(f"  {pal.wrap('*', DIM)} {pal.wrap(note, DIM)}")
    return lines


def _cash_table(pf: Portfolio, pal: Palette, icons: bool) -> list[str]:
    cash = sort_rows(pf.cash, "value")
    foreign = any(row.currency != pf.currency for row in cash)
    headers = ([""] if icons else []) + ["Валюта", "Сумма"] + ([f"≈ {pf.currency}"] if foreign else []) + ["Доля"]
    body = []
    for row in cash:
        cells = [Cell(icon("currency", row.color, pal))] if icons else []
        cells.append(Cell(row.currency or DASH, pal.bold))
        cells.append(Cell(fmt_money(row.value, row.currency)))
        if foreign:
            converted = fmt_money(row.value_pf, pf.currency) if row.currency != pf.currency else DASH
            cells.append(Cell(converted))
        cells.append(Cell(fmt_pct(row.weight, sign=False)))
        body.append(cells)
    total = pf.class_total("currency")
    body.append(
        [Cell("Итого", pal.bold)]
        + ([Cell("")] if icons else [])
        + [Cell(fmt_money(total, pf.currency), pal.bold)]
        + ([Cell("")] if foreign else [])
        + [Cell(fmt_pct(_share(total, pf.total), sign=False), pal.bold)]
    )
    return table(headers, body, "<" * (2 if icons else 1) + ">" + (">" if foreign else "") + ">>", pal)


def _virtual_table(rows: Sequence[Row], pf: Portfolio, pal: Palette, name_w: int) -> list[str]:
    body = [
        [
            Cell(row.label, pal.bold),
            Cell(truncate(row.name, name_w)),
            Cell(KIND_LABELS.get(row.kind, row.kind)),
            Cell(fmt_qty(row.qty)),
            Cell(fmt_money(row.value_pf, pf.currency)),
            Cell(row.expires.astimezone(MSK).strftime("%d.%m.%Y") if row.expires else DASH),
        ]
        for row in sort_rows(rows, "value")
    ]
    return table(["Тикер", "Название", "Тип", "Кол-во", "Стоимость", "Срок"], body, "<<<>>>", pal)


def _structure(pf: Portfolio, pal: Palette, width: int) -> list[str]:
    out = [pal.wrap("СТРУКТУРА", BOLD)]
    bar_width = max(10, min(50, width - 56))
    for kind, _rows in _grouped(pf.rows):
        total = pf.class_total(kind)
        share = _share(total, pf.total)
        name = KIND_NAMES.get(kind, kind_title(kind))
        line = f"  {name:<18}{pal.wrap(f'{fmt_pct(share, sign=False):>7}', DIM)}  {fmt_money(total, pf.currency):>16}  "
        out.append(line + (bar(share / 100, bar_width, pal) if share is not None else DASH))
    return out


def _narrow_note(pal: Palette, needed: int, hidden: str) -> str:
    return pal.wrap(f"Прим.: терминал уже {needed} колонок — скрыто: {hidden}", DIM)


def notes(pf: Portfolio, pal: Palette) -> list[str]:
    notes = []
    if pf.missing_rates:
        rates = ", ".join(sorted(pf.missing_rates))
        notes.append(f"Нет курса для {rates}: стоимость и доля в {pf.currency} не показаны")
    if pf.unpriced:
        notes.append(f"Нет текущей цены для {', '.join(pf.unpriced)}: стоимость и прибыль не показаны")
    for label, moment in sorted(pf.stale_prices.items()):
        notes.append(f"Цена {label} — последняя сделка от {to_msk(moment):%d.%m.%Y}")
    if pf.unset_cost:
        notes.append(f"У {pf.unset_cost} поз. не указана цена покупки — прибыль посчитана без них")
    if pf.failed_instruments:
        notes.append(
            f"Не удалось получить карточку инструмента для {pf.failed_instruments} поз. — показаны без названия"
        )
    if pf.source:
        notes.append(f"Свой портфель, файл: {short(pf.source)}")
    notes.extend(f"Пропущено: {problem}" for problem in pf.problems)
    return [pal.wrap(f"Прим.: {note}", DIM) for note in notes]


def render_portfolio(
    pf: Portfolio,
    pal: Palette,
    width: int,
    *,
    sort: str = "value",
    ascending: bool | None = None,
    icons: bool = True,
) -> list[str]:
    title = f"ПОРТФЕЛЬ · {pf.account.title} · {pf.account.id}"
    out = [_heading(title, f"в {pf.currency} · {_stamp()}", width, pal), ""]
    if not pf.rows:
        return out + ["Позиций нет."]
    icons = icons and width >= 80  # a decoration gives way before any number does
    lost = 3 if icons else 0
    for kind, rows in _grouped(pf.securities):
        out.append(pal.wrap(kind_title(kind), BOLD))
        out.extend(_positions_table(kind, sort_rows(rows, sort, ascending), pf, pal, width, icons))
        out.append("")
    if pf.cash:
        out.append(pal.wrap(kind_title("currency"), BOLD))
        out.extend(_cash_table(pf, pal, icons))
        out.append("")
    if pf.virtual_rows:
        out.append(pal.wrap("В РАСЧЁТАХ (виртуальные позиции)", BOLD))
        out.extend(_virtual_table(pf.virtual_rows, pf, pal, _name_width(width, 60)))
        out.append("")
    out.extend(_structure(pf, pal, width))
    out.append("")
    result = pf.expected_yield
    right = f"Прибыль/убыток: {fmt_money(result, pf.currency, sign=True)} {fmt_pct(pf.pnl_pct)}"
    out.append(_heading(f"ИТОГО {fmt_money(pf.total, pf.currency)}", right, width, pal))
    out.extend(notes(pf, pal))
    if width < 105 and any(row.currency and row.currency != pf.currency for row in pf.securities):
        out.append(_narrow_note(pal, 105, "стоимость в валюте инструмента"))
    if width < 90 + lost:
        out.append(_narrow_note(pal, 90 + lost, "средняя цена"))
    return out


_ICON_OF = {
    "metal": "иконка металла: у золота золотистый, у серебра серебристый",
    "share": "иконка эмитента: у Лукойла красный, у Сбербанка зелёный",
    "bond": "тип актива: у облигаций нет своей иконки",
    "currency": "тип актива: у денег на счёте нет своей иконки",
    "etf": "иконка фонда",
}
_ICON_ANYWHERE = "иконка инструмента, а если её нет — тип актива"
_ICON_EXAMPLE = {"metal": "#be9b5c", "share": "#e31d24"}  # gold and Lukoil, as the live API names them


def render_icons(on: bool, pal: Palette, width: int) -> list[str]:
    """The shape and the colour of every kind of asset; whether the icons are drawn is said in the heading."""
    out = [_heading("ИКОНКИ АКТИВОВ", "сейчас: " + ("вкл" if on else "выкл"), width, pal), ""]
    body = [
        [
            Cell(KIND_NAMES.get(kind, kind_title(kind))),
            Cell(icon(kind, _ICON_EXAMPLE.get(kind, ""), pal)),
            Cell(_ICON_OF.get(kind, _ICON_ANYWHERE)),
        ]
        for kind in KIND_ORDER
    ]
    out += table(["Тип актива", "Фигура", "Откуда цвет"], body, "<<<<", pal)
    out.append(pal.wrap("Слишком тёмный цвет иконки осветляется, чтобы фигура была видна на тёмном фоне.", DIM))
    out.append(pal.wrap("Выключить: ti icons off" if on else "Включить: ti icons on", DIM))
    return out


# ---- profit and loss -----------------------------------------------------------------------------


def _diverging(value: Decimal | None, scale: Decimal, half: int, pal: Palette) -> str:
    """Bar growing right of the center line for profit and left of it for loss."""
    if value is None or not scale:
        return ""
    size = round(abs(value) / scale * half)
    if value >= 0:
        return " " * half + "▏" + pal.paint("█" * size, pal.green)
    return " " * (half - size) + pal.paint("█" * size, pal.red) + "▏"


def _pnl_table(rows: Sequence[Row], pf: Portfolio, pal: Palette, width: int) -> list[str]:
    if not rows:
        return ["  Позиций с оцененной прибылью нет."]
    prices = width >= 100  # average and last price give way in a narrow terminal; `ti portfolio` has them
    ticker_w = max(5, *(len(row.label) for row in rows))
    reserved = 42 + ticker_w + 26 * prices  # everything but the name and the bar
    free = width - reserved
    # the name shows the longest title in full (up to MAX_NAME); the bar takes what is left, 9 cells at the very least
    longest = min(MAX_NAME, max(dwidth(row.name) for row in rows))
    name_w = max(10, min(longest, free - 9))
    half = max(4, min(15, (free - name_w - 1) // 2))
    scale = max((abs(row.pnl) for row in rows if row.pnl is not None), default=Decimal(0))
    decimals = _price_decimals(rows)
    body = []
    for row in rows:
        cells = [Cell(row.label, pal.bold), Cell(truncate(row.name, name_w)), Cell(fmt_qty(row.qty))]
        if prices:
            cells += [
                Cell(fmt_money(row.avg_price, row.currency, decimals.get(row.currency, 2))),
                Cell(fmt_money(row.price, row.currency, decimals.get(row.currency, 2))),
            ]
        cells += [
            Cell(fmt_money(row.pnl, pf.currency, sign=True), pal.of_change(row.pnl)),
            Cell(fmt_pct(row.pnl_pct), pal.of_change(row.pnl_pct)),
            Cell(_diverging(row.pnl, scale, half, pal)),
        ]
        body.append(cells)
    total = sum((row.pnl for row in rows if row.pnl is not None), Decimal(0))
    body.append(
        [Cell("Итого", pal.bold)]
        + [Cell("")] * (2 + 2 * prices)
        + [Cell(fmt_money(total, pf.currency, sign=True), pal.bold), Cell("", pal.bold), Cell("")]
    )
    headers = ["Тикер", "Название", "Кол-во"] + (["Средняя", "Цена"] if prices else []) + ["P/L", "P/L %", "Вклад"]
    return table(headers, body, "<<>" + (">>" if prices else "") + ">>>", pal)


def _pnl_by_class(pf: Portfolio, pal: Palette, width: int) -> list[str]:
    classes = []
    for kind, rows in _grouped(pf.securities):
        known = [row.pnl for row in rows if row.pnl is not None]
        pnl = sum(known, Decimal(0)) if known else None
        value = pf.class_total(kind)
        cost = value - pnl if value is not None and pnl is not None else None
        classes.append((kind, pnl, pnl / cost * 100 if cost and cost > 0 else None))
    scale = max((abs(pnl) for _, pnl, _ in classes if pnl is not None), default=Decimal(0))
    bar_width = max(10, min(50, width - 56))
    out = []
    for kind, pnl, pct in classes:
        name = KIND_NAMES.get(kind, kind_title(kind))
        style = pal.of_change(pnl)
        amount = pal.paint(f"{fmt_money(pnl, pf.currency, sign=True):>16}", style)
        fill = round(abs(pnl) / scale * bar_width) if pnl and scale else 0
        column = "▏" + pal.paint("█" * fill, style)
        out.append(f"  {name:<18}{amount}  {fmt_pct(pct):>8}  {column}")
    return out


def render_pnl(
    pf: Portfolio,
    pal: Palette,
    width: int,
    *,
    sort: str = "pnl",
    ascending: bool | None = None,
    limit: int | None = None,
) -> list[str]:
    currency = pf.currency
    result = pf.expected_yield
    out = [_heading(f"ДОХОДНОСТЬ · {pf.account.title} · {pf.account.id}", f"в {currency} · {_stamp()}", width, pal), ""]
    summary = [
        ("Нереализованная прибыль", fmt_money(result, currency, sign=True), fmt_pct(pf.pnl_pct)),
        ("Стоимость портфеля", fmt_money(pf.total, currency), ""),
        ("Себестоимость позиций", fmt_money(pf.securities_cost, currency), ""),
        ("Денежные средства", fmt_money(pf.class_total("currency"), currency), ""),
    ]
    for number, (label, amount, pct) in enumerate(summary):
        headline = number == 0
        left = "  " + (pal.wrap(f"{label:<28}", BOLD) if headline else f"{label:<28}")
        right = pal.paint(f"{amount:>18}", pal.bold) if headline else f"{amount:>18}"
        out.append(left + right + (pal.paint(f"  {pct}", pal.of_change(result)) if pct else ""))
    rows = sort_rows((row for row in pf.securities if row.pnl is not None or row.value), sort, ascending)
    out.append("")
    out.append(pal.wrap("ПРИБЫЛЬ И УБЫТОК ПО ПОЗИЦИЯМ", BOLD))
    out.extend(_pnl_table(rows[:limit] if limit else rows, pf, pal, width))
    out.append("")
    out.append(pal.wrap("ПО КЛАССАМ АКТИВОВ", BOLD))
    out.extend(_pnl_by_class(pf, pal, width))
    out.extend(notes(pf, pal))
    if width < 100:
        out.append(_narrow_note(pal, 100, "средняя и текущая цена"))
    return out


# ---- market data ---------------------------------------------------------------------------------


def render_quotes(quotes: Sequence[Quote], pal: Palette) -> list[str]:
    body = []
    for quote in quotes:
        instrument = quote.instrument
        body.append(
            [
                Cell(instrument.ticker or instrument.figi, pal.bold),
                Cell(instrument.name),
                Cell(KIND_LABELS.get(shown_kind(instrument), instrument.kind)),
                Cell(fmt_quote(quote.price, instrument.currency, bond=instrument.kind == "bond")),
                Cell(pal.paint(fmt_pct(quote.change_pct), pal.of_change(quote.change_pct))),
                Cell(quote.time.astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S") if quote.time else DASH),
            ]
        )
    return [pal.wrap("КОТИРОВКИ", BOLD)] + table(
        ["Тикер", "Название", "Тип", "Цена", "За день", "Время (МСК)"], body, "<<<>>>", pal
    )


def search_to_json(found: Sequence[Instrument]) -> list[dict]:
    """What ``ti find`` lists, one object per instrument; the currency is left out, as search results carry none."""
    return [
        {
            "ticker": item.ticker or None,
            "class_code": item.class_code or None,
            "name": item.name or None,
            "type": shown_kind(item),
            "isin": item.isin or None,
            "figi": item.figi or None,
            "uid": item.uid or None,
            "api_trade": item.api_trade,
        }
        for item in found
    ]


def render_search(query: str, found: Sequence[Instrument], pal: Palette, *, limit: int) -> list[str]:
    shown = found[:limit]
    more = f" (показано {len(shown)})" if len(shown) < len(found) else ""
    body = [
        [
            Cell(instrument.ticker, pal.bold),
            Cell(instrument.class_code),
            Cell(KIND_LABELS.get(shown_kind(instrument), instrument.kind)),
            Cell(instrument.name),
            Cell("да" if instrument.api_trade else "нет", "" if instrument.api_trade else pal.dim),
            Cell(instrument.figi or instrument.uid, pal.dim),
        ]
        for instrument in shown
    ]
    title = f"НАЙДЕНО ПО ЗАПРОСУ «{query}»: {len(found)}{more}"
    return [pal.wrap(title, BOLD)] + table(["Тикер", "Класс", "Тип", "Название", "API", "FIGI"], body, "<<<<<<<", pal)


def draw_chart(
    chart: Chart,
    pal: Palette,
    width: int,
    height: int,
    *,
    style: str,
    volume: bool,
    now: datetime,
    note: bool = True,
    average: Decimal | None = None,
) -> list[str]:
    """A loaded chart as it is shown: its heading, then the plot; ``note`` adds the remark about a quiet board.

    ``average`` is what was paid for the instrument: a dashed line, named in the heading.
    """
    shown = chart.shown
    if average is not None and average <= 0:  # the API names no price for some of what is held
        average = None
    # A bond's candles are in percent of its nominal: the line of what was paid goes to the same units, while
    # the heading goes on saying what was paid, in money
    level = average / chart.unit if average is not None and chart.unit else average
    averages = [(period, moving_average(chart.candles, period)) for period in chart.ma_periods]
    low, high = price_bounds(shown, [values[-len(shown) :] for _, values in averages], level)
    missed = None  # the price paid lies too far from the candles to be drawn: said in the heading, and which way
    if level is not None and not low <= level <= high:
        missed = "ниже графика" if level < low else "выше графика"
    lines = chart_header(
        chart.instrument,
        shown,
        chart.interval.key,
        chart.interval.delta,
        chart.ma_periods,
        pal,
        width,
        average=average,
        missed=missed,
    )
    if note and now - shown[-1].time > STALE:
        quiet = f"торгов на этой площадке не было с {to_msk(shown[-1].time):%d.%m.%Y}"
        lines.append("  " + pal.wrap(f"({quiet}; другие площадки: ti find {chart.instrument.ticker})", DIM))
    lines.append("")
    lines.extend(
        render_chart(
            chart.candles,
            since=chart.since,
            interval=chart.interval,
            width=width,
            height=height,
            style=style,
            mas=averages,
            volume=volume,
            average=level,
            pal=pal,
        )
    )
    return lines


def chart_header(
    instrument: Instrument,
    shown: Sequence[Candle],
    interval_key: str,
    interval_delta: timedelta,
    ma_periods: Sequence[int],
    pal: Palette,
    width: int,
    *,
    average: Decimal | None = None,
    missed: str | None = None,
) -> list[str]:
    """The name of the instrument, its prices over the period, and what the lines in the plot are."""
    first, last = shown[0], shown[-1]
    currency = instrument.currency
    decimals = price_decimals(*(candle.close for candle in shown))
    change = (last.close / first.open - Decimal(1)) * 100 if first.open else None
    date_format = "%d.%m.%Y %H:%M" if interval_delta < timedelta(days=1) else "%d.%m.%Y"
    span = " – ".join(to_msk(candle.time).strftime(date_format) for candle in (first, last))
    left = f"{instrument.full_ticker} · {instrument.name}"
    zone = " · время МСК" if interval_delta < timedelta(days=1) else ""
    out = [_heading(left, f"{interval_label(interval_key)} свечи · {span}{zone}", width, pal)]
    low = floor_of(shown)
    high = max(candle.high for candle in shown)
    bond = instrument.kind == "bond"  # its candles are in percent of the nominal, not in money
    facts = [
        f"закр {fmt_quote(last.close, currency, decimals, bond=bond)}",
        pal.paint(f"{fmt_pct(change)} за период", pal.of_change(change)),
        f"мин {fmt_quote(low, currency, decimals, bond=bond)}",
        f"макс {fmt_quote(high, currency, decimals, bond=bond)}",
    ]
    if average is not None:
        fine = 0 if bond else decimals  # a bond's decimals are those of the percent, not of the money that was paid
        paid = fmt_money(average, currency, max(fine, price_decimals(average)))
        facts.append(pal.paint(f"┄ средняя {paid}", pal.average) + (pal.wrap(f" ({missed})", DIM) if missed else ""))
    if not last.complete:
        facts.append(pal.wrap("(последняя свеча формируется)", DIM))
    legend = [pal.wrap(f"─ MA{period}", _MA_COLORS[index % 3]) for index, period in enumerate(ma_periods)]
    items = facts + legend
    while len(items) > 1 and dwidth("   ".join(items)) > width - 2:
        items = items[:-1]  # too long for the line: the last of it gives way first, whole rather than half a word
    out.append("  " + "   ".join(items))
    return out
