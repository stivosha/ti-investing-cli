from __future__ import annotations

import argparse
import contextlib
import getpass
import io
import json
import os
import platform
import re
import shutil
import ssl
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from . import __version__, custom, tui
from .ansi import BOLD, DIM, GREEN, RED, Palette, color_depth, colors_enabled
from .api import INTERVAL_HELP, INTERVALS, PROD_URL, ROOT_CA_SHA256, SANDBOX_URL, TinkoffClient, bundled_root_ca
from .cache import InstrumentCache
from .chart import STYLES
from .config import CURRENCIES, cache_path, config_path, load_settings, mask_token, resolve_token, save_settings
from .errors import AmbiguousInstrument, CliError, ConfigError
from .format import fmt_money, fmt_num, fmt_qty
from .models import (
    KIND_LABELS,
    KIND_UNITS,
    METAL_CODES,
    OWN_PORTFOLIO,
    Account,
    CustomPortfolio,
    Instrument,
    shown_kind,
)
from .service import EVERYTHING, SORT_KEYS, TinkoffService, paid
from .values import MSK, UTC, iso
from .views import (
    accounts_to_json,
    custom_to_json,
    draw_chart,
    render_accounts,
    render_custom,
    render_custom_index,
    render_icons,
    render_pnl,
    render_portfolio,
    render_quotes,
    render_search,
    search_to_json,
)

EXAMPLES = """\
Примеры:
  ti                              экран с вкладками: портфель с прибылью, котировки и графики, структура
  ti login                       сохранить токен (достаточно read-only)
  ti portfolio                   позиции, структура и итог
  ti pnl                         прибыль/убыток по позициям
  ti chart SBER                  график за год
  ti chart SBER -p 5d -i 15m     15-минутные свечи за 5 дней
  ti chart SBER --avg           со средней ценой покупки из счёта по умолчанию
  ti chart SBER -s candles --ma 20,50 --volume -p 6M
  ti quote SBER LKOH             последние цены и изменение за день
  ti find сбербанк               поиск инструмента
  ti custom add gold GLDRUB_TOM@9736,9706 --cash RUB=421.91
                                 свой портфель: позиции, которых не видно в API
  ti portfolio -a gold           показать свой портфель
  ti icons                       что означают фигуры и цвета в начале строк активов; ti icons off — убрать их
"""

_PERIOD_RE = re.compile(r"^(\d*)\s*(mo|m|w|d|h|y)$", re.I)
_PERIOD_UNITS = {"h": "hours", "d": "days", "w": "weeks", "m": "days", "mo": "days", "y": "days"}
_PERIOD_FACTORS = {"h": 1, "d": 1, "w": 7, "m": 30, "mo": 30, "y": 365}


def parse_period(text: str) -> timedelta | None:
    """``1d``, ``2w``, ``6m``, ``1y``; None for ``all``."""
    if text.strip().lower() in ("all", "всё", "все"):
        return None
    match = _PERIOD_RE.fullmatch(text.strip())
    if not match or (match[1] and int(match[1]) == 0):
        raise CliError(f"Не понял период «{text}»", hint="Например: 1d, 5d, 2w, 6m, 1y, all")
    unit = match[2].lower()
    return timedelta(**{_PERIOD_UNITS[unit]: int(match[1] or 1) * _PERIOD_FACTORS[unit]})


def _parse_date(text: str, now: datetime, *, end_of_day: bool = False) -> datetime:
    """A ``YYYY-MM-DD`` day in Moscow time; today or a later date means "up to now"."""
    try:
        local = datetime.strptime(text.strip(), "%Y-%m-%d")
    except ValueError:
        raise CliError(f"Не понял дату «{text}»", hint="Формат: ГГГГ-ММ-ДД, например 2026-01-31") from None
    local = local.replace(tzinfo=MSK)
    if local >= now.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0):
        return now
    if end_of_day:
        local += timedelta(days=1, microseconds=-1)
    return local.astimezone(UTC)


def _parse_mas(text: str | None) -> list[int]:
    if not text or text.strip().lower() in ("off", "no", "-"):
        return []
    periods = []
    for part in text.split(","):
        part = part.strip().removeprefix("ma").removeprefix("MA")
        if not part.isdigit() or not 1 <= int(part) <= 500:
            raise CliError(f"Некорректный период скользящей средней «{part}»", hint="Например: --ma 20,50")
        periods.append(int(part))
    return sorted(set(periods))


def _use_bundled_ca() -> bool:
    # Same switch as the official Python SDK (SSL_TBANK_VERIFY), except the bundled root is on by default.
    return os.environ.get("SSL_TBANK_VERIFY", "true").strip().lower() not in ("0", "false", "no", "off")


def _validate_base_url(url: str) -> str:
    parts = urlsplit(url)
    loopback = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if parts.scheme not in ("https", "http") or not parts.hostname or (parts.scheme == "http" and not loopback):
        raise CliError(
            f"Недопустимый адрес API: {url}",
            hint="Допускается только https:// (http:// — для localhost): токен не должен уходить по открытому каналу",
        )
    return url.rstrip("/")


class App:
    """Per-invocation context: output settings, config file and a lazily created API service."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.out = sys.stdout
        self.pal = Palette(colors_enabled(self.out, getattr(args, "color", "auto")), colors=color_depth())
        size = shutil.get_terminal_size((112, 36)) if self.out.isatty() else os.terminal_size((112, 36))
        self.width, self.height = size.columns, size.lines
        self.settings_path = config_path()
        self.settings = load_settings(self.settings_path)
        self._service: TinkoffService | None = None

    @property
    def sort_direction(self) -> bool | None:
        """None keeps each column's default direction (numbers biggest-first, text A→Z)."""
        return True if self.args.asc else None

    def emit(self, lines: Sequence[str]) -> None:
        print("\n".join(line.rstrip() for line in lines))

    @property
    def base_url(self) -> str:
        url = (
            getattr(self.args, "base_url", None)
            or os.environ.get("TINVEST_BASE_URL")
            or (SANDBOX_URL if getattr(self.args, "sandbox", False) else PROD_URL)
        )
        return _validate_base_url(url)

    def new_client(self, token: str) -> TinkoffClient:
        return TinkoffClient(
            token,
            base_url=self.base_url,
            ca_file=getattr(self.args, "ca_file", None),
            use_bundled_ca=_use_bundled_ca(),
        )

    def service(self) -> TinkoffService:
        if self._service is None:
            token, _ = resolve_token(getattr(self.args, "token", None), self.settings, self.settings_path)
            if token is None:
                raise _no_token()
            cache = None if getattr(self.args, "no_cache", False) else InstrumentCache(cache_path())
            self._service = TinkoffService(self.new_client(token), cache)
            account = os.environ.get("TINVEST_ACCOUNT") or self.settings.get("account")
            self._service.default_account = str(account) if account else None
        return self._service

    def close(self) -> None:
        if self._service is not None:
            self._service.client.close()

    def currency(self) -> str:
        value = (
            getattr(self.args, "currency", None)
            or os.environ.get("TINVEST_CURRENCY")
            or self.settings.get("currency")
            or "RUB"
        )
        value = str(value).upper()
        if value not in CURRENCIES:
            raise CliError(f"Валюта «{value}» недоступна", hint="API умеет считать итог в: " + ", ".join(CURRENCIES))
        return value

    def icons(self) -> bool:
        """Whether every line of an asset starts with its icon: off only when ``ti icons off`` said so."""
        return str(self.settings.get("icons", "on")).lower() not in ("off", "false", "no", "0")


def _no_token() -> ConfigError:
    return ConfigError(
        "Токен не найден",
        hint="Выпустите read-only токен: tbank.ru → настройки профиля → Т-Инвестиции → Токены T-Bank Invest API. "
        "Затем: ti login — или задайте переменную TINVEST_TOKEN",
    )


def _read_token() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("Токен T-Invest API (ввод не отображается): ").strip()
    return sys.stdin.readline().strip()


# ---- commands ------------------------------------------------------------------------------------


def cmd_accounts(app: App) -> int:
    accounts = app.service().accounts()
    found, broken = custom.scan()  # the user's own portfolios are shown with the accounts: ``-a`` takes both
    if app.args.json:
        payload = [*accounts_to_json(accounts), *(custom_to_json(spec) for spec in found)]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        lines = render_accounts(accounts, app.pal)
        if found or broken:
            lines += ["", *render_custom_index(found, broken, app.pal)]
        app.emit(lines)
    return 0


def _load_portfolio(app: App):
    return app.service().show(app.args.account, app.currency())


def cmd_portfolio(app: App) -> int:
    portfolio = _load_portfolio(app)
    if app.args.json:
        print(json.dumps(portfolio.to_dict(), ensure_ascii=False, indent=2))
    else:
        app.emit(
            render_portfolio(
                portfolio, app.pal, app.width, sort=app.args.sort, ascending=app.sort_direction, icons=app.icons()
            )
        )
    return 0


def cmd_pnl(app: App) -> int:
    portfolio = _load_portfolio(app)
    if app.args.limit is not None and app.args.limit < 1:
        raise CliError("--limit должен быть ≥ 1")
    if app.args.json:
        print(json.dumps(portfolio.to_dict(), ensure_ascii=False, indent=2))
    else:
        app.emit(
            render_pnl(
                portfolio,
                app.pal,
                app.width,
                sort=app.args.sort,
                ascending=app.sort_direction,
                limit=app.args.limit,
            )
        )
    return 0


def cmd_chart(app: App) -> int:
    args = app.args
    service = app.service()
    instrument = service.resolve(args.symbol)
    now = datetime.now(UTC)
    dated = bool(args.from_date or args.to_date)  # an exact window is shown as asked, without sliding or remarks
    chart = service.chart(
        instrument,
        period=None if args.from_date else parse_period(args.period),
        start=_parse_date(args.from_date, now) if args.from_date else None,
        end=_parse_date(args.to_date, now, end_of_day=True) if args.to_date else now,
        interval=args.interval,
        mas=_parse_mas(args.ma),
        now=now,
    )
    shown = chart.shown
    if not shown:
        raise CliError(
            f"По инструменту {instrument.full_ticker} нет свечей за период «{args.period}»",
            hint=f"Вся история: ti chart {instrument.full_ticker} -p all"
            + (f"; другие площадки этой бумаги: ti find {instrument.ticker}" if instrument.ticker else ""),
        )

    average, held = None, ""
    if args.avg:  # the line of what was paid: a whole portfolio is read for it, so it is asked for
        portfolio = service.show(args.account, app.currency())
        average, held = paid(portfolio, instrument), portfolio.account.title

    if args.json:
        print(
            json.dumps(
                {
                    "instrument": instrument.full_ticker,
                    "name": instrument.name,
                    "currency": instrument.currency,
                    "interval": chart.interval.key,
                    "average": f"{average:f}" if average is not None else None,
                    "candles": [
                        {
                            "time": iso(candle.time),
                            "open": f"{candle.open:f}",
                            "high": f"{candle.high:f}",
                            "low": f"{candle.low:f}",
                            "close": f"{candle.close:f}",
                            "volume": f"{candle.volume:f}",
                            "complete": candle.complete,
                        }
                        for candle in shown
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    width = min(args.width or app.width, 220)
    if args.height:
        height = args.height
    else:
        height = max(10, min(40, app.height - 8)) if app.out.isatty() else 24
    app.emit(
        draw_chart(
            chart,
            app.pal,
            width,
            height,
            style=args.style,
            volume=args.volume,
            now=now,
            note=not dated,
            average=average,
        )
    )
    if args.avg and average is None:
        print(f"Прим.: в портфеле «{held}» нет {instrument.full_ticker} с ценой покупки — линии средней цены нет")
    return 0


def cmd_quote(app: App) -> int:
    service = app.service()
    instruments = [service.resolve(symbol) for symbol in app.args.symbols]
    quotes = service.quotes(instruments)
    if app.args.json:
        print(json.dumps([quote.to_dict() for quote in quotes], ensure_ascii=False, indent=2))
    else:
        app.emit(render_quotes(quotes, app.pal))
    return 0


def cmd_find(app: App) -> int:
    if app.args.limit < 1:
        raise CliError("--limit должен быть ≥ 1")
    found = [
        instrument
        for instrument in app.service().search(app.args.query)
        if not app.args.kind or shown_kind(instrument) == app.args.kind
    ]
    if app.args.json:
        print(json.dumps(search_to_json(found[: app.args.limit]), ensure_ascii=False, indent=2))
        return 0
    app.emit(render_search(app.args.query, found, app.pal, limit=app.args.limit))
    return 0


def cmd_login(app: App) -> int:
    args = app.args
    token = (args.token or _read_token()).strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise CliError("Токен не указан", hint="ti login --token t.xxx, либо передайте токен через TINVEST_TOKEN")
    settings = dict(app.settings)
    settings["token"] = token
    save_settings(app.settings_path, settings)
    print(f"Токен сохранён в {app.settings_path} (права 0600).")
    if not args.check:
        return 0
    try:
        started = time.perf_counter()
        with app.new_client(token) as client:
            accounts = [Account.from_api(item) for item in client.get_accounts() if isinstance(item, dict)]
    except CliError as exc:
        if exc.status == 401 or exc.code == "40003":
            settings.pop("token", None)
            save_settings(app.settings_path, settings)
            print("Токен не принят API и не сохранён.", file=sys.stderr)
            raise
        print(f"Сохранить получилось, но проверить токен не удалось: {exc.message}", file=sys.stderr)
        if exc.hint:
            print(f"Подсказка: {exc.hint}", file=sys.stderr)
        return 1
    print(f"Токен принят ({(time.perf_counter() - started) * 1000:.0f} мс), счетов: {len(accounts)}.")
    app.emit(render_accounts(accounts, app.pal))
    return 0


def cmd_logout(app: App) -> int:
    if "token" not in app.settings:
        print("Сохранённого токена нет.")
        return 0
    settings = dict(app.settings)
    settings.pop("token", None)
    save_settings(app.settings_path, settings)
    print(f"Токен удалён из {app.settings_path}.")
    return 0


def cmd_use(app: App) -> int:
    if app.args.target == EVERYTHING:
        settings = dict(app.settings)
        settings["account"] = EVERYTHING
        save_settings(app.settings_path, settings)
        print("По умолчанию всё вместе: счета и свои портфели (ti portfolio, ti pnl и экран ti)")
        return 0
    if own := custom.find(app.args.target):  # a number is always an account; a name may be the user's own portfolio
        settings = dict(app.settings)
        settings["account"] = own.name
        save_settings(app.settings_path, settings)
        print(f"По умолчанию свой портфель «{own.name}»: ti portfolio, ti pnl и экран ti")
        return 0
    service = app.service()
    account = service.select_account(app.args.target)
    settings = dict(app.settings)
    settings["account"] = account.id
    save_settings(app.settings_path, settings)
    print(f"Счёт по умолчанию: {account.title} · {account.id} (ti portfolio, ti pnl и экран ti)")
    return 0


# ---- the user's own portfolios --------------------------------------------------------------------


def _own_json(spec: CustomPortfolio) -> dict:
    return {**spec.to_dict(), "name": spec.name}


def _confirm(question: str) -> bool:
    """A yes from the user; with nobody at the keyboard there is no yes."""
    if not sys.stdin.isatty():
        raise CliError("Нужен ответ на вопрос, а стандартный ввод — не терминал", hint="Подтвердите флагом --yes")
    return input(question).strip().lower() in ("y", "yes", "д", "да")


def cmd_custom_list(app: App) -> int:
    if app.args.name:
        spec = custom.load(app.args.name)
        if app.args.json:
            print(json.dumps(_own_json(spec), ensure_ascii=False, indent=2))
        else:
            app.emit(render_custom(spec, app.pal, app.width))
        return 0
    found, broken = custom.scan()
    if app.args.json:
        print(json.dumps([_own_json(spec) for spec in found], ensure_ascii=False, indent=2))
        return 0
    if not found and not broken:
        app.emit(
            [
                "Своих портфелей пока нет.",
                "Добавить: ti custom add <имя> ТИКЕР:КОЛ-ВО@ЦЕНА --cash ВАЛЮТА=СУММА",
            ]
        )
        return 0
    app.emit(render_custom_index(found, broken, app.pal))
    return 0


def cmd_custom_add(app: App) -> int:
    name = custom.check_name(app.args.name)
    purchases = [purchase for text in app.args.positions for purchase in custom.parse_purchase(text)]
    cash: dict[str, Decimal] = {}
    for text in app.args.cash or []:
        code, amount = custom.parse_cash(text)
        if code in METAL_CODES:
            raise CliError(
                f"{code} — драгметалл, а не валюта", hint="Металл — позиция с ценой покупки: GLDRUB_TOM:2@9721"
            )
        cash[code] = cash.get(code, Decimal(0)) + amount
    if not purchases and not cash:
        raise CliError("Нечего добавлять: нет позиций и нет --cash", hint=f"{custom.SPEC_HELP}; {custom.CASH_HELP}")
    service = app.service()  # every symbol is checked against the API before anything is written
    looked: dict[str, tuple[str, Instrument]] = {}  # the symbol as written -> (as stored, its instrument)
    for purchase in purchases:
        if purchase.symbol not in looked:
            instrument = service.resolve_holding(purchase.symbol, f"Свой портфель «{name}»")
            looked[purchase.symbol] = (service.short_name(instrument), instrument)
    added = [
        (replace(purchase, symbol=looked[purchase.symbol][0]), looked[purchase.symbol][1]) for purchase in purchases
    ]

    existed = custom.find(name)
    spec = existed or CustomPortfolio(name=name)
    spec.purchases = (*spec.purchases, *(purchase for purchase, _ in added))
    for code, amount in cash.items():
        spec.cash[code] = spec.cash.get(code, Decimal(0)) + amount
    path = custom.save(spec)
    if app.args.json:
        print(json.dumps(_own_json(spec), ensure_ascii=False, indent=2))
        return 0
    lines = [f"{'Добавлено в свой' if existed else 'Создан свой'} портфель «{name}» — {custom.short(path)}"]
    for purchase, instrument in added:
        if purchase.in_lots and not instrument.lot:
            raise CliError(
                f"У {instrument.full_ticker} неизвестен размер лота",
                hint="Укажите количество в штуках, например TMON:5000@10.05",
            )
        unit = (
            f" лот. (лот = {instrument.lot} шт)" if purchase.in_lots else KIND_UNITS.get(shown_kind(instrument), " шт")
        )
        paid = f" по {fmt_money(purchase.price, instrument.currency)}" if purchase.price is not None else ""
        # eleven for the ticker and a space of its own: a longer one still keeps apart from the quantity
        lines.append(f"  + {purchase.symbol:<11} {fmt_qty(purchase.qty)}{unit}{paid}")
    for code, amount in sorted(cash.items()):
        lines.append(f"  + {code:<12}{fmt_num(amount, 2)}")
    lines.append(f"Показать: ti portfolio -a {name}")
    app.emit(lines)
    return 0


def cmd_custom_remove(app: App) -> int:
    qty = custom.parse_qty(app.args.qty) if app.args.qty else None
    spec = custom.load(app.args.name)
    custom.withdraw(spec, app.args.target, qty)
    custom.save(spec)
    print(f"Убрано из «{spec.name}»: {app.args.target}" + (f" ({qty:f})" if qty is not None else ""))
    print(f"Показать: ti portfolio -a {spec.name}")
    return 0


def cmd_custom_title(app: App) -> int:
    """``ti custom title <имя> НАЗВАНИЕ``: how the portfolio is called on the screen; with none, it is not."""
    spec = custom.load(app.args.name)
    spec.title = custom.parse_title(app.args.title) if app.args.title is not None else ""
    path = custom.save(spec)
    if spec.title:
        print(f"Свой портфель «{spec.name}» теперь называется «{spec.title}» — {custom.short(path)}")
    else:
        print(f"Название своего портфеля «{spec.name}» убрано: снова «{OWN_PORTFOLIO}» — {custom.short(path)}")
    print(f"Показать: ti portfolio -a {spec.name}")
    return 0


def cmd_custom_delete(app: App) -> int:
    spec = custom.load(app.args.name)
    question = f"Удалить свой портфель «{spec.name}» ({len(spec.purchases)} поз., {len(spec.cash)} вал.)? [y/N] "
    if not app.args.yes and not _confirm(question):
        print("Отменено.")
        return 0
    path = custom.delete(spec.name)
    settings = dict(app.settings)
    if settings.get("account") == spec.name:  # it will not answer as the default account any more
        settings.pop("account")
        save_settings(app.settings_path, settings)
    print(f"Свой портфель «{spec.name}» удалён ({path}).")
    return 0


def cmd_doctor(app: App) -> int:
    pal = app.pal
    lines = [f"ti {__version__} · Python {platform.python_version()} · {ssl.OPENSSL_VERSION}"]
    failures = 0

    def report(ok: bool, text: str, hint: str | None = None) -> None:
        nonlocal failures
        failures += not ok
        lines.append(pal.wrap(" ✓ " if ok else " ✗ ", GREEN if ok else RED, BOLD) + text)
        if hint:
            lines.append(f"     {pal.wrap(hint, DIM)}")

    token, source = resolve_token(getattr(app.args, "token", None), app.settings, app.settings_path)
    if token:
        report(True, f"Токен: {mask_token(token)}, источник — {source}")
    else:
        report(False, "Токен не найден", _no_token().hint)
    try:
        bundled_root_ca()
        report(True, f"Корневой сертификат НУЦ Минцифры вшит в пакет, отпечаток совпал ({ROOT_CA_SHA256[:16]}…)")
    except CliError as exc:
        report(False, exc.message, exc.hint)
    account = app.settings.get("account")
    if account:
        lines.append(f"     Счёт по умолчанию: {account}")
    if token:
        try:
            service = app.service()
            started = time.perf_counter()
            accounts = service.accounts()
            elapsed = (time.perf_counter() - started) * 1000
            host = urlsplit(service.client.base_url).netloc
            report(True, f"API отвечает: {host}, {elapsed:.0f} мс, счетов: {len(accounts)}")
            lines.extend("   " + line for line in render_accounts(accounts, pal))
        except CliError as exc:
            report(False, exc.message, exc.hint)
    app.emit(lines)
    return 1 if failures else 0


def _at_a_terminal() -> bool:
    """A person can be spoken to: input and output are a terminal, and it is not a dumb one."""
    return sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM") != "dumb"


def cmd_icons(app: App) -> int:
    """The shape and the colour of every kind of asset; with ``on`` or ``off``, that is remembered."""
    if app.args.state:
        settings = dict(app.settings)
        settings["icons"] = app.args.state
        save_settings(app.settings_path, settings)
        app.settings = settings  # the heading speaks of the state just chosen, not of the one it replaces
    lines = render_icons(app.icons(), app.pal, app.width)
    if app.args.state:
        note = f"Запомнено в {app.settings_path}: так иконки показывает и экран `ti`, и `ti portfolio`"
        lines.append(app.pal.wrap(note, DIM))
    app.emit(lines)
    return 0


def cmd_ui(app: App) -> int:
    service = app.service()
    with tui.Terminal() as terminal:  # whatever happens inside, the terminal is put back as it was
        terminal.draw(["", "", "  Данные загружаются…"])
        return tui.run(service, terminal, pal=app.pal, currency=app.currency(), icons=app.icons())


# ---- entry point ---------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="вывести данные в JSON вместо таблицы")
    common.add_argument(
        "--color", choices=("auto", "always", "never"), default="auto", help="цвет: auto (по умолчанию), always, never"
    )
    common.add_argument("--no-cache", action="store_true", help="не использовать кэш данных инструментов (~/.cache/ti)")
    common.add_argument("--sandbox", action="store_true", help="песочница API (нужен sandbox-токен)")
    common.add_argument("--base-url", metavar="URL", help="адрес API (по умолчанию — боевой контур Т-Инвестиций)")
    common.add_argument(
        "--ca-file", metavar="PEM", help="добавить CA-сертификаты из файла (например, для корпоративного прокси)"
    )
    common.add_argument(
        "--token", help="токен API; лучше TINVEST_TOKEN или `ti login`, ведь аргумент попадает в историю оболочки"
    )
    # the commands that can speak of an account's portfolio take the choice of one
    account = argparse.ArgumentParser(add_help=False)
    account.add_argument(
        "-a",
        "--account",
        metavar="СЧЁТ",
        help="номер счёта из `ti accounts`, его ID или имя своего портфеля (`ti custom`); "
        "по умолчанию — единственный счёт или выбор `ti use`",
    )

    parser = argparse.ArgumentParser(
        prog="ti",
        description="Консольный клиент для Т-Инвестиций: портфель, доходность и графики в терминале.",
        epilog=EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"ti {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="КОМАНДА")

    def add(name: str, func, help_text: str, *, aliases: Sequence[str] = (), by_account: bool = False):
        parents = [common, account] if by_account else [common]
        command = sub.add_parser(name, help=help_text, aliases=list(aliases), parents=parents, description=help_text)
        command.set_defaults(func=func)
        return command

    command = add(
        "ui",
        cmd_ui,
        "экран с вкладками: портфель с прибылью, котировки и графики, структура (то же, что `ti` без команды)",
    )
    command.add_argument("--currency", choices=CURRENCIES, help="валюта портфеля (по умолчанию RUB)")

    command = add("icons", cmd_icons, "иконки в начале строк активов: что они значат; on/off — запомнить")
    command.add_argument("state", nargs="?", choices=("on", "off"), help="показывать иконки (on) или нет (off)")

    add("accounts", cmd_accounts, "список счетов и доступ к ним")

    command = add("portfolio", cmd_portfolio, "позиции, структура и итог портфеля", aliases=["p"], by_account=True)
    command.add_argument("--currency", choices=CURRENCIES, help="валюта итогов (по умолчанию RUB)")
    command.add_argument("--sort", default="value", choices=SORT_KEYS, help="сортировка позиций (по умолчанию value)")
    command.add_argument("--asc", action="store_true", help="по возрастанию")

    command = add("pnl", cmd_pnl, "прибыль/убыток по позициям и классам активов", by_account=True)
    command.add_argument("--currency", choices=CURRENCIES, help="валюта итогов (по умолчанию RUB)")
    command.add_argument("--sort", default="pnl", choices=SORT_KEYS, help="сортировка позиций (по умолчанию pnl)")
    command.add_argument("--asc", action="store_true", help="по возрастанию")
    command.add_argument("--limit", type=int, metavar="N", help="показать только первые N позиций")

    command = add("chart", cmd_chart, "график свечей в терминале", aliases=["c"], by_account=True)
    command.add_argument("symbol", metavar="ТИКЕР", help="тикер, FIGI, UID, ISIN или ТИКЕР_КЛАСС")
    command.add_argument(
        "-i",
        "--interval",
        choices=list(INTERVALS),
        metavar="ИНТЕРВАЛ",
        help=f"интервал свечей: {INTERVAL_HELP}; по умолчанию подбирается по периоду",
    )
    command.add_argument(
        "-p", "--period", default="1y", metavar="ПЕРИОД", help="1d, 5d, 2w, 6m, 1y, all … (по умолчанию 1y)"
    )
    command.add_argument("--from", dest="from_date", metavar="ДАТА", help="начало периода, ГГГГ-ММ-ДД")
    command.add_argument("--to", dest="to_date", metavar="ДАТА", help="конец периода, ГГГГ-ММ-ДД (по умолчанию сейчас)")
    command.add_argument("-s", "--style", choices=STYLES, default="line", help="линия или свечи (по умолчанию line)")
    command.add_argument("--ma", metavar="N[,N]", help="скользящие средние цены, например 20,50")
    command.add_argument("-v", "--volume", action="store_true", help="панель объёма под графиком")
    command.add_argument(
        "--avg",
        action="store_true",
        help="линия средней цены покупки: из счёта -a, по умолчанию — счёт `ti use` (в экране она всегда есть)",
    )
    command.add_argument("--width", type=int, metavar="N", help="ширина в колонках (по умолчанию — ширина терминала)")
    command.add_argument("--height", type=int, metavar="N", help="высота графика в строках")

    command = add("quote", cmd_quote, "последние цены инструментов и их изменение за день", aliases=["q"])
    command.add_argument("symbols", nargs="+", metavar="ТИКЕР")

    command = add("find", cmd_find, "поиск инструмента по тикеру, названию или ISIN", aliases=["f"])
    command.add_argument("query", metavar="ЗАПРОС")
    command.add_argument("--kind", choices=tuple(KIND_LABELS), help="только этот тип инструмента")
    command.add_argument("--limit", type=int, default=15, metavar="N", help="сколько показать (по умолчанию 15)")

    command = add("login", cmd_login, "сохранить токен API и проверить его")
    command.add_argument("--no-check", action="store_false", dest="check", help="не проверять токен обращением к API")

    add("logout", cmd_logout, "удалить сохранённый токен")

    command = add("use", cmd_use, "запомнить, что показывать по умолчанию: в командах и в экране")
    command.add_argument(
        "target",
        metavar="СЧЁТ",
        help="номер счёта из `ti accounts`, его ID, имя своего портфеля или all (всё вместе)",
    )

    add("doctor", cmd_doctor, "проверить токен, сертификаты и доступность API")

    # the user's own portfolios: a group of its own, so that `ti portfolio` stays a command that only shows
    group = sub.add_parser(
        "custom",
        help="свои портфели: позиции, которых API не видит (другой брокер, модельный портфель)",
        description=(
            "Свои портфели: что куплено и по какой цене — в файле ~/.config/ti/portfolios/, "
            "текущие цены — из API. Показать: ti portfolio -a <имя>, ti pnl -a <имя>."
        ),
    )
    group.set_defaults(func=lambda app: _print_help(group))  # `ti custom` alone: the same answer `ti` alone gets
    actions = group.add_subparsers(dest="action", metavar="ДЕЙСТВИЕ")

    def action(name: str, func, help_text: str, *, parents: Sequence[argparse.ArgumentParser] = (common,)):
        command = actions.add_parser(name, help=help_text, description=help_text, parents=list(parents))
        command.set_defaults(func=func)
        return command

    command = action("list", cmd_custom_list, "свои портфели; с именем — что записано в портфеле")
    command.add_argument("name", nargs="?", metavar="ИМЯ", help="имя портфеля")
    command = action("add", cmd_custom_add, "добавить позиции и деньги; портфель создаётся при первом добавлении")
    command.add_argument("name", metavar="ИМЯ", help="имя портфеля: латинские буквы, цифры, «-», «_», «.»")
    command.add_argument("positions", nargs="*", metavar="ПОЗИЦИЯ", help=custom.SPEC_HELP)
    command.add_argument("--cash", action="append", metavar="ВАЛ=СУММА", help="деньги: " + custom.CASH_HELP)
    command = action(
        "remove",
        cmd_custom_remove,
        "убрать инструмент или валюту; с --qty — только часть, начиная со старых покупок",
        parents=(),
    )
    command.add_argument("name", metavar="ИМЯ", help="имя портфеля")
    command.add_argument("target", metavar="ТИКЕР|ВАЛ", help="что убрать: тикер или код валюты")
    command.add_argument("--qty", metavar="КОЛ-ВО", help="сколько штук (или единиц валюты) убрать; без этого — всё")
    command = action(
        "title",
        cmd_custom_title,
        "назвать свой портфель — как счёт в приложении брокера; без названия — снова «Свой портфель»",
        parents=(),
    )
    command.add_argument("name", metavar="ИМЯ", help="имя портфеля")
    command.add_argument("title", nargs="?", metavar="НАЗВАНИЕ", help=f"любым языком, до {custom.TITLE_MAX} знаков")
    command = action("delete", cmd_custom_delete, "удалить портфель вместе с его файлом", parents=())
    command.add_argument("name", metavar="ИМЯ", help="имя портфеля")
    command.add_argument("-y", "--yes", action="store_true", help="не спрашивать подтверждения")
    return parser


def _print_help(parser: argparse.ArgumentParser) -> int:
    parser.print_help()
    return 2


def _fail(exc: CliError, args: argparse.Namespace | None) -> int:
    pal = Palette(colors_enabled(sys.stderr, getattr(args, "color", "auto")))
    print(f"Ошибка: {exc.message}", file=sys.stderr)
    if isinstance(exc, AmbiguousInstrument) and exc.candidates:
        width = max(len(instrument.full_ticker) for instrument in exc.candidates) + 2
        for instrument in exc.candidates:
            print(pal.wrap(f"  {instrument.full_ticker:<{width}}{instrument.name}", DIM), file=sys.stderr)
    if exc.hint:
        print(f"Подсказка: {exc.hint}", file=sys.stderr)
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None and _at_a_terminal():
        args = parser.parse_args(["ui"])  # `ti` alone, said to a terminal: the screen with the tabs
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    app: App | None = None
    try:
        app = App(args)  # inside the try: reading a damaged config file is a CliError too
        code = args.func(app) or 0
        sys.stdout.flush()  # a closed pipe must surface here, where it is handled, not at the interpreter's exit
        return code
    except CliError as exc:
        return _fail(exc, args)
    except BrokenPipeError:  # `ti portfolio | head`: the reader is gone, nothing is left to report
        with contextlib.suppress(OSError, ValueError, io.UnsupportedOperation):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            sys.stdout.flush()  # what is still buffered goes to /dev/null instead of failing again at exit
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        if app is not None:
            app.close()
