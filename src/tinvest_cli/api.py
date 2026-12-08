from __future__ import annotations

import hashlib
import importlib.resources
import os
import ssl
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import __version__
from .errors import ApiError
from .values import iso, parse_ts

# Only these hosts are official; the REST contract is POST <service>/<Method> with a JSON body.
PROD_URL = "https://invest-public-api.tbank.ru/rest"
SANDBOX_URL = "https://sandbox-invest-public-api.tbank.ru/rest"
PATH_PREFIX = "/tinkoff.public.invest.api.contract.v1."

# The Russian Trusted Root CA (НУЦ Минцифры) is missing from the default trust store of macOS and
# most Linux images. It ships inside the package, pinned by fingerprint so a damaged copy never loads.
ROOT_CA_SHA256 = "d26d2d0231b7c39f92cc738512ba54103519e4405d68b5bd703e9788ca8ecf31"

_RETRIES = 2
_BACKOFF = (0.5, 1.5)
_RETRY_STATUS = {429, 500, 502, 503, 504}

# API error code -> (Russian wording, hint). Codes follow the "description" field of the error body.
_ERRORS: dict[str, tuple[str, str | None]] = {
    "40003": (
        "токен не найден или не активен",
        "Выпустите новый токен и сохраните его: ti login (токен живёт 3 месяца с даты последнего использования)",
    ),
    "40002": (
        "недостаточно прав",
        "У токена нет доступа к этому счёту или методу. Проверьте права токена в личном кабинете Т-Инвестиций",
    ),
    "40004": ("счёт не найден или закрыт", "Выберите другой счёт: ti accounts"),
    "50004": ("счёт не найден", "Выберите другой счёт: ti accounts"),
    "50002": ("инструмент не найден", "Найдите инструмент: ti find <тикер или название>"),
    "30014": (
        "превышен максимальный период запроса для этого интервала свечей",
        "Возьмите более короткий период или больший интервал: --interval",
    ),
    "30012": ("конец периода раньше начала", "Проверьте значения --from и --to"),
    "30011": ("неизвестный интервал свечей", None),
    "30013": (
        "тикер без кода класса",
        "Один тикер бывает на нескольких площадках, укажите класс: SBER_TQBR (список: ti find SBER)",
    ),
}

_HTTP_TEXT = {
    400: "Некорректный запрос",
    401: "Токен не передан или не активен",
    403: "Недостаточно прав",
    404: "Метод недоступен по этому адресу",
    405: "Метод недоступен, повторите позже",
    408: "Истекло время ожидания",
    415: "Неверный тип данных",
    426: "Сервер требует обновления протокола",
    429: "Превышен лимит запросов в минуту",
    500: "Внутренняя ошибка сервера",
    501: "Сервер не поддерживает метод",
    503: "Сервис временно недоступен",
    504: "Шлюз не ответил вовремя",
}


@dataclass(frozen=True)
class Interval:
    key: str
    api: str
    delta: timedelta
    max_range: timedelta  # longest period served in one request


INTERVALS: dict[str, Interval] = {
    "5s": Interval("5s", "CANDLE_INTERVAL_5_SEC", timedelta(seconds=5), timedelta(minutes=200)),
    "10s": Interval("10s", "CANDLE_INTERVAL_10_SEC", timedelta(seconds=10), timedelta(minutes=200)),
    "30s": Interval("30s", "CANDLE_INTERVAL_30_SEC", timedelta(seconds=30), timedelta(hours=20)),
    "1m": Interval("1m", "CANDLE_INTERVAL_1_MIN", timedelta(minutes=1), timedelta(days=1)),
    "2m": Interval("2m", "CANDLE_INTERVAL_2_MIN", timedelta(minutes=2), timedelta(days=1)),
    "3m": Interval("3m", "CANDLE_INTERVAL_3_MIN", timedelta(minutes=3), timedelta(days=1)),
    "5m": Interval("5m", "CANDLE_INTERVAL_5_MIN", timedelta(minutes=5), timedelta(weeks=1)),
    "10m": Interval("10m", "CANDLE_INTERVAL_10_MIN", timedelta(minutes=10), timedelta(weeks=1)),
    "15m": Interval("15m", "CANDLE_INTERVAL_15_MIN", timedelta(minutes=15), timedelta(weeks=3)),
    "30m": Interval("30m", "CANDLE_INTERVAL_30_MIN", timedelta(minutes=30), timedelta(weeks=3)),
    "1h": Interval("1h", "CANDLE_INTERVAL_HOUR", timedelta(hours=1), timedelta(days=92)),
    "2h": Interval("2h", "CANDLE_INTERVAL_2_HOUR", timedelta(hours=2), timedelta(days=92)),
    "4h": Interval("4h", "CANDLE_INTERVAL_4_HOUR", timedelta(hours=4), timedelta(days=92)),
    "1d": Interval("1d", "CANDLE_INTERVAL_DAY", timedelta(days=1), timedelta(days=2190)),
    "1w": Interval("1w", "CANDLE_INTERVAL_WEEK", timedelta(weeks=1), timedelta(days=1825)),
    "1mo": Interval("1mo", "CANDLE_INTERVAL_MONTH", timedelta(days=30), timedelta(days=3650)),
}
INTERVAL_HELP = ", ".join(("1m", "5m", "15m", "1h", "1d", "1w", "1mo")) + " …"
_INTERVAL_LABELS = {
    "5s": "5-секундные",
    "10s": "10-секундные",
    "30s": "30-секундные",
    "1m": "минутные",
    "2m": "2-минутные",
    "3m": "3-минутные",
    "5m": "5-минутные",
    "10m": "10-минутные",
    "15m": "15-минутные",
    "30m": "30-минутные",
    "1h": "часовые",
    "2h": "2-часовые",
    "4h": "4-часовые",
    "1d": "дневные",
    "1w": "недельные",
    "1mo": "месячные",
}


def interval_label(key: str) -> str:
    return _INTERVAL_LABELS.get(key, f"свечи {key}")


def auto_interval(period: timedelta) -> str:
    """Coarsest-looking default that still shows enough candles for the requested period."""
    days = period.total_seconds() / 86400
    if days <= 1:
        return "5m"
    if days <= 7:
        return "15m"
    if days <= 31:
        return "1h"
    if days <= 365 * 6:
        return "1d"
    if days <= 365 * 15:
        return "1w"
    return "1mo"


def warmup(interval: Interval, bars: int) -> timedelta:
    """Calendar time to fetch before the window so the longest moving average is defined from its start."""
    if bars <= 0:
        return timedelta(0)
    if interval.delta < timedelta(days=1):
        return interval.delta * bars * 3  # a trading session is roughly a third of a calendar day
    if interval.key == "1d":
        return timedelta(days=bars * 3 // 2 + 1)
    return interval.delta * bars + timedelta(days=1)


def bundled_root_ca() -> str:
    pem = (
        importlib.resources.files(__package__)
        .joinpath("certs")
        .joinpath("russian_trusted_root_ca.pem")
        .read_text(encoding="ascii")
    )
    digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if digest != ROOT_CA_SHA256:
        raise ApiError("Вшитый корневой сертификат НУЦ Минцифры повреждён", hint="Переустановите tinvest-cli")
    return pem


def build_ssl_context(ca_file: str | None = None, *, use_bundled_ca: bool = True) -> ssl.SSLContext:
    """Verification context; certificate verification is never turned off.

    Trust anchors: system store, certifi, an optional extra bundle (--ca-file) and the Russian root.
    """
    context = ssl.create_default_context()
    try:
        import certifi

        context.load_verify_locations(cafile=certifi.where())
    except ImportError:  # pragma: no cover - httpx always brings certifi
        pass
    try:
        if ca_file:
            context.load_verify_locations(cafile=os.path.expanduser(ca_file))
        if use_bundled_ca:
            context.load_verify_locations(cadata=bundled_root_ca())
    except (OSError, ssl.SSLError, ValueError) as exc:
        raise ApiError(
            f"Не удалось загрузить CA-сертификаты: {exc}",
            hint="Проверьте путь и формат (PEM) файла --ca-file",
        ) from exc
    return context


class _Pacer:
    """Keeps request starts at least 1/rps apart across threads (the API allows 50 rps in total)."""

    def __init__(self, rps: float) -> None:
        self._interval = 1.0 / rps if rps > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if not self._interval:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self._interval
        if start > now:
            time.sleep(start - now)


def _transport_error(exc: Exception, method: str, host: str) -> ApiError:
    text = str(exc)
    cause = exc.__cause__
    tls_problem = isinstance(cause, ssl.SSLError) or any(
        marker in text for marker in ("CERTIFICATE_VERIFY_FAILED", "certificate verify failed", "SSLV3", "TLSV1")
    )
    if isinstance(exc, httpx.TimeoutException):
        return ApiError(
            f"API не отвечает: истекло время ожидания ({method})",
            hint="Проверьте соединение и повторите запрос",
            method=method,
        )
    if tls_problem:
        return ApiError(
            "Сертификат сервера API не прошёл проверку подлинности",
            hint="Для API Т-Инвестиций нужен корневой сертификат НУЦ Минцифры, он уже вшит в tinvest-cli. "
            "Если трафик идёт через корпоративный прокси, добавьте его сертификат: --ca-file corp.pem",
            method=method,
        )
    return ApiError(
        f"Не удалось подключиться к {host} ({method})",
        hint="Проверьте сеть и VPN; диагностика: ti doctor",
        method=method,
    )


def _api_error(resp: httpx.Response, method: str) -> ApiError:
    try:
        data = resp.json()
    except ValueError:
        data = None
    payload = data if isinstance(data, dict) else {}
    code = str(payload.get("description") or payload.get("code") or "")
    wording, hint = _ERRORS.get(code, (payload.get("message") or _HTTP_TEXT.get(resp.status_code, "Ошибка API"), None))
    if resp.status_code in (404, 415) and not payload:  # the gateway did not recognize the URL at all
        hint = "Проверьте адрес --base-url: для API Т-Инвестиций он должен заканчиваться на /rest"
    if resp.status_code == 429 and hint is None:
        hint = "Подождите минуту и повторите"
    return ApiError(
        f"{wording} (код {code})" if code else wording,
        status=resp.status_code,
        code=code or None,
        hint=hint,
        method=method,
    )


class TinkoffClient:
    """JSON client for the REST contract of the T-Invest API. Every method returns the decoded response."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = PROD_URL,
        timeout: float = 30.0,
        rps: float = 20.0,
        ca_file: str | None = None,
        use_bundled_ca: bool = True,
        backoff: float = 1.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._host = urlsplit(self.base_url).netloc
        self._backoff = backoff
        self._pacer = _Pacer(rps)
        self._http = httpx.Client(
            base_url=self.base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": f"tinvest-cli/{__version__}",
            },
            verify=build_ssl_context(ca_file, use_bundled_ca=use_bundled_ca),
            timeout=httpx.Timeout(timeout, connect=10.0),
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> TinkoffClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def call(self, service: str, method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST to <Service>/<Method>; retries transient failures (all calls here are read-only)."""
        url = f"{PATH_PREFIX}{service}/{method}"
        payload = {key: value for key, value in (body or {}).items() if value is not None}
        for attempt in range(_RETRIES + 1):
            self._pacer.wait()
            try:
                resp = self._http.post(url, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == _RETRIES:
                    raise _transport_error(exc, method, self._host) from exc
            else:
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, dict) else {"value": data}
                error = _api_error(resp, method)
                if resp.status_code not in _RETRY_STATUS or attempt == _RETRIES:
                    raise error
                delay = resp.headers.get("Retry-After")
                if delay and delay.isdigit():
                    time.sleep(min(int(delay), 10))
                    continue
            time.sleep(_BACKOFF[attempt] * self._backoff)
        raise AssertionError("unreachable")

    # ---- endpoints -----------------------------------------------------------------------------

    def get_accounts(self) -> list[dict]:
        return self.call("UsersService", "GetAccounts").get("accounts", [])

    def get_portfolio(self, account_id: str, currency: str = "RUB") -> dict:
        return self.call("OperationsService", "GetPortfolio", {"accountId": account_id, "currency": currency})

    def get_instrument(self, ident: str, id_type: str, class_code: str | None = None) -> dict | None:
        try:
            return self.call(
                "InstrumentsService",
                "GetInstrumentBy",
                {"id": ident, "idType": id_type, "classCode": class_code},
            ).get("instrument")
        except ApiError as exc:
            if exc.code == "50002":
                return None
            raise

    def find_instruments(self, query: str, kind: str | None = None) -> list[dict]:
        return self.call("InstrumentsService", "FindInstrument", {"query": query, "instrumentKind": kind}).get(
            "instruments", []
        )

    def get_bond(self, ident: str, id_type: str, class_code: str | None = None) -> dict | None:
        """BondBy: the card of a bond with its nominal and accrued coupon interest.

        Unlike the other methods this one takes snake-case fields (checked against the live API: camelCase is
        answered with "Missing parameter: id_type").
        """
        try:
            data = self.call(
                "InstrumentsService", "BondBy", {"id_type": id_type, "id": ident, "class_code": class_code}
            ).get("instrument")
            return data if isinstance(data, dict) else None
        except ApiError as exc:
            if exc.code == "50002":  # no such instrument, or not a bond
                return None
            raise

    def get_currencies(self) -> list[dict]:
        return self.call("InstrumentsService", "Currencies").get("instruments", [])

    def get_last_prices(self, ids: Sequence[str]) -> list[dict]:
        prices: list[dict] = []
        for start in range(0, len(ids), 50):
            chunk = list(ids[start : start + 50])
            prices.extend(
                self.call("MarketDataService", "GetLastPrices", {"instrumentId": chunk}).get("lastPrices", [])
            )
        return prices

    def get_candles(self, instrument_id: str, start: datetime, end: datetime, interval: str) -> list[dict]:
        """Candles for [start, end], transparently split into requests the API accepts for the interval."""
        spec = INTERVALS[interval]
        limit = spec.max_range - timedelta(minutes=1)
        seen: dict[datetime, dict] = {}
        cursor = start
        while True:
            chunk_end = min(cursor + limit, end)
            data = self.call(
                "MarketDataService",
                "GetCandles",
                {"instrumentId": instrument_id, "from": iso(cursor), "to": iso(chunk_end), "interval": spec.api},
            )
            for candle in data.get("candles") or []:
                moment = parse_ts(candle.get("time")) if isinstance(candle, dict) else None
                if moment is not None:
                    seen[moment] = candle
            if chunk_end >= end:
                break
            cursor = chunk_end
        return [seen[moment] for moment in sorted(seen)]
