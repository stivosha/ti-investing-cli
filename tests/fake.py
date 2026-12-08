"""In-process imitation of the few API methods the CLI uses, plus a real local HTTP server wrapper."""

import copy
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from tinvest_cli.api import INTERVALS
from tinvest_cli.values import parse_ts

from . import data

NOT_FOUND = {"code": 5, "message": "Instrument not found", "description": "50002"}
UNAUTHORIZED = {"code": 16, "message": "Authentication token is missing or invalid", "description": "40003"}
NO_CLASS = {"code": 3, "message": "`class_code` require for `id_type` = `ticker`", "description": "30013"}
ID_TYPES = {"INSTRUMENT_ID_TYPE_FIGI": "figi", "INSTRUMENT_ID_TYPE_UID": "uid"}
# Intraday bars of the main session; day, week and month requests are served with the daily series.
_STEPS = {spec.api: spec.delta for spec in INTERVALS.values() if spec.delta < timedelta(days=1)}
_DAY = timedelta(days=1)
# FindInstrument returns shorter cards than GetInstrumentBy: no currency, no exchange, no trading status.
_SEARCH_OMITS = ("currency", "realExchange", "tradingStatus", "exchange")


def _in_currency(portfolio: dict, code: str) -> dict:
    """The API totals the portfolio in the requested currency and names it in the totals.

    Instrument prices stay in their own currencies (the live API leaves a ruble position priced in rubles even when
    asked for dollars), so positions are passed through untouched.
    """
    return {
        key: {**value, "currency": code} if isinstance(value, dict) and value.get("currency") else value
        for key, value in portfolio.items()
    }


class FakeApi:
    def __init__(self) -> None:
        # copies: a test may reshape its own API without the change leaking into the next test
        self.accounts = copy.deepcopy(data.ACCOUNTS)
        self.portfolios = copy.deepcopy(data.PORTFOLIOS)
        self.instruments = copy.deepcopy(data.INSTRUMENTS)
        self.currencies = copy.deepcopy(data.CURRENCIES)
        self.last_prices = copy.deepcopy(data.LAST_PRICES)
        self.bonds = copy.deepcopy(data.BOND_TERMS)  # what BondBy adds to a bond's card, by FIGI
        self.candles = data.make_candles()
        self.token = "t.good"
        self.calls: list[tuple[str, dict, str | None]] = []
        self.failures: list[tuple[int, dict]] = []  # served once, before anything else

    def methods(self) -> list[str]:
        return [method for method, _, _ in self.calls]

    def handle(self, method: str, body: dict, auth: str | None) -> tuple[int, object]:
        self.calls.append((method, body, auth))
        if self.failures:
            return self.failures.pop(0)
        if auth != f"Bearer {self.token}":
            return 401, UNAUTHORIZED
        if method == "GetAccounts":
            return 200, {"accounts": self.accounts}
        if method == "GetPortfolio":
            portfolio = self.portfolios.get(body.get("accountId"))
            if not portfolio:
                return 403, {"code": 7, "message": "...", "description": "50004"}
            return 200, _in_currency(portfolio, str(body.get("currency") or "rub").lower())
        if method == "GetInstrumentBy":
            return self._instrument(body)
        if method == "BondBy":
            return self._bond(body)
        if method == "FindInstrument":
            query = str(body.get("query") or "").lower()
            found = [
                item
                for item in self.instruments
                if query in item["ticker"].lower()
                or query in item["name"].lower()
                or query in item.get("isin", "").lower()
            ]
            return 200, {
                "instruments": [
                    {key: value for key, value in item.items() if key not in _SEARCH_OMITS} for item in found
                ]
            }
        if method == "Currencies":
            return 200, {"instruments": self.currencies}
        if method == "GetLastPrices":
            wanted = set(body.get("instrumentId") or [])
            return 200, {
                "lastPrices": [p for p in self.last_prices if {p.get("figi"), p.get("instrumentUid")} & wanted]
            }
        if method == "GetCandles":
            return 200, {"candles": self._candles(body)}
        return 404, {}

    def _instrument(self, body: dict) -> tuple[int, object]:
        """GetInstrumentBy: a ticker must come with its class code, as the live API insists."""
        id_type = body.get("idType") or "INSTRUMENT_ID_TYPE_FIGI"
        if id_type not in ID_TYPES and not body.get("classCode"):
            return 400, NO_CLASS
        key = ID_TYPES.get(id_type)
        for item in self.instruments:
            same = (
                item[key] == body.get("id")
                if key
                else item["ticker"] == body.get("id") and item["classCode"] == body.get("classCode")
            )
            if same:
                return 200, {"instrument": item}
        return 404, NOT_FOUND

    def _bond(self, body: dict) -> tuple[int, object]:
        """BondBy: a bond's card with its nominal and accrued interest; the one method with snake-case fields."""
        key = ID_TYPES.get(body.get("id_type"))
        for item in self.instruments:
            if item.get(key) == body.get("id") and item["figi"] in self.bonds:
                return 200, {"instrument": {**item, **self.bonds[item["figi"]]}}
        return 404, NOT_FOUND

    def _candles(self, body: dict) -> list[dict]:
        start, end = parse_ts(body.get("from")), parse_ts(body.get("to"))
        step = _STEPS.get(body.get("interval"))
        length = step or _DAY
        days = [
            candle
            for candle in self.candles
            if (start is None or parse_ts(candle["time"]) + 2 * _DAY >= start)
            and (end is None or parse_ts(candle["time"]) <= end)
        ]
        rows = [bar for day in days for bar in data.intraday_candles(day, step)] if step else days
        now = datetime.now(timezone.utc)
        shown = []
        for row in rows:
            moment = parse_ts(row["time"])
            if (start is not None and moment < start) or (end is not None and moment > end):
                continue
            forming = moment + length > now  # the bar that is still building has no isComplete, as protojson omits it
            shown.append({key: value for key, value in row.items() if not (forming and key == "isComplete")})
        return shown

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            status, payload = self.handle(
                method, json.loads(request.content or b"{}"), request.headers.get("authorization")
            )
            return httpx.Response(status, json=payload)

        return httpx.MockTransport(handler)


@contextmanager
def serve(fake: FakeApi):
    """A real HTTP server on 127.0.0.1 speaking the fake API: for end-to-end CLI tests."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server's naming
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            method = self.path.rsplit("/", 1)[-1]
            status, payload = fake.handle(method, body, self.headers.get("Authorization"))
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/rest"
    finally:
        server.shutdown()
        server.server_close()
